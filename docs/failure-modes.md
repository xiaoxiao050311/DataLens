# Failure Modes

> **Historical engineering record:** This describes an earlier iteration, not a fresh audit of V1.9. File references and prompt excerpts may be outdated. See [current documentation](README.md) for the release baseline.


This document started life as a hand-written audit of the first version of this
agent. It is kept because the analysis is the interesting part: each entry names
a way the system could break, what the user would actually see, and what was
done about it.

Every entry has been re-checked against the **current** code and its line
references corrected. Entries are marked **Fixed** (with the file and line that
fixes it) or **Open** (with the reason it is still open).

---

## 1. Missing or invalid API key — **Fixed**

**Was:** `os.environ["ANTHROPIC_API_KEY"] = os.getenv("ANTHROPIC_API_KEY")`
(`app.py:9`, `langraph.py:37`). With the variable unset, `os.getenv` returns
`None` and assigning `None` into `os.environ` raises
`TypeError: str expected, not NoneType` — an error that tells the user nothing
about the real problem. With a *wrong* key, the failure was deferred to the
first API call as an `AuthenticationError`.

**Now:** `src/sql_agent/agent.py:106` — `create_llm_client()` reads the key,
and raises `RuntimeError("ANTHROPIC_API_KEY is not set. Copy .env.example to
.env ...")` if it is empty. `src/sql_agent/cli.py` catches that and exits `1`
with the message on stderr. An invalid key still fails on first call, which is
unavoidable — only Anthropic can tell us a key is bad.

**Covered by:** `tests/test_agent_graph.py::test_missing_api_key_raises_a_readable_error`

---

## 2. Missing `sales.csv` / wrong working directory — **Fixed**

**Was:** `pd.read_csv("sales.csv")` at `server.py:7` and `Client("server.py")`
at `app.py:53` and `langraph.py:163,321`. All were relative to the *current
working directory*, so the project only worked when launched from its own root.

**Now:** every path is resolved from `__file__`. `src/sql_agent/server.py:40-44`
derives `PROJECT_ROOT` and `DB_PATH`; `src/sql_agent/agent.py:127` launches the
server as a module with an explicit `cwd` and `PYTHONPATH`. Missing files
produce a directed message: `"Database not found at ... Run: python
scripts/build_db.py"` (`src/sql_agent/server.py:49`).

---

## 3. CSV schema mismatch — **Open (mitigated)**

**Where:** `scripts/build_db.py:44` — `df.columns.str.strip().str.replace(" ", "_")`.

If `sales.csv` gains, loses or renames a column, the database is rebuilt with
the new shape. The agent does not hard-code column names — it calls `get_schema`
first — so it adapts automatically. What it cannot do is know that a column
*meaning* changed. `build_db.py` prints the resulting column list on every build
so a mismatch is visible, but there is no schema contract or validation step.

---

## 4. `df.to_sql` silently drops existing data — **Fixed**

**Was:** `server.py:11` ran `df.to_sql("sales", conn, if_exists="replace")` at
**module import time**. Every single server start dropped and recreated the
table.

**Now:** the server never writes. Database construction moved to
`scripts/build_db.py`, which is run deliberately, once, and **refuses to
overwrite an existing database** unless given `--force`
(`scripts/build_db.py:37`). The server opens the file read-only, so it could not
rebuild the table even if it tried.

---

## 5. Infinite tool-use loop — **Fixed**

**Was:** `app.py:70` — `while response.stop_reason == "tool_use"` with no bound.
A model that kept requesting tools would loop forever, burning tokens.

**Now:** `src/sql_agent/agent.py:43` sets `MAX_MODEL_TURNS = 8`, checked first in
`should_continue` (`src/sql_agent/agent.py:281`). The graph routes to `END` when
the cap is hit regardless of what the model asked for. Separately,
`MAX_SQL_RETRIES = 1` (`agent.py:42`) stops the model retrying a broken query
more than once.

**Covered by:** `tests/test_agent_graph.py::test_loop_terminates_when_the_model_never_stops_asking_for_tools`
and `::test_should_continue_stops_at_the_turn_cap`.

---

## 6. `run_sql` allows write operations — **Fixed (this was the serious one)**

