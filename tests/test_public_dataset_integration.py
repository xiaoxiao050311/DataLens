"""Public data integration checks. Model responses are scripted; MCP and SQLite are real."""
from __future__ import annotations

import csv
import io
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import fmean
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from sql_agent.agent import mcp_tool_runner, run_agent
from sql_agent.model_settings import ModelSettings
from sql_agent.semantic_context import build_semantic_context
from sql_agent.sources import SourceStore
from sql_agent.sql_result import decode_sql_result

FIXTURES = Path(__file__).parent / "fixtures"


def quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def read_fixture(filename, delimiter=","):
    with (FIXTURES / filename).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source, delimiter=delimiter))


CASES = [
    ("bank-marketing.csv", "uci_bank_marketing_sample.csv", ";", 200, 17,
     ("age", "job", "balance", "y"),
     ("row_count", "job_types", "average_balance"),
     "COUNT(*) AS row_count, COUNT(DISTINCT job) AS job_types, AVG(balance) AS average_balance",
     lambda rows: [len(rows), len({r["job"] for r in rows}), fmean(int(r["balance"]) for r in rows)]),
    ("winequality-white.csv", "uci_winequality_white.csv", ";", 4898, 12,
     ("fixed_acidity", "alcohol", "quality"),
     ("row_count", "average_alcohol", "average_quality"),
     "COUNT(*) AS row_count, AVG(alcohol) AS average_alcohol, AVG(quality) AS average_quality",
     lambda rows: [len(rows), fmean(float(r["alcohol"]) for r in rows), fmean(int(r["quality"]) for r in rows)]),
    ("penguins.csv", "palmer_penguins.csv", ",", 344, 8,
     ("species", "bill_length_mm", "body_mass_g", "sex"),
     ("row_count", "measured_bill_lengths", "average_bill_length"),
     "COUNT(*) AS row_count, COUNT(bill_length_mm) AS measured_bill_lengths, AVG(bill_length_mm) AS average_bill_length",
     lambda rows: [len(rows), sum(r["bill_length_mm"] != "NA" for r in rows),
                   fmean(float(r["bill_length_mm"]) for r in rows if r["bill_length_mm"] != "NA")]),
]


def tool_reply(name, arguments, identifier):
    return SimpleNamespace(stop_reason="tool_use", content=[
        SimpleNamespace(type="tool_use", name=name, input=arguments, id=identifier)
    ])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,fixture,delimiter,row_count,column_count,fields,columns,selection,expected",
    CASES, ids=["bank", "wine", "penguins"],
)
async def test_public_csv_datasets_import_profile_and_execute_through_real_mcp(
    tmp_path, filename, fixture, delimiter, row_count, column_count, fields, columns, selection, expected
):
    store = SourceStore(tmp_path / "sources")
    assert store.list() == []
    rows = read_fixture(fixture, delimiter)
    source = store.import_file(filename, (FIXTURES / fixture).read_bytes())
    table = source["tables"][0]["name"]
    db_path, _ = store.resolve(source["id"])
    before = db_path.read_bytes()
    assert len(rows) == source["row_count"] == row_count
    assert source["table_count"] == 1
    profile = store.profile(source["id"])
    assert profile["tables"][0]["row_count"] == row_count
    assert profile["tables"][0]["column_count"] == column_count
    assert len(source["tables"][0]["columns"]) == column_count
    context = build_semantic_context(profile)
    sql = f"SELECT {selection} FROM {quote_identifier(table)}"
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            assert context in kwargs["system"]
            assert {t["name"] for t in kwargs["tools"]} >= {"get_schema", "run_sql"}
            return tool_reply("get_schema", {}, "schema")
        tool_result = kwargs["messages"][-1]["content"][0]
        assert not tool_result.get("is_error")
        if len(calls) == 2:
            schema = tool_result["content"]
            assert schema.startswith("CREATE TABLE")
            assert all(field in schema for field in fields)
            return tool_reply("run_sql", {"query": sql}, "query")
        assert len(calls) == 3
        evidence = decode_sql_result(tool_result["content"])
        assert evidence["rows"][0] == pytest.approx(expected(rows))
        return SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text=f"Verified rows: {evidence['rows'][0][0]}")
        ])

    result = await run_agent(
        "Summarize the selected data using the requested statistics.",
        llm_client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        verbose=False, db_path=db_path, semantic_context=context,
        model_settings=ModelSettings("anthropic", "https://api.anthropic.com", "test-stub"),
    )
    assert len(calls) == 3
    assert result["tool_call_count"] == 2
    assert result["executed_sql"] == [sql]
    evidence, = result["query_results"]
    assert evidence["status"] == "success"
    assert tuple(evidence["columns"]) == columns
    assert len(evidence["rows"]) == 1
    assert evidence["rows"][0] == pytest.approx(expected(rows))
    assert evidence["truncated"] is False
    assert db_path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["xlsx", "sqlite"])
