"""Minimal SQL-like engine for Cosmos DB SELECT/UPDATE/DELETE.

Cosmos DB's native query language only supports SELECT. This module adds a
thin custom syntax for UPDATE and DELETE by translating them into a
SELECT (to find matching documents) followed by point replace/delete calls
through the SDK.

Statement syntax
-----------------
SELECT ...                                              -> passed through verbatim to Cosmos
UPDATE <container> [[AS] <alias>] SET <assignments> [WHERE <cond>]
DELETE FROM <container> [[AS] <alias>] [WHERE <cond>]

An optional alias may follow the container name, e.g. `UPDATE Orders o SET ...`.
When present, `<cond>` and the `field` side of `field = expr` may be prefixed
with that alias (e.g. `o.status`), and it is stripped/resolved against the
current document; without an alias, reference fields using the container
name as prefix instead (Cosmos DB convention), e.g. `Orders.status`.

<assignments> is a comma separated list of `field = expr` pairs. `field`
may be a dotted path (e.g. `address.city`, or `o.address.city` with alias
`o`) for nested properties. `expr` may be a literal (string/number/
boolean/NULL) or an arithmetic expression referencing other fields of the
*same* document being updated, e.g.:

    UPDATE Orders o SET total = o.price * o.quantity, status = 'reviewed'
    WHERE o.status = 'pending'

<cond> is a regular Cosmos DB WHERE predicate, forwarded into a real
`SELECT * FROM <container> [<alias>] WHERE <cond>` query so any alias used
in the WHERE clause resolves correctly.
"""
from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from app.cosmos_backend import CosmosBackend


class StatementType(Enum):
    SELECT = "SELECT"
    UPDATE = "UPDATE"
    DELETE = "DELETE"


class SqlEngineError(ValueError):
    pass


_UPDATE_RE = re.compile(
    r"^\s*UPDATE\s+(?P<container>[A-Za-z_][A-Za-z0-9_-]*)"
    r"(?:\s+(?:AS\s+)?(?!SET\b)(?P<alias>[A-Za-z_][A-Za-z0-9_]*))?"
    r"\s+SET\s+(?P<set>.+?)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DELETE_RE = re.compile(
    r"^\s*DELETE\s+FROM\s+(?P<container>[A-Za-z_][A-Za-z0-9_-]*)"
    r"(?:\s+(?:AS\s+)?(?!WHERE\b)(?P<alias>[A-Za-z_][A-Za-z0-9_]*))?"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_FROM_RE = re.compile(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_-]*)", re.IGNORECASE)
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BLANK_LINE_RE = re.compile(r"\n[ \t\r]*\n")


def statement_at_cursor(text: str, pos: int) -> str:
    """Return the statement under the cursor (DBeaver-style).

    Statements are delimited by ';' or a blank line, outside string literals.
    A cursor in the gap after a statement picks the preceding one.
    """
    spans: list[tuple[int, int]] = []
    start: Optional[int] = None
    quote: Optional[str] = None
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif c == ";" or (c == "\n" and _BLANK_LINE_RE.match(text, i)):
            if start is not None:
                spans.append((start, i))
                start = None
        elif not c.isspace():
            if start is None:
                start = i
            if c in "'\"":
                quote = c
        i += 1
    if start is not None:
        spans.append((start, len(text)))
    spans = [(a, a + len(text[a:b].rstrip())) for a, b in spans]
    if not spans:
        return ""
    for a, b in spans:
        if a <= pos <= b:
            return text[a:b]
    before = [sp for sp in spans if sp[1] < pos]
    a, b = before[-1] if before else spans[0]
    return text[a:b]


def detect_statement_type(text: str) -> StatementType:
    stripped = text.strip()
    if not stripped:
        raise SqlEngineError("Empty statement.")
    first_word = re.match(r"[A-Za-z]+", stripped)
    keyword = first_word.group(0).upper() if first_word else ""
    if keyword == "SELECT":
        return StatementType.SELECT
    if keyword == "UPDATE":
        return StatementType.UPDATE
    if keyword == "DELETE":
        return StatementType.DELETE
    raise SqlEngineError(f"Unsupported statement. Must start with SELECT, UPDATE or DELETE (got '{keyword}').")


