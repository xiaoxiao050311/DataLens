import json

import pytest

from sql_agent.semantic_context import SemanticContextTracker


def _metadata(text):
    return json.loads(text.split("\n", 1)[1])


def _schema(*tables):
    return "Selected schema:\n" + json.dumps({"tables": [
        {"table": table, "columns": [[name, "REAL"] for name in names]}
        for table, names in tables
    ]})


def _field(name, role="measure", status="auto", **extra):
    return {"name": name, "storage_type": "REAL", "semantic": {"role": role, "status": status, **extra}}


def test_selected_schema_intersects_profile_before_budget_then_sends_only_new_fields():
    profile = {"tables": [
        {"name": "archive", "columns": [_field(f"archived_{i}", status="confirmed") for i in range(40)]},
        {"name": "sales", "columns": [
            _field("daily_revenue"),
            _field("total", status="confirmed", unit="CNY", aggregation="sum"),
            _field("obsolete_total", status="confirmed", unit="USD"),
        ]},
        {"name": "returns", "columns": [_field("amount", status="confirmed", unit="CNY")]},
    ]}
    tracker = SemanticContextTracker(profile, 2400, relevant_to="archive daily_revenue")
    assert tracker.for_schema("Schema catalog:\n{}") == ""
    first = tracker.for_schema(_schema(("sales", ["daily_revenue", "total", "absent"])), targeted=True)
    result = _metadata(first)
    assert result["omitted_field_count"] == 0
    assert [(field["table"], field["column"]) for field in result["fields"]] == [
        ("sales", "total"), ("sales", "daily_revenue"),
    ]
    assert result["fields"][0]["unit"] == "CNY" and result["fields"][0]["aggregation"] == "sum"
    assert tracker.for_schema(_schema(("sales", ["total"])), targeted=True) == ""
    second = tracker.for_schema(_schema(("returns", ["amount"]), ("sales", ["total"])), targeted=True)
    assert [(field["table"], field["column"]) for field in _metadata(second)["fields"]] == [("returns", "amount")]
    assert len(first) + len(second) + 4 <= 2400


def test_empty_failed_or_malformed_selection_never_expands_to_whole_profile():
    tracker = SemanticContextTracker({"tables": [{"name": "sales", "columns": [_field("total")]}]})
    for schema in (
        _schema(("sales", [])), _schema(("Sales", ["total"])), _schema(("sales", ["TOTAL"])),
        _schema(("absent", ["total"])), "Selected schema:\n{broken", "CREATE TABLE sales (total REAL)",
    ):
        assert tracker.for_schema(schema, targeted=True) == ""


def test_small_legacy_ddl_is_read_for_verified_columns_and_no_raw_ddl_is_executed():
    profile = {"tables": [
        {"name": 'pay "line"', "columns": [_field("sum/计"), _field("double_total"), _field("absent")]},
        {"name": "second", "columns": [_field("total"), _field("absent")]},
        {"name": "not_read", "columns": [_field("anything")]},
    ]}
    tracker = SemanticContextTracker(profile)
    structure = '''CREATE TABLE "pay ""line""" (
        [sum/计] REAL DEFAULT (0), -- no metadata for text or commas in constraints
        double_total AS ([sum/计] * 2), CHECK ('comma,a' != '')
    ) STRICT

    CREATE TABLE second (total REAL, UNIQUE (total))'''
    result = _metadata(tracker.for_schema(structure))["fields"]
    assert {(field["table"], field["column"]) for field in result} == {
        ('pay "line"', 'sum/计'), ('pay "line"', "double_total"), ("second", "total"),
    }
    assert tracker.for_schema(_schema(("second", ["total"])), targeted=True) == ""


def test_metadata_total_chars_are_bounded_across_more_than_two_schema_reads():
    profile = {"tables": [{"name": f"t{i}", "columns": [_field("value")]} for i in range(12)]}
    max_chars = 2200
    tracker = SemanticContextTracker(profile, max_chars)
    responses = [tracker.for_schema(_schema((f"t{i}", ["value"])), targeted=True) for i in range(12)]
    assert responses[0] and responses[1]
    assert not responses[-1]
    assert sum(len(part) + 2 for part in responses if part) <= max_chars


