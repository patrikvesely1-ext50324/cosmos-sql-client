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

Cross-container subqueries
--------------------------
Cosmos DB can't run `x IN (SELECT ... FROM <other-container> ...)`. Before a
statement runs, `resolve_subqueries` executes each such inner SELECT against
its own container and replaces it with a literal list: `x IN ("a", "b")`.
Native intra-document subqueries (`FROM t IN c.tags`, EXISTS, ARRAY) and
correlated subqueries are not handled.
"""
from __future__ import annotations

import ast
import copy
import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional, Union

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


# ------------------------------------------------------------ subqueries --
_IN_SUBQUERY_RE = re.compile(r"\b(NOT\s+)?IN\s*\(\s*SELECT\b", re.IGNORECASE)
_FIRST_FROM_IN_RE = re.compile(r"\bFROM\s+[A-Za-z_][A-Za-z0-9_]*\s+IN\b", re.IGNORECASE)
_FIRST_FROM_RE = re.compile(r"\bFROM\b", re.IGNORECASE)


def _mask_strings(text: str) -> str:
    """Blank out the contents of string literals (same length, quotes kept)."""
    out = list(text)
    quote: Optional[str] = None
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and i + 1 < len(text):
                out[i] = out[i + 1] = " "
                i += 1
            elif c == quote:
                quote = None
            else:
                out[i] = " "
        elif c in "'\"":
            quote = c
        i += 1
    return "".join(out)


def _matching_paren(masked: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(masked)):
        if masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise SqlEngineError("Unbalanced parentheses in subquery.")


_OPERAND_KEYWORDS = frozenset({
    "NOT", "AND", "OR", "WHERE", "IN", "BETWEEN", "LIKE", "SELECT", "VALUE",
    "FROM", "BY", "ON", "JOIN", "EXISTS",
})


def _operand_start(masked: str, end: int) -> int:
    """Index where the operand that ends at `end` begins (path, indexes, FN(...)).

    An identifier before a balanced `(...)` is a function name unless it is a
    SQL keyword (e.g. `NOT(a.k)`, `AND(a.k)`), in which case the operand starts
    at the `(`.
    """
    i = end
    while i > 0 and masked[i - 1].isspace():
        i -= 1
    while i > 0:
        c = masked[i - 1]
        if c in ")]":
            opener = "(" if c == ")" else "["
            depth = 0
            j = i - 1
            while j >= 0:
                if masked[j] == c:
                    depth += 1
                elif masked[j] == opener:
                    depth -= 1
                    if depth == 0:
                        break
                j -= 1
            if j < 0:
                break
            if c == ")":
                k = j
                while k > 0 and (masked[k - 1].isalnum() or masked[k - 1] in "_$."):
                    k -= 1
                if masked[k:j].upper() in _OPERAND_KEYWORDS:
                    i = j
                    break
            i = j
        elif c.isalnum() or c in "_$.":
            i -= 1
        else:
            break
    return i


def _subquery_values(backend: CosmosBackend, database: str, inner: str, ctx) -> list:
    container, query_text = prepare_select_query(inner)
    rows = backend.query_items(database, container, query_text, ctx=ctx)
    values: list = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            if not row:
                continue
            if len(row) != 1:
                raise SqlEngineError(
                    "A subquery must project exactly one value; use SELECT VALUE <field> "
                    "or select a single field."
                )
            row = next(iter(row.values()))
        key = json.dumps(row, sort_keys=True)
        if key not in seen:
            seen.add(key)
            values.append(row)
    return values


def resolve_subqueries(backend: CosmosBackend, database: str, text: str, ctx=None) -> str:
    """Replace each `[NOT] IN (SELECT ...)` with a literal list of the inner results.

    The inner SELECT runs against its own container; nested subqueries are
    resolved innermost first. An empty result turns the whole predicate into
    `false` (IN) or `IS_DEFINED(<operand>)` (NOT IN). The NOT IN form keeps
    documents whose operand is undefined out, matching Cosmos semantics for a
    non-empty list.
    """
    pos = 0
    while True:
        masked = _mask_strings(text)
        m = _IN_SUBQUERY_RE.search(masked, pos)
        if not m:
            return text
        open_idx = masked.index("(", m.start())
        close_idx = _matching_paren(masked, open_idx)
        body = text[open_idx + 1:close_idx]
        masked_body = masked[open_idx + 1:close_idx]
        from_m = _FIRST_FROM_RE.search(masked_body)
        if from_m and _FIRST_FROM_IN_RE.match(masked_body, from_m.start()):
            pos = close_idx + 1  # native intra-document subquery
            continue
        inner = resolve_subqueries(backend, database, body.strip(), ctx=ctx)
        values = _subquery_values(backend, database, inner, ctx)
        negated = bool(m.group(1))
        if values:
            literal = ", ".join(json.dumps(v) for v in values)
            replacement = f"{'NOT ' if negated else ''}IN ({literal})"
            start = m.start()
        else:
            start = _operand_start(masked, m.start())
            operand = text[start:m.start()].strip()
            if negated:
                replacement = f"IS_DEFINED({operand})"
            else:
                replacement = "false"
            if start > 0 and (masked[start - 1].isalnum() or masked[start - 1] in "_$"):
                replacement = " " + replacement  # e.g. `AND(a.k)` -> `AND IS_DEFINED(...)`
        text = text[:start] + replacement + text[close_idx + 1:]
        pos = start + len(replacement)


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
    field_path: list[Union[str, int]]
    expr: str


def _strip_alias(field_path: list, alias: Optional[str]) -> list:
    """Drop a leading table-alias segment (e.g. `d.period` -> `period` when alias is `d`)."""
    first = field_path[0] if field_path else None
    if alias and len(field_path) > 1 and isinstance(first, str) and first.lower() == alias.lower():
        return field_path[1:]
    return field_path


_FIELD_HEAD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FIELD_SEG_RE = re.compile(
    r"""\.([A-Za-z_][A-Za-z0-9_]*)|\[(?:(\d+)|"([^"]*)"|'([^']*)')\]"""
)


