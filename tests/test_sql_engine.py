"""Unit tests for app.sql_engine."""
from __future__ import annotations

import pytest

from app.sql_engine import (
    Assignment,
    SqlEngineError,
    StatementType,
    apply_delete,
    UpdatePlanRow,
    apply_update,
    detect_statement_type,
    evaluate_expression,
    extract_partition_key_value,
    extract_select_container,
    get_nested,
    parse_delete,
    parse_set_clause,
    parse_update,
    statement_at_cursor,
    plan_delete,
    plan_update,
    prepare_select_query,
    set_nested,
    split_top_level,
)


# --------------------------------------------------------- detect_statement_type
class TestDetectStatementType:
    def test_select(self):
        assert detect_statement_type("SELECT * FROM Orders") == StatementType.SELECT

    def test_update(self):
        assert detect_statement_type("UPDATE Orders SET x = 1") == StatementType.UPDATE

    def test_delete(self):
        assert detect_statement_type("DELETE FROM Orders") == StatementType.DELETE

    def test_case_insensitive(self):
        assert detect_statement_type("select * from Orders") == StatementType.SELECT

    def test_leading_whitespace(self):
        assert detect_statement_type("   \n  SELECT * FROM Orders") == StatementType.SELECT

    def test_empty_raises(self):
        with pytest.raises(SqlEngineError):
            detect_statement_type("   ")

    def test_unsupported_keyword_raises(self):
        with pytest.raises(SqlEngineError):
            detect_statement_type("INSERT INTO Orders VALUES (1)")


# --------------------------------------------------------------- SELECT parsing
class TestExtractSelectContainer:
    def test_simple(self):
        assert extract_select_container("SELECT * FROM Orders") == "Orders"

    def test_with_where(self):
        text = "SELECT * FROM Orders WHERE Orders.status = 'open'"
        assert extract_select_container(text) == "Orders"

    def test_hyphenated_container(self):
        assert extract_select_container("SELECT * FROM document-type") == "document-type"

    def test_missing_from_raises(self):
        with pytest.raises(SqlEngineError):
            extract_select_container("SELECT * document-type")


class TestPrepareSelectQuery:
    def test_plain_identifier_untouched(self):
        text = "SELECT * FROM Orders WHERE Orders.status = 'open'"
        container, query = prepare_select_query(text)
        assert container == "Orders"
        assert query == text

    def test_hyphenated_container_rewritten_to_root(self):
        text = "SELECT * FROM document-type WHERE id = '1'"
        container, query = prepare_select_query(text)
        assert container == "document-type"
        assert query == "SELECT * FROM ROOT WHERE id = '1'"

    def test_hyphenated_container_with_alias_preserved(self):
        text = "SELECT * FROM document-type d WHERE d.status = 'open'"
        container, query = prepare_select_query(text)
        assert container == "document-type"
        assert query == "SELECT * FROM ROOT d WHERE d.status = 'open'"

    def test_missing_from_raises(self):
        with pytest.raises(SqlEngineError):
            prepare_select_query("SELECT * document-type")


# --------------------------------------------------------------- split_top_level
class TestSplitTopLevel:
    def test_simple_comma_split(self):
        assert split_top_level("a = 1, b = 2") == ["a = 1", "b = 2"]

    def test_ignores_commas_in_quotes(self):
        assert split_top_level("a = 'x, y', b = 2") == ["a = 'x, y'", "b = 2"]

    def test_ignores_commas_in_parens(self):
        assert split_top_level("a = f(1, 2), b = 3") == ["a = f(1, 2)", "b = 3"]

    def test_single_part_no_separator(self):
        assert split_top_level("a = 1") == ["a = 1"]

    def test_empty_string(self):
        assert split_top_level("") == []


