import pytest

from sql_agent.history import HistoryStore, SessionChanged
from sql_agent.work_context import select_working

SQL = "SELECT 1 AS total"
RESULT = {"status": "success", "sql": SQL, "columns": ["total"], "rows": [[1]]}
SOURCE = "fixture-source"


@pytest.fixture
def history(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    store.initialize()
    return store


def append(store, question, session=None, *, stats=None, candidate=None):
    revision = store.context(session)[0] if session else None
    options = {"resume_working": candidate} if candidate is not None else {}
    return store.append(session, revision, question, "fixture", [SQL] if stats else [],
                        [RESULT] if stats else [], source_id=SOURCE, source_name="fixture",
                        run_stats=stats, **options)


def partial(store, question, session=None, *, candidate=None):
    state = candidate if candidate is not None else select_working(question, [], None)["next"]
    turn = append(store, question, session, candidate=state, stats={
        "working_uncommitted": True, "partial_analysis": {"status": "incomplete", "run_id": "run"},
    })
    return turn, state


def finish(store, turn, revision=None):
    entry, current, _ = store.recovery_entry(turn["id"])
    if revision is None:
        revision = current
    run_stats = {k: v for k, v in entry["run_stats"].items() if k != "partial_analysis"}
    run_stats["summary_recovered"] = True
    return store.update_partial(turn["id"], turn["session_id"], revision, SOURCE, "run",
                                answer="completed", run_stats=run_stats, promote_working=True)


def test_partial_state_is_private_then_promoted_after_summary_even_with_idle_chat(history):
    turn, candidate = partial(history, "今后金额按实收统计")
    assert "working_candidate" not in turn["run_stats"]["partial_analysis"]
    assert history.recovery_entry(turn["id"])[0]["run_stats"]["partial_analysis"]["working_candidate"]
    assert history.chat_request_context(turn["session_id"], "按月呢？")[3]["send"] is None

    # More than one successful query can update the original checkpoint.
    _, revision, _ = history.recovery_entry(turn["id"])
    interim = history.update_partial(turn["id"], turn["session_id"], revision, SOURCE, "run",
                                     answer="still incomplete", run_stats=turn["run_stats"],
                                     results=[RESULT, {**RESULT, "rows": [[2]]}])
    assert not interim["run_stats"].get("working_context")
    append(history, "你好", turn["session_id"])
    committed = finish(history, turn)
    stats = committed["run_stats"]
    assert stats["working_context"]["id"] == candidate["id"]
    assert stats["working_context"]["goal"]["turn_id"] == turn["id"]
    assert "working_uncommitted" not in stats
    assert "partial_analysis" not in stats
    assert len(committed["query_results"]) == 2
    followup = history.chat_request_context(turn["session_id"], "按月呢？")[3]
    assert followup["continued"]
    assert "实收" in followup["send"]["directives"][0]["text"]


@pytest.mark.parametrize("change", ["new_task", "edited_scope", "deleted_reference"])
def test_summary_is_saved_without_publishing_stale_working_state(history, change):
    base_question = "今后销售额按实收统计"
    base = append(history, base_question, stats={"working_context": select_working(base_question, [], None)["next"]})
    session = base["session_id"]
    revision, _, _, plan = history.chat_request_context(session, "销售额按年呢？")
    turn, _ = partial(history, "销售额按年呢？", session, candidate=plan["next"])
    if change == "new_task":
        original = "另一个问题：哪个仓库发货最快？"
        newest = append(history, original, session,
                        stats={"working_context": select_working(original, [], None)["next"]})
    elif change == "edited_scope":
        record = history.set_analysis_scope(session, expected_id=None, topic="销售额", rules=["含退款"])
        history.set_analysis_scope(session, expected_id=record["id"])
    else:
        assert history.delete(base["id"])
        assert "working_candidate" not in history.recovery_entry(turn["id"])[0]["run_stats"]["partial_analysis"]
    saved = finish(history, turn)
    assert saved["answer"] == "completed" and saved["query_results"] == [RESULT]
    assert saved["run_stats"]["working_uncommitted"] is True
    assert "working_context" not in saved["run_stats"]
    if change == "new_task":
        active = history.chat_request_context(session, "按月呢？")[3]["send"]
        assert active["id"] == newest["run_stats"]["working_context"]["id"]


def test_inflight_revision_change_keeps_the_original_partial_untouched(history):
    turn, _ = partial(history, "统计商品销售额")
    _, revision, _ = history.recovery_entry(turn["id"])
    append(history, "你好", turn["session_id"])
    with pytest.raises(SessionChanged):
        finish(history, turn, revision=revision)
    assert history.recovery_entry(turn["id"])[0]["run_stats"]["partial_analysis"]["status"] == "incomplete"