def _parse_field_path(field_str: str) -> list[Union[str, int]]:
    head = _FIELD_HEAD_RE.match(field_str)
    if not head:
        raise SqlEngineError(f"Invalid field name in SET clause: '{field_str}'")
    path: list[Union[str, int]] = [head.group(0)]
    pos = head.end()
    while pos < len(field_str):
        m = _FIELD_SEG_RE.match(field_str, pos)
        if not m:
            raise SqlEngineError(f"Invalid field name in SET clause: '{field_str}'")
        if m.group(1) is not None:
            path.append(m.group(1))
        elif m.group(2) is not None:
            path.append(int(m.group(2)))
        else:
            path.append(m.group(3) if m.group(3) is not None else m.group(4))
        pos = m.end()
    return path


def _split_assignment(part: str) -> tuple[str, str]:
    """Split `field = expr` on the first `=` outside quotes."""
    quote: Optional[str] = None
    for i, ch in enumerate(part):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "=":
            return part[:i], part[i + 1:]
    raise SqlEngineError(f"Invalid SET clause fragment (expected field = expr): '{part}'")


def parse_set_clause(set_clause: str, alias: Optional[str] = None) -> list[Assignment]:
    assignments = []
    for part in split_top_level(set_clause, ","):
        field_str, expr_str = _split_assignment(part)
        field_path = _strip_alias(_parse_field_path(field_str.strip()), alias)
        assignments.append(Assignment(field_path=field_path, expr=expr_str.strip()))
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


def _dotted_path(node: ast.AST) -> list[Union[str, int]]:
    parts: list[Union[str, int]] = []
    while True:
        if isinstance(node, ast.Attribute):
            parts.insert(0, node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript):
            idx = node.slice
            if not (isinstance(idx, ast.Constant) and isinstance(idx.value, (str, int))
                    and not isinstance(idx.value, bool)):
                raise SqlEngineError("Unsupported index in expression (use a constant int or string).")
            if isinstance(idx.value, int) and idx.value < 0:
                raise SqlEngineError("Negative array index is not supported.")
            parts.insert(0, idx.value)
            node = node.value
        else:
            break
    if isinstance(node, ast.Name):
        parts.insert(0, node.id)
    else:
        raise SqlEngineError("Unsupported field reference in expression.")
    return parts


def get_nested(doc: dict, path: list[Union[str, int]]) -> Any:
    value: Any = doc
    for key in path:
        if isinstance(key, int):
            if not isinstance(value, list) or not 0 <= key < len(value):
                return None
        elif not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _path_text(path: list[Union[str, int]]) -> str:
    return "".join(f"[{k}]" if isinstance(k, int) else (f".{k}" if i else str(k)) for i, k in enumerate(path))


def set_nested(doc: dict, path: list[Union[str, int]], value: Any) -> None:
    node: Any = doc
    for i, key in enumerate(path):
        last = i == len(path) - 1
        if isinstance(key, int):
            if not isinstance(node, list) or not 0 <= key < len(node):
                doc_id = doc.get("id") if isinstance(doc, dict) else None
                where = f" in document '{doc_id}'" if doc_id is not None else ""
                raise SqlEngineError(
                    f"Cannot set '{_path_text(path)}': array element [{key}] does not exist{where}. "
                    "Add a WHERE filter such as ARRAY_LENGTH(d.parts) > 0."
                )
        if last:
            node[key] = value
            return
        if isinstance(key, str):
            want = list if isinstance(path[i + 1], int) else dict
            if key not in node or not isinstance(node[key], want):
                node[key] = {} if want is dict else None
        node = node[key]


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
    if isinstance(node, (ast.Attribute, ast.Subscript)):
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