def extract_select_container(text: str) -> str:
    m = _SELECT_FROM_RE.search(text)
    if not m:
        raise SqlEngineError("Could not find a FROM <container> clause in the SELECT statement.")
    return m.group(1)


def prepare_select_query(text: str) -> tuple[str, str]:
    """Return `(container, query_text)`, where `query_text` is safe to send to Cosmos DB.

    Cosmos DB's SQL only accepts plain identifiers as a `FROM` source; container
    names with special characters (e.g. `document-type`) aren't valid there.
    When the container name isn't a plain identifier, rewrite `FROM <container>`
    to `FROM ROOT` (which always means "the currently connected container"),
    leaving any alias/WHERE/etc. that follows untouched.
    """
    m = _SELECT_FROM_RE.search(text)
    if not m:
        raise SqlEngineError("Could not find a FROM <container> clause in the SELECT statement.")
    container = m.group(1)
    if _SAFE_IDENTIFIER_RE.match(container):
        return container, text
    start, end = m.span(1)
    return container, text[:start] + "ROOT" + text[end:]


def _select_source(container: str, alias: Optional[str]) -> str:
    """Build a `FROM` source safe for Cosmos DB, falling back to `ROOT` for
    container names that aren't plain identifiers (e.g. contain a hyphen)."""
    name = container if _SAFE_IDENTIFIER_RE.match(container) else "ROOT"
    return f"{name} {alias}" if alias else name


# ------------------------------------------------------------- tokenizing --
def split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split text on `sep` but not inside quotes or (), []."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_str: Optional[str] = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            current.append(ch)
            if ch == in_str and text[i - 1] != "\\":
                in_str = None
        elif ch in ("'", '"'):
            in_str = ch
            current.append(ch)
        elif ch in "([":
            depth += 1
            current.append(ch)
        elif ch in ")]":
            depth -= 1
            current.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    if current:
        parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


@dataclass
class Assignment:
    field_path: list[str]
    expr: str


def _strip_alias(field_path: list[str], alias: Optional[str]) -> list[str]:
    """Drop a leading table-alias segment (e.g. `d.period` -> `period` when alias is `d`)."""
    if alias and len(field_path) > 1 and field_path[0].lower() == alias.lower():
        return field_path[1:]
    return field_path


def parse_set_clause(set_clause: str, alias: Optional[str] = None) -> list[Assignment]:
    assignments = []
    for part in split_top_level(set_clause, ","):
        if "=" not in part:
            raise SqlEngineError(f"Invalid SET clause fragment (expected field = expr): '{part}'")
        field_str, expr_str = part.split("=", 1)
        field_str = field_str.strip()
        expr_str = expr_str.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$", field_str):
            raise SqlEngineError(f"Invalid field name in SET clause: '{field_str}'")
        field_path = _strip_alias(field_str.split("."), alias)
        assignments.append(Assignment(field_path=field_path, expr=expr_str))
    if not assignments:
        raise SqlEngineError("SET clause must contain at least one assignment.")
    return assignments


@dataclass
class ParsedUpdate:
    container: str
    alias: Optional[str]
    assignments: list[Assignment]
    where: Optional[str]


@dataclass
class ParsedDelete:
    container: str
    alias: Optional[str]
    where: Optional[str]


def parse_update(text: str) -> ParsedUpdate:
    m = _UPDATE_RE.match(text)
    if not m:
        raise SqlEngineError("Could not parse UPDATE statement. Expected: UPDATE <container> [alias] SET a = 1[, b = 2] [WHERE ...]")
    alias = m.group("alias")
    assignments = parse_set_clause(m.group("set"), alias)
    where = m.group("where")
    return ParsedUpdate(
        container=m.group("container"),
        alias=alias,
        assignments=assignments,
        where=where.strip() if where else None,
    )


def parse_delete(text: str) -> ParsedDelete:
    m = _DELETE_RE.match(text)
    if not m:
        raise SqlEngineError("Could not parse DELETE statement. Expected: DELETE FROM <container> [alias] [WHERE ...]")
    where = m.group("where")
    return ParsedDelete(container=m.group("container"), alias=m.group("alias"), where=where.strip() if where else None)