# ------------------------------------------------------------------ SET clause
class TestParseSetClause:
    def test_single_assignment(self):
        result = parse_set_clause("status = 'reviewed'")
        assert result == [Assignment(field_path=["status"], expr="'reviewed'")]

    def test_multiple_assignments(self):
        result = parse_set_clause("status = 'reviewed', total = 10")
        assert result == [
            Assignment(field_path=["status"], expr="'reviewed'"),
            Assignment(field_path=["total"], expr="10"),
        ]

    def test_nested_field_path(self):
        result = parse_set_clause("address.city = 'NYC'")
        assert result == [Assignment(field_path=["address", "city"], expr="'NYC'")]

    def test_alias_stripped_from_field(self):
        result = parse_set_clause("o.address.city = 'NYC'", alias="o")
        assert result == [Assignment(field_path=["address", "city"], expr="'NYC'")]

    def test_missing_equals_raises(self):
        with pytest.raises(SqlEngineError):
            parse_set_clause("status 'reviewed'")

    def test_invalid_field_name_raises(self):
        with pytest.raises(SqlEngineError):
            parse_set_clause("1field = 'x'")

    def test_empty_clause_raises(self):
        with pytest.raises(SqlEngineError):
            parse_set_clause("")


# --------------------------------------------------------------- UPDATE parsing
class TestParseUpdate:
    def test_without_alias(self):
        parsed = parse_update("UPDATE Orders SET status = 'reviewed' WHERE Orders.status = 'pending'")
        assert parsed.container == "Orders"
        assert parsed.alias is None
        assert parsed.assignments == [Assignment(field_path=["status"], expr="'reviewed'")]
        assert parsed.where == "Orders.status = 'pending'"

    def test_with_alias(self):
        parsed = parse_update("UPDATE Orders o SET total = o.price * o.quantity WHERE o.id = '123'")
        assert parsed.container == "Orders"
        assert parsed.alias == "o"
        assert parsed.assignments[0].expr == "o.price * o.quantity"
        assert parsed.where == "o.id = '123'"

    def test_no_where_clause(self):
        parsed = parse_update("UPDATE Orders SET status = 'reviewed'")
        assert parsed.where is None

    def test_hyphenated_container(self):
        parsed = parse_update("UPDATE document-type d SET status = 'reviewed' WHERE d.status = 'pending'")
        assert parsed.container == "document-type"
        assert parsed.alias == "d"

    def test_with_as_keyword(self):
        parsed = parse_update("UPDATE Orders AS o SET status = 'reviewed'")
        assert parsed.alias == "o"

    def test_malformed_raises(self):
        with pytest.raises(SqlEngineError):
            parse_update("UPDATE Orders status = 'reviewed'")


# --------------------------------------------------------------- DELETE parsing
class TestParseDelete:
    def test_without_alias(self):
        parsed = parse_delete("DELETE FROM Orders WHERE Orders.status = 'cancelled'")
        assert parsed.container == "Orders"
        assert parsed.alias is None
        assert parsed.where == "Orders.status = 'cancelled'"

    def test_with_alias(self):
        parsed = parse_delete("DELETE FROM Orders o WHERE o.id = '123'")
        assert parsed.alias == "o"
        assert parsed.where == "o.id = '123'"

    def test_no_where_clause(self):
        parsed = parse_delete("DELETE FROM Orders")
        assert parsed.where is None

    def test_hyphenated_container(self):
        parsed = parse_delete("DELETE FROM document-type WHERE id = '1'")
        assert parsed.container == "document-type"

    def test_malformed_raises(self):
        with pytest.raises(SqlEngineError):
            parse_delete("DELETE Orders")


# ------------------------------------------------------------- expression eval
class TestEvaluateExpression:
    def test_string_literal(self):
        assert evaluate_expression("'hello'", {}) == "hello"

    def test_number_literal(self):
        assert evaluate_expression("42", {}) == 42

    def test_null_literal(self):
        assert evaluate_expression("NULL", {}) is None

    def test_true_false_literals(self):
        assert evaluate_expression("TRUE", {}) is True
        assert evaluate_expression("FALSE", {}) is False

    def test_field_reference(self):
        assert evaluate_expression("price", {"price": 10}) == 10

    def test_missing_field_is_none(self):
        assert evaluate_expression("missing", {"price": 10}) is None

    def test_arithmetic(self):
        doc = {"price": 10, "quantity": 3}
        assert evaluate_expression("price * quantity", doc) == 30

    def test_arithmetic_with_alias(self):
        doc = {"price": 10, "quantity": 3}
        assert evaluate_expression("o.price * o.quantity", doc, alias="o") == 30

    def test_nested_field_via_dotted_path(self):
        doc = {"address": {"city": "NYC"}}
        assert evaluate_expression("address.city", doc) == "NYC"

    def test_unary_minus(self):
        assert evaluate_expression("-price", {"price": 10}) == -10

    def test_all_binops(self):
        doc = {"a": 10, "b": 3}
        assert evaluate_expression("a + b", doc) == 13
        assert evaluate_expression("a - b", doc) == 7
        assert evaluate_expression("a / b", doc) == pytest.approx(10 / 3)
        assert evaluate_expression("a % b", doc) == 1

    def test_invalid_syntax_raises(self):
        with pytest.raises(SqlEngineError):
            evaluate_expression("price *", {})

    def test_unsupported_construct_raises(self):
        with pytest.raises(SqlEngineError):
            evaluate_expression("price if True else 0", {})