**Was:** the shipped `server.py` executed whatever string it was handed
(`server.py:35`). A second, duplicated copy of the module lower in the same file
*did* contain a `startswith("SELECT")` check — but it never ran, because
`mcp.run()` at `server.py:49` blocks and the interpreter never reaches line 53.
The read-only guard was dead code. The agent-side check
(`langraph.py:190-194`) was a `startswith` denylist and was bypassable by a
leading comment, a CTE, a parenthesis, or an unlisted verb.

Confirmed empirically against the original code: `DELETE FROM sales` removed all
1,000 rows, `DROP TABLE sales` removed the table, `CREATE TABLE pwned` created
one, and `ATTACH DATABASE '/tmp/e.db'` created a file outside the project.

**Now:** three independent layers, all in the server, described in the README.
Layer 1 is a SELECT **allowlist** (`src/sql_agent/guardrails.py:45`), layer 2 a
SQLite authorizer (`guardrails.py:113`), layer 3 a `mode=ro` connection
(`src/sql_agent/server.py:53`). With layer 1 deliberately disabled, layers 2 and
3 still refuse every write.

**Covered by:** the whole of `tests/test_guardrails.py`, including
`::test_live_mcp_server_refuses_every_bypass`, which spawns the real server
subprocess and attacks it through the real `run_sql` tool.

---

## 7. `get_schema` silently returns an empty string — **Fixed**

**Was:** `server.py:25` returned `"\n\n".join(...)`, which is `""` when the
database has no tables. The model then had no schema and would invent column
names.

**Now:** `src/sql_agent/server.py:72` returns
`"No tables found in database. The database may not have been built yet."`
Schema errors are returned as `"Schema Error: ..."` rather than raised, so the
model can read and report them.

---

## 8. `max_tokens` truncation — **Open (mitigated)**

**Where:** `src/sql_agent/agent.py:41` — `MAX_TOKENS = 4500`.

Tool results accumulate in the message history. `run_sql` caps results at 100
rows (`src/sql_agent/server.py:42`) and appends `[Result truncated to 100 rows]`
so the model knows it is seeing a subset, and `MAX_MODEL_TURNS` bounds how many
rounds can accumulate. But there is no token accounting: a question producing
several large 100-row results across several turns could still approach the
limit and get a truncated final answer. Proper fixes would be history
summarisation or a token budget check before each call. Neither is implemented.

---

## 9. Unused imports — **Fixed**

**Was:** `from anthropic import beta_tool` in an early draft (would raise
`ImportError` on package versions without it), plus `import tabulate` and
`import sqlparse` in `app.py:6-7`, neither of which was used — `sqlparse` in
particular created the false impression that queries were being parsed and
validated when they were not.

**Now:** no unused imports. `sqlparse` is a real dependency again and is
genuinely used, by `src/sql_agent/guardrails.py`.

---

## 10. LangGraph reducer rejects Anthropic content blocks — **Fixed** (found during this cleanup)

**Was:** `langraph.py:52` declared `messages: Annotated[list, add_messages]`.
`add_messages` coerces entries into LangChain `BaseMessage` objects, whose
`content` field accepts only strings or dicts. This agent speaks the raw
Anthropic Messages API, where content blocks are pydantic models (`ToolUseBlock`,
`TextBlock`). On current `langchain-core`, the very first assistant turn raises
`pydantic_core.ValidationError: 3 validation errors for AIMessage`. The agent
could not complete a single run.

**Now:** `src/sql_agent/agent.py:49` uses a plain `append_messages` reducer,
keeping the history in the one format the module already uses end to end.

**Covered by:** every end-to-end test in `tests/test_agent_graph.py` — they
execute the compiled graph, so this would fail loudly if reintroduced.

---

## 11. Prompt injection through the data itself — **Open**

Not in the original audit, and worth stating plainly. Row values are returned to
the model as text. If a row contained something shaped like an instruction, the
model might act on it. The blast radius is small — the only tools available are
`get_schema` and a read-only `run_sql`, so the worst case is a misleading answer
rather than data loss — but the risk is real and unmitigated. The dataset here
is synthetic and inspected; a production deployment against user-supplied data
would need output filtering and a human approval step.