async def test_public_penguin_data_converted_to_related_tables(tmp_path, format):
    """Derived relational representation; no new business records or runtime datasets."""
    rows = read_fixture("palmer_penguins.csv")
    species = sorted({r["species"] for r in rows})
    keys = {name: index for index, name in enumerate(species, 1)}
    measurements = [(index, keys[r["species"]],
                     None if r["bill_length_mm"] == "NA" else float(r["bill_length_mm"]))
                    for index, r in enumerate(rows, 1)]
    lookup = [(key, name) for name, key in keys.items()]
    store = SourceStore(tmp_path / "sources")
    if format == "xlsx":
        workbook = Workbook()
        obs = workbook.active
        obs.title = "observations"
        obs.append(["observation_id", "species_id", "bill_length_mm"])
        for observation_id, species_id, bill_length_mm in measurements:
            # Exercise the common missing-value sentinel in XLSX numeric columns.
            obs.append([observation_id, species_id, "NA" if bill_length_mm is None else bill_length_mm])
        ref = workbook.create_sheet("species")
        ref.append(["species_id", "species_name"])
        for row in lookup:
            ref.append(row)
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()
        source = store.import_file("penguin-relations.xlsx", buffer.getvalue())
    else:
        original = tmp_path / "penguin-relations.sqlite"
        with closing(sqlite3.connect(original)) as db, db:
            db.execute("CREATE TABLE species (species_id INTEGER PRIMARY KEY, species_name TEXT)")
            db.execute("CREATE TABLE observations (observation_id INTEGER PRIMARY KEY, species_id INTEGER REFERENCES species(species_id), bill_length_mm REAL)")
            db.executemany("INSERT INTO species VALUES (?, ?)", lookup)
            db.executemany("INSERT INTO observations VALUES (?, ?, ?)", measurements)
        source = store.import_file(original.name, original.read_bytes())

    assert source["table_count"] == 2
    assert source["row_count"] == len(rows) + len(species)
    db_path, _ = store.resolve(source["id"])
    before = db_path.read_bytes()
    schema = await mcp_tool_runner("get_schema", {}, db_path)
    assert "observations" in schema and "species" in schema
    if format == "sqlite":
        assert "REFERENCES species" in schema
        assert before == original.read_bytes()
    result = decode_sql_result(await mcp_tool_runner("run_sql", {
        "query": "SELECT s.species_name, COUNT(*) AS n, COUNT(o.bill_length_mm) AS measured, AVG(o.bill_length_mm) AS average_bill FROM observations o JOIN species s ON o.species_id = s.species_id GROUP BY s.species_name ORDER BY s.species_name"
    }, db_path))
    assert result["status"] == "success" and not result["truncated"]
    counts = Counter(r["species"] for r in rows)
    expected = {
        name: [counts[name], len(values), fmean(values)]
        for name in species
        for values in [[float(r["bill_length_mm"]) for r in rows if r["species"] == name and r["bill_length_mm"] != "NA"]]
    }
    assert [row[0] for row in result["rows"]] == species
    for name, *values in result["rows"]:
        assert values == pytest.approx(expected[name])
    assert db_path.read_bytes() == before