# --------------------------------------------------------------- nested access
class TestNestedAccess:
    def test_get_nested_simple(self):
        assert get_nested({"a": 1}, ["a"]) == 1

    def test_get_nested_deep(self):
        assert get_nested({"a": {"b": {"c": 3}}}, ["a", "b", "c"]) == 3

    def test_get_nested_missing_returns_none(self):
        assert get_nested({"a": 1}, ["b"]) is None

    def test_get_nested_non_dict_intermediate_returns_none(self):
        assert get_nested({"a": 1}, ["a", "b"]) is None

    def test_set_nested_simple(self):
        doc = {}
        set_nested(doc, ["a"], 1)
        assert doc == {"a": 1}

    def test_set_nested_creates_intermediate_dicts(self):
        doc = {}
        set_nested(doc, ["a", "b", "c"], 5)
        assert doc == {"a": {"b": {"c": 5}}}

    def test_set_nested_overwrites_non_dict_intermediate(self):
        doc = {"a": 1}
        set_nested(doc, ["a", "b"], 2)
        assert doc == {"a": {"b": 2}}


# --------------------------------------------------------- partition key value
class TestExtractPartitionKeyValue:
    def test_no_partition_key(self):
        assert extract_partition_key_value({"id": "1"}, []) is None

    def test_single_partition_key(self):
        doc = {"status": "open"}
        assert extract_partition_key_value(doc, ["status"]) == "open"

    def test_nested_partition_key(self):
        doc = {"address": {"city": "NYC"}}
        assert extract_partition_key_value(doc, ["address/city"]) == "NYC"

    def test_composite_partition_key(self):
        doc = {"status": "open", "region": "us"}
        assert extract_partition_key_value(doc, ["status", "region"]) == ["open", "us"]


# ----------------------------------------------------------- planning/applying
class FakeBackend:
    """Minimal stand-in for CosmosBackend used by plan_update/plan_delete."""

    def __init__(self, docs, pk_paths=None):
        self.docs = docs
        self.pk_paths = pk_paths or []
        self.queries: list[str] = []
        self.replaced: list[dict] = []
        self.deleted: list[tuple] = []

    def query_items(self, database, container, query_text, parameters=None, max_items=None, ctx=None):
        self.queries.append(query_text)
        return self.docs

    def get_partition_key_paths(self, database, container, ctx=None):
        return self.pk_paths

    def replace_item(self, database, container, item, ctx=None, etag=None):
        self.etags = getattr(self, 'etags', []) + [etag]
        self.replaced.append(item)
        return item

    def delete_item(self, database, container, item_id, partition_key, ctx=None):
        self.deleted.append((item_id, partition_key))