@pytest.mark.asyncio
async def test_real_mcp_tool_reads_attach_scoped_metadata_to_model_without_repeating(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from types import SimpleNamespace

    from sql_agent.agent import run_agent
    from sql_agent.model_settings import ModelSettings

    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    path = tmp_path / "wide.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE sales (total REAL)")
        db.execute("CREATE TABLE returns (amount REAL)")
        db.execute("CREATE TABLE archive (" + ",".join(
            f"long_archived_stale_column_label_{i:02} REAL DEFAULT (1234567890)" for i in range(95)
        ) + ")")
        db.commit()
    profile = {"tables": [
        {"name": "archive", "columns": [_field(f"long_archived_stale_column_label_{i:02}") for i in range(40)]},
        {"name": "sales", "columns": [_field("total", status="confirmed", unit="CNY"), _field("stale")]},
        {"name": "returns", "columns": [_field("amount", status="confirmed", unit="CNY")]},
    ]}
    loads = 0
    count = 0

    async def load():
        nonlocal loads
        loads += 1
        return SemanticContextTracker(profile, 4500, relevant_to="total sales and returns")

    def tool(name, arguments):
        return SimpleNamespace(stop_reason="tool_use", content=[
            SimpleNamespace(type="tool_use", name=name, input=arguments, id=f"tool-{count}"),
        ])

    def create(**request):
        nonlocal count
        count += 1
        if count == 1:
            return tool("get_schema", {})
        result, = request["messages"][-1]["content"]
        text = result["content"]
        if count == 2:
            assert text.startswith("Schema catalog:")
            assert "field_semantics" not in text and loads == 0
            return tool("get_schema", {"tables": ["sales"]})
        if count == 3:
            assert not result.get("is_error")
            fields = _metadata(text.split("\n\n", 1)[1])["fields"]
            assert [(f["table"], f["column"], f["unit"]) for f in fields] == [("sales", "total", "CNY")]
            assert "long_archived" not in text and "stale" not in text
            return tool("get_schema", {"tables": ["returns", "sales"]})
        if count == 4:
            fields = _metadata(text.split("\n\n", 1)[1])["fields"]
            assert [(f["table"], f["column"]) for f in fields] == [("returns", "amount")]
            return tool("get_schema", {"tables": ["sales"]})
        if count == 5:
            assert "field_semantics" not in text
            return tool("run_sql", {"query": "SELECT SUM(total) FROM sales"})
        assert count == 6
        assert json.loads(text)["rows"] == [[None]]
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="No rows.")])

    result = await run_agent("What are total sales and returns?", llm_client=SimpleNamespace(
        messages=SimpleNamespace(create=create),
    ), db_path=path, interactive=True, stream_output=False, verbose=False,
        model_settings=ModelSettings("anthropic", "https://api.anthropic.com", "synthetic",
                                     context_window=12000),
        schema_semantics_loader=load)
    assert loads == 1 and count == 6
    assert result["query_results"][0]["rows"] == [[None]]


def test_frozen_source_units_require_actual_unambiguous_projection():
    profile = {"tables":[{"name":"sales","columns":[
        _field("total",status="confirmed",unit="CNY分",aggregation="sum"),
        _field("units",status="auto",unit="件",aggregation="sum"),
        _field("unseen",status="confirmed",unit="不应发送"),
    ]}, {"name":"archive","columns":[_field("total",status="confirmed",unit="另一单位")]}]}
    tracker = SemanticContextTracker(profile)
    tracker.for_schema(_schema(("sales",["total","units"]),("archive",["total"])),targeted=True)
    fields = tracker.confirmed_for_query('SELECT SUM(s.total), units FROM sales AS s WHERE units > 0')
    assert [(f["column"],f["unit"]) for f in fields] == [("total","CNY分"),("units","件")]
    assert fields[0]["status"] == "user_confirmed" and fields[0]["aggregation"] == "sum"
    assert fields[1]["status"] == "unit_confirmed" and "aggregation" not in fields[1]
    assert not tracker.confirmed_for_query("SELECT 1 AS total, 2 units FROM sales")
    assert not tracker.confirmed_for_query("SELECT 'total' FROM sales")
    assert not tracker.confirmed_for_query("SELECT unseen FROM sales")
    assert not tracker.confirmed_for_query("SELECT sales.total FROM sales s JOIN archive a ON a.total = s.total")
    assert not tracker.confirmed_for_query("SELECT sales.total FROM sales s, archive a")
