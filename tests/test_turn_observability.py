"""Provider usage and metadata-only conversation diagnostics."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.execution import ExecutionTrace, model_context, token_usage
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock


def test_usage_uses_provider_total_and_preserves_cache_tokens_and_zero():
    def parse(**usage):
        return token_usage(SimpleNamespace(usage=usage))

    assert parse(prompt_tokens=4, completion_tokens=2, total_tokens=9) == {
        "input_tokens": 4, "output_tokens": 2, "total_tokens": 9,
    }
    assert parse(input_tokens=1, cache_creation_input_tokens=7, cache_read_input_tokens=9, output_tokens=0) == {
        "input_tokens": 17, "output_tokens": 0, "total_tokens": 17,
    }
    assert parse(total_tokens=0) == {"total_tokens": 0}
    assert parse(prompt_tokens=True, total_tokens=-1) is None


def test_incomplete_usage_is_not_reported_as_full_turn():
    trace = ExecutionTrace()
    for usage in [{"total_tokens": 24}, None]:
        trace.record({"type": "model_start"})
        trace.record({"type": "model_end", "usage": usage})
    stats = trace.summary()
    assert stats["usage"] is None
    assert stats["partial_usage"] == {"total_tokens": {"tokens": 24, "reported_calls": 1}}


def test_metadata_like_words_do_not_count_as_real_semantics_or_sample():
    c = model_context({"system": "System rules, no metadata.", "messages": [
        {"role": "user", "content": "past question"},
        {"role": "assistant", "content": "[Historical database result samples; may be incomplete; not current data]"},
        {"role": "user", "content": "Selected data-source field metadata follows as JSON."},
    ]})
    assert c["history_turns"] == 1
    assert c["history_sample_turns"] == 0
    assert not c["field_context"]


def test_buffered_query_persists_token_and_context_without_streaming(tmp_path, monkeypatch):
    reply = StubResponse([TextBlock("Hello.")], "end_turn")
    reply.usage = {"prompt_tokens": 33, "completion_tokens": 4, "total_tokens": 37}
    model = StubClient([reply])

    def unexpected_stream(**kwargs):
        raise AssertionError("The ordinary JSON endpoint should not switch to provider streaming")

    model.messages.stream_create = unexpected_stream
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        response = api.post("/api/query", json={"question": "hi"})
        assert response.status_code == 200, response.text
        result = response.json()
        stats = result["run_stats"]
        assert stats["usage"] == {
            "input_tokens": 33, "output_tokens": 4, "total_tokens": 37,
        }
        first = stats["steps"][0]["context"]
        assert first["question_chars"] == 2
        assert first["history_turns"] == 0 and first["tools"] == []
        assert list(model.messages.calls[0]["messages"]) == [{"role": "user", "content": "hi"}]
        detail = api.get("/api/conversations/" + result["session_id"]).json()
        assert detail["turns"][0]["run_stats"] == stats