# ------------------------------------------------------- expression eval --
_ALLOWED_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Mod: lambda a, b: a % b,
}


def _dotted_path(node: ast.AST) -> list[str]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.insert(0, node.id)
    else:
        raise SqlEngineError("Unsupported field reference in expression.")
    return parts


def get_nested(doc: dict, path: list[str]) -> Any:
    value: Any = doc
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def set_nested(doc: dict, path: list[str], value: Any) -> None:
    node = doc
    for key in path[:-1]:
        if key not in node or not isinstance(node[key], dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


def evaluate_expression(expr: str, doc: dict, alias: Optional[str] = None) -> Any:
    """Safely evaluate a constant/arithmetic expression against `doc`."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise SqlEngineError(f"Invalid expression '{expr}': {e}") from e
    return _eval_node(tree.body, doc, alias)


def _eval_node(node: ast.AST, doc: dict, alias: Optional[str] = None) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        upper = node.id.upper()
        if upper == "NULL":
            return None
        if upper == "TRUE":
            return True
        if upper == "FALSE":
            return False
        return get_nested(doc, [node.id])
    if isinstance(node, ast.Attribute):
        return get_nested(doc, _strip_alias(_dotted_path(node), alias))
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
        left = _eval_node(node.left, doc, alias)
        right = _eval_node(node.right, doc, alias)
        return _ALLOWED_BINOPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _eval_node(node.operand, doc, alias)
        return -value if isinstance(node.op, ast.USub) else value
    raise SqlEngineError(f"Unsupported expression syntax near: {ast.dump(node)}")


# --------------------------------------------------------------- planning --
def extract_partition_key_value(doc: dict, pk_paths: list[str]):
    if not pk_paths:
        return None
    if len(pk_paths) == 1:
        return get_nested(doc, pk_paths[0].split("/"))
    return [get_nested(doc, p.split("/")) for p in pk_paths]


@dataclass
class UpdatePlanRow:
    old_doc: dict
    new_doc: dict


def plan_update(backend: CosmosBackend, database: str, parsed: ParsedUpdate, ctx=None) -> list[UpdatePlanRow]:
    select_query = f"SELECT * FROM {_select_source(parsed.container, parsed.alias)}"
    if parsed.where:
        select_query += f" WHERE {parsed.where}"
    docs = backend.query_items(database, parsed.container, select_query, ctx=ctx)
    rows = []
    for doc in docs:
        new_doc = copy.deepcopy(doc)
        for assignment in parsed.assignments:
            value = evaluate_expression(assignment.expr, doc, parsed.alias)
            set_nested(new_doc, assignment.field_path, value)
        rows.append(UpdatePlanRow(old_doc=doc, new_doc=new_doc))
    return rows


def apply_update(backend: CosmosBackend, database: str, container: str, rows: list[UpdatePlanRow], ctx=None) -> int:
    count = 0
    for row in rows:
        if ctx and ctx.cancelled:
            break
        backend.replace_item(database, container, row.new_doc, ctx=ctx, etag=row.old_doc.get("_etag"))
        count += 1
        if ctx:
            ctx.report_progress()
    return count


def plan_delete(backend: CosmosBackend, database: str, parsed: ParsedDelete, ctx=None) -> list[dict]:
    select_query = f"SELECT * FROM {_select_source(parsed.container, parsed.alias)}"
    if parsed.where:
        select_query += f" WHERE {parsed.where}"
    return backend.query_items(database, parsed.container, select_query, ctx=ctx)


def apply_delete(backend: CosmosBackend, database: str, container: str, docs: list[dict], ctx=None) -> int:
    pk_paths = backend.get_partition_key_paths(database, container, ctx=ctx)
    count = 0
    for doc in docs:
        if ctx and ctx.cancelled:
            break
        pk_value = extract_partition_key_value(doc, pk_paths)
        backend.delete_item(database, container, doc["id"], pk_value, ctx=ctx)
        count += 1
        if ctx:
            ctx.report_progress()
    return count
