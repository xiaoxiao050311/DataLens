"""End-to-end import and real MCP query checks using attributed public datasets."""

from __future__ import annotations

from pathlib import Path

import pytest

from sql_agent.agent import mcp_tool_runner
from sql_agent.sources import SourceStore
from sql_agent.sql_result import decode_sql_result


FIXTURES = Path(__file__).parent / "fixtures"


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


@pytest.mark.asyncio
async def test_public_csv_datasets_import_profile_and_execute_through_real_mcp(tmp_path):
    store = SourceStore(tmp_path / "sources")
    cases = [
        {
            "filename": "bank-marketing.csv",
            "fixture": "uci_bank_marketing_sample.csv",
            "schema_fields": ("age", "job", "balance", "y"),
            "query": lambda table: (
                f"SELECT COUNT(*) AS row_count, COUNT(DISTINCT job) AS job_types, "
                f"AVG(balance) AS average_balance FROM {table}"
            ),
            "expected_rows": 200,
            "expected_columns": ("row_count", "job_types", "average_balance"),
            "expected_first_value": 200,
        },
        {
            "filename": "winequality-white.csv",
            "fixture": "uci_winequality_white.csv",
            "schema_fields": ("fixed_acidity", "alcohol", "quality"),
            "query": lambda table: (
                f"SELECT COUNT(*) AS row_count, AVG(alcohol) AS average_alcohol, "
                f"AVG(quality) AS average_quality FROM {table}"
            ),
            "expected_rows": 4898,
            "expected_columns": ("row_count", "average_alcohol", "average_quality"),
            "expected_first_value": 4898,
        },
        {
            "filename": "penguins.csv",
            "fixture": "palmer_penguins.csv",
            "schema_fields": ("species", "bill_length_mm", "body_mass_g", "sex"),
            "query": lambda table: (
                f"SELECT COUNT(*) AS row_count, COUNT(bill_length_mm) AS measured_bill_lengths, "
                f"AVG(bill_length_mm) AS average_bill_length FROM {table}"
            ),
            "expected_rows": 344,
            "expected_columns": ("row_count", "measured_bill_lengths", "average_bill_length"),
            "expected_first_value": 344,
        },
    ]

    for case in cases:
        source = store.import_file(case["filename"], (FIXTURES / case["fixture"]).read_bytes())
        table_name = source["tables"][0]["name"]
        table = quote_identifier(table_name)
        db_path, _ = store.resolve(source["id"])

        assert source["row_count"] == case["expected_rows"]
        assert source["table_count"] == 1
        assert len(source["tables"][0]["columns"]) >= len(case["schema_fields"])
        profile = store.profile(source["id"])
        assert profile["tables"][0]["row_count"] == case["expected_rows"]
        assert profile["tables"][0]["column_count"] == len(source["tables"][0]["columns"])

        schema = await mcp_tool_runner("get_schema", {}, db_path)
        assert schema.startswith("CREATE TABLE")
        for field in case["schema_fields"]:
            assert field in schema

        raw_result = await mcp_tool_runner("run_sql", {"query": case["query"](table)}, db_path)
        result = decode_sql_result(raw_result)
        assert result["status"] == "success"
        assert tuple(result["columns"]) == case["expected_columns"]
        assert result["rows"][0][0] == case["expected_first_value"]
        assert result["truncated"] is False
