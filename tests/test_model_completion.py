"""Provider terminal markers win over plausible-looking text and tool fragments."""

import json
from contextlib import contextmanager

import httpx
import pytest

from sql_agent import agent
from sql_agent.execution import ExecutionTrace
from sql_agent.openai_compat import IncompleteModelResponse, OpenAICompatibleClient
from sql_agent.sql_result import encode_sql_result
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


def _wire(mode, *choices):
    pending = iter(choices)

    def gateway(request):
        request_body = json.loads(request.content)
        assert bool(request_body.get("stream")) == (mode != "buffered")
        reply, reason = next(pending)
        if mode == "sse":
            packet = {"choices": [{"delta": reply, "finish_reason": reason}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="data: " + json.dumps(packet) + "\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": reply, "finish_reason": reason}]})

    return OpenAICompatibleClient("http://localhost/v1", "", "test", httpx.MockTransport(gateway))


def _call(name, arguments="{}"):
    return {"tool_calls": [{"index": 0, "id": name, "type": "function",
                            "function": {"name": name, "arguments": arguments}}]}


@pytest.mark.parametrize("mode", ["buffered", "fallback", "sse"])
@pytest.mark.parametrize(("reason", "reply", "expected"), [
    ("length", {"content": "半句话"}, "truncated"),
    ("length", _call("get_schema", "{"), "truncated"),
    ("content_filter", {"content": "filtered"}, "filtered"),
    ("stop", {"refusal": "filtered"}, "filtered"),
    ("unknown-private-reason", {"content": "plausible"}, "incomplete"),
    (None, {"content": "plausible"}, "incomplete"),
    ("tool_calls", {"content": "no tool"}, "incomplete"),
])
def test_provider_rejects_unfinished_json_and_streams_before_parsing_arguments(mode, reason, reply, expected):
    client = _wire(mode, (reply, reason))
    kwargs = {"messages": [], "max_tokens": 40}
    with pytest.raises(IncompleteModelResponse) as exc:
        if mode == "buffered":
            client.create(**kwargs)
        else:
            client.stream_create(**kwargs, on_text=lambda _: None)
    assert exc.value.reason == expected
    assert "private-reason" not in str(exc.value)


@pytest.mark.parametrize("mode", ["buffered", "fallback", "sse"])
async def test_truncated_final_answer_pauses_and_keeps_only_queries_already_observed(monkeypatch, mode):
    client = _wire(mode, (_call("get_schema"), "tool_calls"),
                   (_call("run_sql", '{"query":"SELECT 1"}'), "tool_calls"),
                   ({"content": "不要把截断内容当作结论"}, "length"))
    trace, calls, saved = ExecutionTrace(), [], []

    async def mcp(name, args, db_path):
        calls.append(name)
        if name == "get_schema":
            return "CREATE TABLE sales(paid INTEGER)"
        return encode_sql_result(status="success", columns=["paid"], rows=[[1]], duration_ms=1)

    async def save(index, rows):
        saved.append((index, rows))

    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    state = await agent.run_agent("为什么今年销售额下降了？", llm_client=client, interactive=True,
                                  event_sink=trace.record, verbose=False, stream_output=mode != "buffered",
                                  evidence_sink=save)
    assert state["analysis_incomplete"] and not state["response_complete"]
    assert state["incomplete_reason"] == "truncated"
    assert "不要把截断内容当作结论" not in agent.extract_final_text(state)
    assert saved == [(1, state["query_results"])]
    assert calls == ["get_schema", "run_sql"]
    assert trace.summary()["analysis_plan"]["status"] == "paused"


@pytest.mark.parametrize(("reason", "expected"), [
    ("max_tokens", "truncated"), ("model_context_window_exceeded", "truncated"),
    ("refusal", "filtered"), ("pause_turn", "incomplete"),
])
@pytest.mark.parametrize("stream", [False, True])
async def test_anthropic_does_not_dispatch_an_unfinished_batch(monkeypatch, reason, expected, stream):
    calls = []
    response = StubResponse([TextBlock("半句话"), ToolUseBlock("get_schema", {})], reason)
    client = StubClient([response])

    @contextmanager
    def response_stream(**kwargs):
        class Stream(list):
            def get_final_message(self):
                return response
        yield Stream()

    if stream:
        client.messages.stream = response_stream

    async def mcp(*args):
        calls.append(args)
        return "schema"

    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    with pytest.raises(IncompleteModelResponse) as exc:
        await agent.run_agent("查一下订单数", llm_client=client, interactive=True, verbose=False,
                              event_sink=ExecutionTrace().record, stream_output=stream)
    assert exc.value.reason == expected
    assert not calls