class TestPlanAndApplyUpdate:
    def test_plan_update_computes_new_values(self):
        docs = [{"id": "1", "price": 10, "quantity": 2}]
        backend = FakeBackend(docs)
        parsed = parse_update("UPDATE Orders SET total = price * quantity WHERE status = 'pending'")
        rows = plan_update(backend, "db", parsed)
        assert len(rows) == 1
        assert rows[0].old_doc == docs[0]
        assert rows[0].new_doc["total"] == 20
        assert "total" not in rows[0].old_doc

    def test_plan_update_builds_select_query(self):
        backend = FakeBackend([])
        parsed = parse_update("UPDATE Orders o SET status = 'x' WHERE o.status = 'pending'")
        plan_update(backend, "db", parsed)
        assert backend.queries == ["SELECT * FROM Orders o WHERE o.status = 'pending'"]

    def test_plan_update_hyphenated_container_uses_root(self):
        backend = FakeBackend([])
        parsed = parse_update("UPDATE document-type d SET status = 'x' WHERE d.status = 'pending'")
        plan_update(backend, "db", parsed)
        assert backend.queries == ["SELECT * FROM ROOT d WHERE d.status = 'pending'"]

    def test_apply_update_calls_replace_for_each_row(self):
        docs = [{"id": "1", "price": 10, "quantity": 2}, {"id": "2", "price": 5, "quantity": 1}]
        backend = FakeBackend(docs)
        parsed = parse_update("UPDATE Orders SET total = price * quantity")
        rows = plan_update(backend, "db", parsed)
        count = apply_update(backend, "db", "Orders", rows)
        assert count == 2
        assert len(backend.replaced) == 2
        assert backend.replaced[0]["total"] == 20


class TestPlanAndApplyDelete:
    def test_plan_delete_returns_matching_docs(self):
        docs = [{"id": "1"}, {"id": "2"}]
        backend = FakeBackend(docs)
        parsed = parse_delete("DELETE FROM Orders WHERE status = 'cancelled'")
        result = plan_delete(backend, "db", parsed)
        assert result == docs
        assert backend.queries == ["SELECT * FROM Orders WHERE status = 'cancelled'"]

    def test_plan_delete_hyphenated_container_uses_root(self):
        backend = FakeBackend([])
        parsed = parse_delete("DELETE FROM document-type WHERE id = '1'")
        plan_delete(backend, "db", parsed)
        assert backend.queries == ["SELECT * FROM ROOT WHERE id = '1'"]

    def test_apply_delete_uses_partition_key(self):
        docs = [{"id": "1", "status": "open"}]
        backend = FakeBackend(docs, pk_paths=["status"])
        count = apply_delete(backend, "db", "Orders", docs)
        assert count == 1
        assert backend.deleted == [("1", "open")]

    def test_apply_delete_no_partition_key(self):
        docs = [{"id": "1"}]
        backend = FakeBackend(docs, pk_paths=[])
        apply_delete(backend, "db", "Orders", docs)
        assert backend.deleted == [("1", None)]


def test_statement_at_cursor():
    t = "SELECT * FROM a;\nSELECT * FROM b\nWHERE x = 'a;b'\n\nDELETE FROM c"
    assert statement_at_cursor(t, 3) == "SELECT * FROM a"
    assert statement_at_cursor(t, t.index("WHERE")) == "SELECT * FROM b\nWHERE x = 'a;b'"
    assert statement_at_cursor(t, len(t)) == "DELETE FROM c"
    # cursor on the blank line falls back to the preceding statement
    assert statement_at_cursor(t, t.index("\n\n") + 1) == "SELECT * FROM b\nWHERE x = 'a;b'"
    assert statement_at_cursor("  \n", 1) == ""


class TestApplyCancellationAndEtag:
    class Ctx:
        def __init__(self, cancel_after):
            self.cancel_after, self.progress = cancel_after, 0

        @property
        def cancelled(self):
            return self.progress >= self.cancel_after

        def report_progress(self):
            self.progress += 1

    def test_apply_update_passes_etag(self):
        backend = FakeBackend([])
        rows = [UpdatePlanRow(old_doc={"id": "1", "_etag": "e1"}, new_doc={"id": "1"}),
                UpdatePlanRow(old_doc={"id": "2"}, new_doc={"id": "2"})]
        assert apply_update(backend, "db", "c", rows) == 2
        assert backend.etags == ["e1", None]

    def test_apply_update_stops_on_cancel(self):
        backend = FakeBackend([])
        rows = [UpdatePlanRow(old_doc={"id": str(i)}, new_doc={"id": str(i)}) for i in range(5)]
        assert apply_update(backend, "db", "c", rows, ctx=self.Ctx(2)) == 2
        assert len(backend.replaced) == 2

    def test_apply_delete_stops_on_cancel(self):
        backend = FakeBackend([], pk_paths=["id"])
        docs = [{"id": str(i)} for i in range(5)]
        assert apply_delete(backend, "db", "c", docs, ctx=self.Ctx(3)) == 3
        assert len(backend.deleted) == 3
