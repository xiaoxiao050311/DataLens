# Phase 5 P2 Reliability Hardening — Implementation Plan

> Implementation is confined to `feature/datalens-spa-navigation`. The work is test-first; no PR or merge is included.

**Goal:** Resolve the five P2 reliability findings from the independent review without adding user-facing features or changing the DataLens UI.

**Architecture:** Preserve the current native SPA and FastAPI/SQLite architecture. Add narrowly scoped guards around existing state transitions, a short-lived stream completion receipt keyed by the existing `run_id`, and a graceful evaluation-worker join.

**Tech Stack:** Python 3.10+, FastAPI, SQLite, native ES modules, Node `node:test`, Playwright.

**Spec:** `AGENTS.md` sections 8–9; `docs/redesign/SPA_NAVIGATION_PLAN.md`; the five P2 findings recorded in the Phase 5 review.

## Global Constraints

- Do not add product features, redesign pages, or change the existing API contracts except for the internal stream-result receipt used to recover an interrupted response.
- Keep the four SPA entry routes and shared document/sidebar behavior unchanged.
- Preserve SQLite history, source-lease, and evaluation-report semantics.
- Add a regression test before each production fix and observe the expected failure in CI.
- Do not push to `main`, create a PR, or merge.

## Review Focus

- Reloading at a nonzero SPA history index, then rejecting browser back.
- A dataset write completing after a dialog-close or dataset/source-switch attempt.
- A stream disconnect before, during, and after the history-save boundary, including new sessions and unknown receipts.
- Session/history deletion racing with stream registration or an active stream.
- Service shutdown while an evaluation worker is inside a model call and owns a source lease.

---

### Task 1: Evaluation dataset mutation serialization

**Files:** `src/sql_agent/static/js/core/evaluation-controller.js`; `tests/test_evaluation_delete_guards.cjs`.

- [x] Add one dataset mutation token covering dataset save, reference confirmation, exploration-case save, and duplicate.
- [x] Disable conflicting controls and reject dialog cancel/backdrop close while the corresponding write is pending.
- [x] Capture dataset/source identity before awaiting; apply the response only to that identity.
- [x] Verify duplicate clicks issue one POST and the original dataset remains selected during an in-flight write.

### Task 2: SPA history-index restoration

**Files:** `src/sql_agent/static/js/core/spa-router.js`; `tests/test_spa_router.cjs`.

- [x] Restore a valid `datalensSpaIndex` from the current `history.state` before replacing the current entry.
- [x] Verify a re-created router returns to the same entry when a leave guard rejects browser back.

### Task 3: Interrupted SSE result reconciliation

**Files:** `src/sql_agent/web.py`; `src/sql_agent/static/js/pages/workspace.js`; `src/sql_agent/static/js/core/sse.js`; `tests/test_streaming.py`; `tests/browser_smoke.py`.

- [x] Retain a bounded, short-lived completion receipt keyed by `run_id` for completed/failed/cancelled streams.
- [x] Expose a local-only result-status endpoint that reports running or the terminal receipt.
- [x] On premature EOF, poll the receipt and reload the saved conversation; do not restore the draft for an outcome that cannot be verified.
- [x] Verify backend disconnect-during-save behavior, browser recovery after early EOF, and unknown-receipt protection.

### Task 4: Protect active conversation history

**Files:** `src/sql_agent/web.py`; `src/sql_agent/history.py`; `tests/test_streaming.py`.

- [x] Serialize stream registration and conversation/history deletion with one async registry lock.
- [x] Return HTTP 409 when deleting a session or turn belonging to an active stream.
- [x] Verify deletion succeeds again after the stream finishes.

### Task 5: Graceful evaluation worker shutdown

**Files:** `src/sql_agent/evaluation/jobs.py`; `src/sql_agent/web.py`; `tests/test_evaluation_jobs.py`.

- [x] Make evaluation workers non-daemon and have `shutdown()` signal cancellation then join outside the job lock.
- [x] Await shutdown through the thread pool from FastAPI lifespan so the event loop remains available.
- [x] Verify shutdown waits for an in-flight case and the source-release callback runs before shutdown returns.

## Implementation Commits

- `8ec9d5f` — add the five P2 regression-test groups (the initial CI run reproduced the expected failures).
- `a610cf7` — protect active stream/history lifecycle and gracefully stop evaluation workers.
- `a483feb` — serialize evaluation dataset mutations and restore SPA history index.
- `f1891d9` — reconcile interrupted SSE responses using the run receipt.
- `b1c9fd8` — prevent duplicate submission when the stream outcome cannot be verified.

## Execution Ledger

- [x] Regression tests committed first; initial CI runs reproduced the missing SPA index and evaluation mutation guards.
- [x] Production fixes committed and verified in GitHub Actions run [#48725893068](https://github.com/xiaoxiao050311/SQL-Analyst-Agent/actions/runs/48725893068).
- [x] Self-review of the four implementation commits and final diff completed; no unresolved implementation defect identified.
- [ ] Independent Codex Phase 5 review remains an external review gate before any PR or merge.

**Verified CI:** 288 Python tests passed; 78 Node tests passed; browser smoke tests passed for SPA navigation, DataLens workspace, evaluation, and data sources; wheel packaging passed; Windows Python 3.13 cold start and Windows CLI safety regression passed.
