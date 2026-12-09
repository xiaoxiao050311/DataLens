# Prompt Iteration

> **Historical engineering record:** This describes an earlier iteration, not a fresh audit of V1.9. File references and prompt excerpts may be outdated. See [current documentation](README.md) for the release baseline.


How the system prompt got from a first draft to the version in
`src/sql_agent/agent.py`, and why each change was made. The prompt is the part
of an LLM system that is easiest to change and hardest to change *well*, so the
reasoning is recorded rather than just the result.

---

## v1 — the first draft

```
I want you to act as the best SQL writing expert in this conversation who is expert at handling complex SQL Queries.
Here is the whole workflow I need you to follow:
1. Always call the get_schema tool when the user asks for any data and refer to the column names only in the schema that you get from the get_schema tool. Make sure your query column names match with the one in the schema from get_schema tool
2. Once you have got the schema, write efficient sql queries
3. If there is a error, write the query once more based on the error message, if it is showing error the second time, send the error message to the user.
4. Write only Select commands, any other commands like delete, alter, create and any other command which can change the structure of the db give back a error message.
5. Once you get the result, explain it in plain english to the user
```

The bones were right: schema first, then query, then retry once, then explain.
Three problems showed up in testing.

### Problem 1 — the model asked clarifying questions instead of answering

Real questions are ambiguous. "How did we do last quarter?" made the model stop
and ask which quarter. For an analyst assistant that is the wrong default: a
stated assumption is more useful than a question, because the user can correct
an assumption in one line.

**Change:** added an explicit instruction to state the interpretation used
rather than asking back, with a worked example.

> If a question is ambiguous, state the interpretation you used in your answer
> (e.g. "Interpreting 'last quarter' as Jul-Sep 2025...") rather than asking.

### Problem 2 — the model estimated when the data could not answer

Asked for something the schema does not contain (profit margin, for instance,
which needs a cost column the dataset lacks), the model produced a plausible
number by treating tax as cost. A confidently wrong number is worse than no
number.

**Change:** added a hard instruction to name the gap instead.

> If the schema lacks the columns needed to answer, say so directly - name what
> is missing and what is available, and do not estimate.

### Problem 3 — inconsistent number formatting

The same figure came back as `1234.5678`, `$1,234.57` and `1234.57` across runs,
which makes answers hard to scan and impossible to paste into a report.

**Change:** added a formatting block.

```
Formatting:
- Currency   : $123.56
- Dates      : YYYY-MM-DD
- Percentages: one decimal (12.3%)
- Round computed numbers to two decimals unless the user asks for more
```

*(An earlier revision of this block shipped with the typo `- Current : $123.56`.
It is fixed in the current prompt — a small thing, but the model reads the label
and the label was not a word.)*

---

## v2 — the two-domain experiment, and why it was removed

An intermediate version of this project bolted a second, unrelated tool onto the
same agent: `search_docs`, a RAG retriever over a cricket rulebook. The prompt
had to police the boundary:

```
You can answer two unrelated kinds of questions:
- Sales / transaction data  -> use get_schema then run_sql
- Cricket rules             -> use search_docs
If a question is about neither, say you can only help with those two topics.
Never mix tools across domains.
```

It worked, but it was the wrong design. Two unrelated capabilities in one agent
meant every prompt change had to be regression-tested against both domains, the
tool descriptions had to carry disambiguation text ("Unrelated to the sales
data"), and the dependency footprint doubled — Chroma, Ollama embeddings and
Docling were pulled in for a feature most users of a SQL agent never touch.

**Change:** the RAG work is now its own repository. This prompt is single-domain
again, which made the last two lines much simpler:

> You answer questions about the sales database only. If a question is about
> anything else, say that you can only help with the sales data.

---

## v3 — the current prompt

The full text lives at `src/sql_agent/agent.py` (`SYSTEM_PROMPT`). The
substantive differences from v1:

| Change | Reason |
| --- | --- |
| "expert Senior Data Analyst" instead of "best SQL writing expert" | The job is answering business questions, not writing SQL. SQL is the means. |
| Explicit "never use external data or an assumed schema" | The model would occasionally answer from general knowledge about retail rather than from the table. |
| Retry budget stated in the prompt *and* enforced in code | The prompt sets the intent; `MAX_SQL_RETRIES` in `agent.py` makes it true even when the model ignores the prompt. |
| Ambiguity → state the interpretation | Answers stay useful; the user corrects one assumption instead of playing twenty questions. |
| Missing columns → name the gap, never estimate | Prevents confident fabrication. |
| Formatting block | Consistent, paste-ready output. |
| Read-only rule kept, but no longer relied upon | See below. |

---

## The most important lesson: the prompt is not a security control

v1's rule 4 said "Write only Select commands". It was the *only* thing stopping
a destructive query, and it did not stop anything — a prompt is a request, not a
constraint. An audit of the original code confirmed the server would happily run
`DELETE FROM sales` and `DROP TABLE sales`.

The read-only rule is still in the prompt, because it makes the model explain
the refusal politely rather than emit a query that gets rejected. But
enforcement moved into the server, where it is code: a SELECT allowlist, a
SQLite authorizer, and a read-only file handle. See
[failure-modes.md](failure-modes.md#6-run_sql-allows-write-operations--fixed-this-was-the-serious-one)
and the Safety Model section of the README.

The rule of thumb this project produced: **the prompt shapes behaviour, code
constrains it.** Anything you would be unhappy to see happen once must be
enforced outside the model.
