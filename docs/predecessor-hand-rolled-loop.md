# Predecessor: the hand-rolled tool loop

**This is a historical record, not part of the shipped application.** The code
below is the version that came *before* the LangGraph agent in
`src/sql_agent/agent.py`. It is reproduced here because the comparison explains
why the current design looks the way it does. It is deliberately kept as a
document rather than a `.py` file so it cannot be mistaken for live code — it
would not run against this repository.

## What it was

A single `while` loop that called the Anthropic Messages API, checked
`stop_reason`, executed any requested tools, appended the results, and called
again.

```python
response = client.messages.create(
    model="claude-sonnet-4-6",
    system=system_prompt,
    max_tokens=4500,
    tools=tools,
    messages=messages,
)

while response.stop_reason == "tool_use":
    tool_results = []
    for block in response.content:
        if block.type == "tool_use":
            try:
                res = await mcp_client.call_tool(block.name, block.input)
                result = res.content[0].text if res.content else ""
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": result}
                )
            except Exception as e:
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": block.id,
                     "content": str(e), "is_error": True}
                )

    messages.append({"role": "assistant", "content": response.content})
    messages.append({"role": "user", "content": tool_results})

    response = client.messages.create(
        model="claude-sonnet-4-6",
        system=system_prompt,
        max_tokens=4500,
        tools=tools,
        messages=messages,
    )

print(response.content)
```

It worked. For a single question with two tools, it is arguably the clearest
thing you can write, and it is worth being honest that adding a graph framework
to *this much* logic is not obviously a win.

## Why it was replaced

Four concrete problems, each of which the LangGraph version addresses:

1. **No state beyond `messages`.** Tracking a retry budget, a cached schema and
   a turn count meant either more loop-local variables or a growing tuple passed
   around by hand. In the graph version these are typed fields on `AgentState`,
   and each node returns only the fields it changed.

2. **Unbounded.** `while response.stop_reason == "tool_use"` has no exit if the
   model never stops asking for tools. The graph makes termination an explicit,
   testable routing decision (`should_continue`) rather than an implicit
   property of a loop condition.

3. **Untestable.** The client and the MCP connection were module-level globals
   created at import, and `asyncio.run(main())` ran at import time as well
   (`app.py:107`), so merely importing the module made a billable API call.
   Nothing could be exercised without a key and a network. The graph version
   injects both the LLM client and the tool runner into `build_graph(...)`, which
   is why `tests/test_agent_graph.py` can run the whole agent offline with no
   key and no skips.

4. **No shape to extend into.** Adding a validation step, a human approval gate
   or a result-caching node means editing the middle of a loop. In a graph they
   are new nodes and new edges, and the control flow stays readable.

## What was kept

The message-handling logic is essentially unchanged — the Anthropic-native
message format, the `tool_result` block construction, the `is_error` flag, and
the "append assistant turn, then append tool results as a user turn" pattern all
carried over directly into `execute_tools`. The rewrite changed the *control
flow and the seams*, not the protocol handling.

## What was dropped

This version also carried a `search_docs` tool backed by a RAG pipeline over a
cricket rulebook — an unrelated project that had been vendored into the same
folder. It is not part of this repository; that work now lives on its own. See
[prompt-iteration.md](prompt-iteration.md#v2--the-two-domain-experiment-and-why-it-was-removed).
