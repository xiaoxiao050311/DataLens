"""Repeated provider-side previews retain the original SQL envelope dimensions."""

import json

from sql_agent.agent import _provider_messages
from sql_agent.compaction import pack_chat_request
from sql_agent.context import model_result
from sql_agent.sql_result import encode_sql_result


def test_older_tool_result_compaction_preserves_query_identity_row_count_and_sql_truncation():
    source = json.loads(encode_sql_result(status="success", duration_ms=1, columns=["name"],
                                          rows=[["一" * 150] for _ in range(100)],
                                          truncated=True, truncation_reason="row_limit"))
    blocks = [{"type": "tool_result", "tool_use_id": str(i),
               "content": json.dumps({"evidence_ref": f"[[query:{i}]]", **source})} for i in (1, 2)]
    initial = _provider_messages([{"role": "user", "content": blocks}])
    first = json.loads(initial[0]["content"][0]["content"])
    packed, info, _ = pack_chat_request({"system": "Demo", "messages": initial}, [], None)
    assert info["trimmed_tool_results"] == 1
    second = json.loads(packed["messages"][0]["content"][0]["content"])
    assert 0 < len(second["rows"]) < len(first["rows"]) < len(source["rows"])
    assert first["original_returned_rows"] == second["original_returned_rows"] == 100
    assert second["model_preview_only"] and second["truncated"]
    assert second["truncation_reason"] == "row_limit"
    assert second["evidence_ref"] == "[[query:1]]"
    assert len(json.loads(blocks[0]["content"])["rows"]) == 100


def test_repeatedly_clipped_wide_header_does_not_become_zero_column_source():
    raw = {"columns": ["x" * 400] * 5, "rows": [[1] * 5], "status": "success"}
    first = json.loads(model_result(raw, "[[query:3]]", budget=1024))
    assert not first["columns"] and not first["rows"]
    # Re-packing a prior minimal preview under a tighter cap must never reset its dimensions.
    second = json.loads(model_result(first, "[[query:3]]", budget=128))
    assert second["original_column_count"] == 5
    assert second["original_returned_rows"] == 1
    assert second["truncated"] and second["model_preview_only"]
