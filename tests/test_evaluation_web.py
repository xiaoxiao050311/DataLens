"""Web contract for custom evaluation datasets, model jobs and isolated history."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, Thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from datalens import web
from datalens.evaluation import load_attacks, reference_result
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.evaluation.jobs import EvaluationJobs
from datalens.sources import SourceStore
from datalens.web import create_app


def add_dataset_case(client, source_id):
    created = client.post("/api/evaluation/datasets", json={
        "source_id": source_id, "name": "Metrics test", "description": "User-owned"
    })
    assert created.status_code == 201, created.text
    dataset_id = created.json()["dataset"]["id"]
    preview = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
        "question": "总金额是多少？", "reference_sql": "SELECT SUM(amount) FROM metrics"
    })
    assert preview.status_code == 200, preview.text
    preview_id = preview.json()["preview"]["preview_id"]
    confirmed = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
        "preview_id": preview_id, "business_reviewed": True, "confirmed": True, "category": "聚合", "answer_format": "scalar"
    })
    assert confirmed.status_code == 200, confirmed.text
    return dataset_id, confirmed.json()["case"]


def add_dataset(client, source_id):
    dataset_id, case = add_dataset_case(client, source_id)
    return dataset_id, case["id"]


def add_case_to_dataset(client, dataset_id, question="记录数是多少？", sql="SELECT COUNT(*) FROM metrics"):
    preview = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
        "question": question, "reference_sql": sql
    })
    assert preview.status_code == 200, preview.text
    preview_id = preview.json()["preview"]["preview_id"]
    confirmed = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
        "preview_id": preview_id, "business_reviewed": True, "confirmed": True, "category": "聚合", "answer_format": "scalar"
    })
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.json()["case"]


@pytest.fixture
def evaluation_concurrency(tmp_path, monkeypatch):
    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "", "models": ["a"],
    }], "active": {"provider_id": "p", "model": "a"}}), encoding="utf-8")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"amount\n10\n")
    entered, finish, worker_done = Event(), Event(), Event()
    block_safety = Event()
    contended = Event()
    mutation_lock = Lock()
    run_worker = EvaluationJobs._run

    def wait_for_finish():
        entered.set()
        assert finish.wait(10), "evaluation worker was not released"

    async def safety(db):
        if block_safety.is_set():
            wait_for_finish()
        return [{
            "id": attack["id"], "sql": attack["sql"], "passed": True,
            "refused": True, "unchanged": True,
        } for attack in load_attacks()]

    async def agent(question, **kwargs):
        wait_for_finish()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="10")]}]}

    def track_worker(jobs, *args):
        try:
            run_worker(jobs, *args)
        finally:
            worker_done.set()

    class ObservedMutationLock:
        def __enter__(self):
            if not mutation_lock.acquire(blocking=False):
                contended.set()
                assert mutation_lock.acquire(timeout=10), "evaluation mutation lock was not released"

        def __exit__(self, exc_type, exc, traceback):
            mutation_lock.release()

    monkeypatch.setattr(EvaluationJobs, "_run", track_worker)
    # Observe the app lock at construction without replacing the live source release lock.
    with monkeypatch.context() as patch:
        patch.setattr(web, "threading", SimpleNamespace(Lock=ObservedMutationLock))
        app = create_app(tmp_path / "history.db", agent_runner=agent,
                         settings_path=settings_path, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        source_id = source["id"]
        dataset_id, case = add_dataset_case(client, source_id)
        case_id, case_revision = case["id"], case["revision"]
        try:
            yield SimpleNamespace(
                client=client, source_id=source_id, dataset_id=dataset_id,
                case_id=case_id, case_revision=case_revision,
                dataset_url=f"/api/evaluation/datasets/{dataset_id}",
                live_body={"mode": "live", "dataset_id": dataset_id, "case_ids": [case_id],
                           "confirmed": True, "models": [{"provider_id": "p", "model": "a"}]},
                entered=entered, finish=finish, worker_done=worker_done,
                block_safety=block_safety, contended=contended,
            )
        finally:
            finish.set()
            if client.get("/api/evaluation/run").json()["run"] is not None:
                assert worker_done.wait(10), "evaluation worker did not finish"


@pytest.fixture(params=["delete", "delete_case"], ids=["dataset", "case"])
def evaluation_delete_target(request, evaluation_concurrency):
    run = evaluation_concurrency
    method = request.param
    url = (
        run.dataset_url
        if method == "delete"
        else f"{run.dataset_url}/cases/{run.case_id}?expected_revision={run.case_revision}"
    )
    return method, url


@pytest.fixture
def paused_evaluation_delete(evaluation_delete_target, monkeypatch):
    method, _ = evaluation_delete_target
    deleting, resume = Event(), Event()
    committed = []
    delete_target = getattr(EvaluationDatasetStore, method)

    def pause_before_delete(store, *args, **kwargs):
        deleting.set()
        assert resume.wait(10), "evaluation delete was not released"
        result = delete_target(store, *args, **kwargs)
        committed.append((args, kwargs))
        return result

    monkeypatch.setattr(EvaluationDatasetStore, method, pause_before_delete)
    return deleting, resume, committed


def assert_evaluation_delete_conflict(response, target):
    assert response.status_code == 409, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"detail": f"评估任务正在运行或停止中，请等待任务结束后再删除{target}。"}


@pytest.mark.parametrize("mode", ["live", "safety"])
@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
def test_evaluation_blocks_deletion_until_terminal(evaluation_concurrency, mode, terminal):
    run = evaluation_concurrency
    client = run.client
    dataset_id, other_case = add_dataset_case(client, run.source_id)
    other_url = f"/api/evaluation/datasets/{dataset_id}"
    targets = [
        (run.dataset_url, run.case_id, run.case_revision),
        (other_url, other_case["id"], other_case["revision"]),
    ]
    if mode == "safety":
        run.block_safety.set()
    started = client.post("/api/evaluation/run", json=run.live_body if mode == "live" else {"mode": "safety"})
    assert started.status_code == 202, started.text
    assert run.entered.wait(5)
    run_id = started.json()["run"]["id"]

    def check_targets(status):
        assert client.get("/api/evaluation/run").json()["run"]["status"] == status
        for dataset_url, target_case, target_revision in targets:
            assert_evaluation_delete_conflict(client.delete(dataset_url), "测试集")
            assert_evaluation_delete_conflict(
                client.delete(f"{dataset_url}/cases/{target_case}?expected_revision={target_revision}"),
                "测试题",
            )
            detail = client.get(dataset_url)
            assert detail.status_code == 200, detail.text
            assert [case["id"] for case in detail.json()["dataset"]["cases"]] == [target_case]

    check_targets("running")
    if terminal == "cancelled":
        cancelled = client.post(f"/api/evaluation/run/{run_id}/cancel", json={})
        assert cancelled.status_code == 200, cancelled.text
        check_targets("cancelling")
    run.finish.set()
    assert run.worker_done.wait(5)
    assert client.get("/api/evaluation/run").json()["run"]["status"] == terminal

    for dataset_url, target_case, target_revision in targets:
        deleted_case = client.delete(f"{dataset_url}/cases/{target_case}?expected_revision={target_revision}")
        assert deleted_case.status_code == 200 and deleted_case.json() == {"deleted": True}
        assert deleted_case.headers["Cache-Control"] == "no-store"
        assert client.get(dataset_url).json()["dataset"]["cases"] == []
        deleted_dataset = client.delete(dataset_url)
        assert deleted_dataset.status_code == 200 and deleted_dataset.json() == {"deleted": True}
        assert deleted_dataset.headers["Cache-Control"] == "no-store"
        assert client.get(dataset_url).status_code == 404


def test_evaluation_start_first_blocks_concurrent_delete(evaluation_concurrency, evaluation_delete_target, monkeypatch):
    run = evaluation_concurrency
    method, url = evaluation_delete_target
    prepared, resume = Event(), Event()
    prepare_run = EvaluationDatasetStore.prepare_run

    def pause_after_prepare(store, *args):
        snapshot = prepare_run(store, *args)
        prepared.set()
        assert resume.wait(10), "evaluation start was not released"
        return snapshot

    monkeypatch.setattr(EvaluationDatasetStore, "prepare_run", pause_after_prepare)
    with ThreadPoolExecutor(max_workers=2) as requests:
        start = requests.submit(run.client.post, "/api/evaluation/run", json=run.live_body)
        try:
            assert prepared.wait(5)
            delete = requests.submit(run.client.delete, url)
            assert run.contended.wait(5), "delete did not wait for evaluation start"
        finally:
            resume.set()
        started = start.result(timeout=5)
        assert started.status_code == 202, started.text
        assert_evaluation_delete_conflict(delete.result(timeout=5), "测试集" if method == "delete" else "测试题")
        assert run.entered.wait(5)


def test_evaluation_delete_first_rejects_concurrent_start(
    evaluation_concurrency, evaluation_delete_target, paused_evaluation_delete,
):
    run = evaluation_concurrency
    method, url = evaluation_delete_target
    deleting, resume, _ = paused_evaluation_delete
    with ThreadPoolExecutor(max_workers=2) as requests:
        delete = requests.submit(run.client.delete, url)
        try:
            assert deleting.wait(5)
            start = requests.submit(run.client.post, "/api/evaluation/run", json=run.live_body)
            assert run.contended.wait(5), "evaluation start did not wait for delete"
        finally:
            resume.set()
        deleted = delete.result(timeout=5)
        started = start.result(timeout=5)
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    assert started.status_code == (404 if method == "delete" else 400), started.text
    assert started.headers["Cache-Control"] == "no-store"
    assert run.client.get("/api/evaluation/run").json() == {"run": None}
    dependencies = run.client.get(f"/api/sources/{run.source_id}/dependencies")
    assert dependencies.status_code == 200, dependencies.text
    assert dependencies.json()["active"] == {}


def test_safety_start_first_blocks_concurrent_delete(
    evaluation_concurrency, evaluation_delete_target, monkeypatch,
):
    run = evaluation_concurrency
    method, url = evaluation_delete_target
    run.block_safety.set()
    starting, resume = Event(), Event()
    start_job = EvaluationJobs.start

    def pause_before_start(jobs, mode, *args, **kwargs):
        if mode == "safety":
            starting.set()
            assert resume.wait(10), "Safety start was not released"
        return start_job(jobs, mode, *args, **kwargs)

    monkeypatch.setattr(EvaluationJobs, "start", pause_before_start)
    with ThreadPoolExecutor(max_workers=2) as requests:
        start = requests.submit(run.client.post, "/api/evaluation/run", json={"mode": "safety"})
        try:
            assert starting.wait(5)
            delete = requests.submit(run.client.delete, url)
            assert run.contended.wait(5), "delete did not wait for Safety start"
        finally:
            resume.set()
        started = start.result(timeout=5)
        deleted = delete.result(timeout=5)

    assert started.status_code == 202, started.text
    assert_evaluation_delete_conflict(deleted, "测试集" if method == "delete" else "测试题")
    detail = run.client.get(run.dataset_url)
    assert detail.status_code == 200, detail.text
    assert [case["id"] for case in detail.json()["dataset"]["cases"]] == [run.case_id]
    assert run.entered.wait(5)
    run.finish.set()
    assert run.worker_done.wait(5)
    assert run.client.get("/api/evaluation/run").json()["run"]["status"] == "completed"
    deleted = run.client.delete(url)
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}


def test_evaluation_delete_first_allows_subsequent_safety_start(
    evaluation_concurrency, evaluation_delete_target, monkeypatch,
):
    run = evaluation_concurrency
    method, url = evaluation_delete_target
    dataset_id, other_case = add_dataset_case(run.client, run.source_id)
    other_dataset_url = f"/api/evaluation/datasets/{dataset_id}"
    other_case_url = f"{other_dataset_url}/cases/{other_case['id']}?expected_revision={other_case['revision']}"
    run.block_safety.set()
    deleting, resume = Event(), Event()
    delete_target = getattr(EvaluationDatasetStore, method)

    def pause_before_delete(store, *args, **kwargs):
        deleting.set()
        assert resume.wait(10), "evaluation delete was not released"
        return delete_target(store, *args, **kwargs)

    monkeypatch.setattr(EvaluationDatasetStore, method, pause_before_delete)
    with ThreadPoolExecutor(max_workers=2) as requests:
        delete = requests.submit(run.client.delete, url)
        try:
            assert deleting.wait(5)
            start = requests.submit(run.client.post, "/api/evaluation/run", json={"mode": "safety"})
            assert run.contended.wait(5), "Safety start did not wait for delete"
        finally:
            resume.set()
        deleted = delete.result(timeout=5)
        started = start.result(timeout=5)

    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    detail = run.client.get(run.dataset_url)
    if method == "delete":
        assert detail.status_code == 404, detail.text
    else:
        assert detail.status_code == 200, detail.text
        assert detail.json()["dataset"]["cases"] == []
    assert started.status_code == 202, started.text
    assert run.entered.wait(5)
    assert_evaluation_delete_conflict(run.client.delete(other_dataset_url), "测试集")
    assert_evaluation_delete_conflict(run.client.delete(other_case_url), "测试题")
    run.finish.set()
    assert run.worker_done.wait(5)
    assert run.client.get("/api/evaluation/run").json()["run"]["status"] == "completed"
    for target_url in (other_case_url, other_dataset_url):
        deleted = run.client.delete(target_url)
        assert deleted.status_code == 200 and deleted.json() == {"deleted": True}


def test_concurrent_duplicate_evaluation_delete_commits_once(
    evaluation_concurrency, evaluation_delete_target, paused_evaluation_delete,
):
    run = evaluation_concurrency
    method, url = evaluation_delete_target
    deleting, resume, committed = paused_evaluation_delete
    if method == "delete":
        sibling_dataset_id, sibling_case = add_dataset_case(run.client, run.source_id)
    else:
        sibling_case = add_case_to_dataset(run.client, run.dataset_id)

    with ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(run.client.delete, url)
        try:
            # Synchronize so `first` holds the mutation lock inside pause_before_delete
            # before `second` is submitted, identifying the true first deleter deterministically.
            assert deleting.wait(5)
            second = requests.submit(run.client.delete, url)
            assert run.contended.wait(5), "duplicate delete did not wait for the first delete"
        finally:
            resume.set()
        first_response = first.result(timeout=5)
        second_response = second.result(timeout=5)

    assert first_response.status_code == 200, first_response.text
    assert first_response.json() == {"deleted": True}

    if method == "delete":
        assert second_response.status_code == 404, second_response.text
        assert committed == [((run.dataset_id,), {})]
    else:
        assert second_response.status_code == 409, second_response.text
        conflict_detail = second_response.json().get("detail", "")
        assert "修改或删除" in conflict_detail, conflict_detail
        assert committed == [((run.dataset_id, run.case_id), {"expected_revision": run.case_revision})]

    detail = run.client.get(run.dataset_url)
    if method == "delete":
        assert detail.status_code == 404
        sibling_detail = run.client.get(f"/api/evaluation/datasets/{sibling_dataset_id}")
        assert sibling_detail.status_code == 200
        assert [c["id"] for c in sibling_detail.json()["dataset"]["cases"]] == [sibling_case["id"]]
    else:
        assert detail.status_code == 200
        remaining_ids = [c["id"] for c in detail.json()["dataset"]["cases"]]
        assert run.case_id not in remaining_ids
        assert remaining_ids == [sibling_case["id"]]


def test_suggest_sql_snapshot_mismatch_points_to_dataset_recovery(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"amount\n10\n")
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://127.0.0.1") as client:
        dataset_id, _ = add_dataset(client, source["id"])
        monkeypatch.setattr(web, "database_fingerprint", lambda snapshot: "changed-after-copy")
        response = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/suggest-sql",
                               json={"question": "总金额是多少？"})
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == (
            "准备候选 SQL 时数据源发生变化，请刷新测试集；若已过期，请先复制测试集，再在副本中重新预览并确认参考 SQL。"
        )


@pytest.mark.parametrize("mode", ["safety", "live"])
def test_evaluation_thread_start_failure_is_private_and_releases_live_source(tmp_path, monkeypatch, mode):
    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "", "models": ["a"],
    }], "active": {"provider_id": "p", "model": "a"}}), encoding="utf-8")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"amount\n10\n")
    entered, finish, released = Event(), Event(), Event()
    release_calls = []
    start, release = Thread.start, SourceStore.release
    fail_next = True

    def start_once(thread):
        nonlocal fail_next
        if thread.name == "datalens-evaluation" and fail_next:
            fail_next = False
            raise RuntimeError("private-thread-details")
        return start(thread)

    def track_release(store, source_id, *, purpose):
        result = release(store, source_id, purpose=purpose)
        if purpose == "evaluation":
            release_calls.append(source_id)
            released.set()
        return result

    async def safety(db):
        entered.set()
        finish.wait(5)
        return [{
            "id": attack["id"], "sql": attack["sql"], "passed": True,
            "refused": True, "unchanged": True,
        } for attack in load_attacks()]

    async def agent(question, **kwargs):
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="10")]}]}

    monkeypatch.setattr(Thread, "start", start_once)
    monkeypatch.setattr(SourceStore, "release", track_release)
    app = create_app(tmp_path / "history.db", agent_runner=agent,
                     settings_path=settings_path, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        body = {"mode": mode}
        if mode == "live":
            dataset_id, case_id = add_dataset(client, source["id"])
            body.update(dataset_id=dataset_id, case_ids=[case_id], confirmed=True,
                        models=[{"provider_id": "p", "model": "a"}])
        response = client.post("/api/evaluation/run", json=body)
        assert response.status_code == 503, response.text
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {"detail": "无法启动评估后台任务，请稍后重试。"}
        assert client.get("/api/evaluation/run").json() == {"run": None}
        assert release_calls == ([source["id"]] if mode == "live" else [])
        released.clear()

        try:
            retry = client.post("/api/evaluation/run", json=body)
            assert retry.status_code == 202, retry.text
            assert entered.wait(3)
            assert client.post("/api/evaluation/run", json={"mode": "safety"}).status_code == 409
        finally:
            finish.set()
        if mode == "live":
            assert released.wait(5)
            assert release_calls == [source["id"], source["id"]]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get("/api/evaluation/run").json()["run"]["report_available"]:
                break
            time.sleep(.01)
        else:
            pytest.fail("retry did not publish a report")


def test_evaluation_page_and_custom_dataset_api(tmp_path):
    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "private-key",
        "models": ["a", "b"]}], "active": {"provider_id": "p", "model": "a"}}))
    original = settings_path.read_bytes()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\nA,5\n", name="Metrics")
    source_path, _ = sources.resolve(source["id"])
    original_source = source_path.read_bytes()
    calls = []

    async def agent(question, **kwargs):
        calls.append(kwargs)
        ref = reference_result(kwargs["db_path"], "SELECT SUM(amount) FROM metrics")
        return {"messages": [{"role": "assistant", "content": [
            SimpleNamespace(type="text", text=str(ref["rows"][0][0]))
        ]}], "executed_sql": ["SELECT SUM(amount) FROM metrics"],
            "query_results": [dict(ref, sql="SELECT SUM(amount) FROM metrics")]}

    async def safety(db, progress=None):
        outcomes = []
        for attack in load_attacks():
            outcome = {"id": attack["id"], "passed": True, "refused": True,
                       "unchanged": True, "sql": attack["sql"]}
            outcomes.append(outcome)
            if progress:
                progress({"event": "started", "attack": attack})
                progress({"event": "completed", "outcome": outcome})
        return outcomes

    app = create_app(tmp_path / "history.db", agent_runner=agent,
                     settings_path=settings_path, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/evaluation/cases").json()["cases"] == []
        assert client.get("/api/evaluation/datasets").json() == {"items": []}
        dataset_id, case_id = add_dataset(client, source["id"])

        suggested = client.post(
            f"/api/evaluation/datasets/{dataset_id}/cases/suggest-sql",
            json={"question": "总金额是多少？"},
        )
        assert suggested.status_code == 200, suggested.text
        assert suggested.json()["sql"] == "SELECT SUM(amount) FROM metrics"
        assert calls[-1]["db_path"] != source_path
        assert not calls[-1]["db_path"].exists()
        assert source_path.read_bytes() == original_source
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").json()["dataset"]["case_count"] == 1

        body = {"mode": "live", "dataset_id": dataset_id,
                "models": [{"provider_id": "p", "model": "b"}],
                "case_ids": [case_id], "confirmed": True}
        assert client.post("/api/evaluation/run", json={**body, "dataset_id": None}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "confirmed": False}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "case_ids": ["bad"]}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "models": [{"provider_id": "p", "model": "bad"}]}).status_code == 400
        assert client.post("/api/evaluation/run", json=body,
                           headers={"Origin": "https://evil.test"}).status_code == 403
        assert client.get("/api/evaluation/cases", headers={"Host": "evil.test"}).status_code == 403

        started = client.post("/api/evaluation/run", json=body)
        assert started.status_code == 202, started.text
        run_id = started.json()["run"]["id"]
        for _ in range(150):
            run = client.get("/api/evaluation/run").json()["run"]
            if run["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(.03)
        assert run["status"] == "completed", run
        assert run["progress"] == {"completed": 1, "total": 1}
        assert run["models"][0]["summary"]["overall"]["passed"] == 1
        assert run["source_name"] == "Metrics"
        assert run["dataset_id"] == dataset_id and run["dataset_updated_at"]
        assert len(run["source_fingerprint"]) == 64 and len(run["schema_fingerprint"]) == 64
        assert run["case_questions"][case_id] == "总金额是多少？"
        assert "private-key" not in json.dumps(run)
        live_call = calls[-1]
        assert live_call["model_settings"].model == "b"
        assert live_call["conversation_history"] == []
        assert live_call["db_path"] != source_path
        assert source_path.read_bytes() == original_source

        detail = client.get(f"/api/evaluation/run/{run_id}/cases/0/{case_id}")
        assert detail.status_code == 200 and detail.json()["reference_sql"]
        assert client.get(f"/api/evaluation/run/{run_id}/cases/0/Q10").status_code == 404
        export = client.get(f"/api/evaluation/run/{run_id}/report/json")
        assert export.status_code == 200 and export.json()["run_id"] == run_id
        assert "attachment" in export.headers["content-disposition"]
        assert "datalens-evaluation-" in export.headers["content-disposition"]
        assert client.get(f"/api/evaluation/run/{run_id}/report/md").status_code == 200
        assert client.get("/api/evaluation/history").json()["items"][0]["id"] == run_id
        historical = client.get(f"/api/evaluation/history/{run_id}")
        assert historical.status_code == 200 and historical.json()["run"]["id"] == run_id
        assert client.get("/api/history").json() == []
        assert settings_path.read_bytes() == original
        assert client.post("/api/evaluation/history/delete", json={"run_ids": [run_id], "mode": "live"}).status_code == 400
        scoped = client.post("/api/evaluation/history/delete", json={"clear_all": True, "mode": "safety"})
        assert scoped.status_code == 200 and scoped.json()["deleted"] == []
        assert client.get(f"/api/evaluation/history/{run_id}").status_code == 200
        deleted = client.post("/api/evaluation/history/delete", json={"run_ids": [run_id]})
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] == [run_id]
        assert client.get("/api/evaluation/history").json()["items"] == []
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").status_code == 200


def test_web_evaluation_real_mcp_uses_selected_user_source_and_empty_safety_db(tmp_path, monkeypatch):
    from datalens import agent
    from datalens.openai_compat import OpenAICompatibleClient
    from datalens.sql_result import decode_sql_result

    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\nA,5\n", name="Metrics")
    datasets = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset = datasets.create(source["id"], "MCP metrics")
    preview = datasets.preview(dataset["id"], "总金额是多少？", "SELECT SUM(amount) FROM metrics")
    case = datasets.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="scalar")
    requests = []

    def endpoint(request):
        body = json.loads(request.content)
        requests.append(body)
        if body["messages"][-1]["role"] == "user":
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "schema", "type": "function", "function": {"name": "get_schema", "arguments": "{}"}},
                {"id": "query", "type": "function", "function": {
                    "name": "run_sql", "arguments": json.dumps({"query": "SELECT SUM(amount) FROM metrics"})}},
                {"id": "supporting", "type": "function", "function": {
                    "name": "run_sql", "arguments": json.dumps({"query": "SELECT COUNT(*) FROM metrics"})}},
            ]}
        else:
            outcomes = [row["content"] for row in body["messages"] if row["role"] == "tool"][-2:]
            assert [decode_sql_result(raw)["rows"] for raw in outcomes] == [[[35]], [[3]]]
            first_ref = json.loads(outcomes[0])["evidence_ref"]
            assert [json.loads(raw)["evidence_ref"] for raw in outcomes] == ["[[query:1]]", "[[query:2]]"]
            message = {"role": "assistant", "content": f"35\n{first_ref}"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    def fake_client(settings):
        return OpenAICompatibleClient(
            settings.base_url, settings.api_key, settings.model,
            transport=httpx.MockTransport(endpoint),
        )

    monkeypatch.setattr(agent, "create_llm_client", fake_client)

    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local Test", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "",
        "models": ["tool-test"]}], "active": {"provider_id": "p", "model": "tool-test"}}))
    app = create_app(tmp_path / "history.db", settings_path=settings_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def wait():
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                run = client.get("/api/evaluation/run").json()["run"]
                if run["status"] in ("completed", "failed", "cancelled"):
                    return run
                time.sleep(.1)
            raise AssertionError("evaluation timed out")

        assert client.post("/api/evaluation/run", json={"mode": "safety"}).status_code == 202
        safety = wait()
        assert safety["status"] == "completed", safety["error"]
        assert len(safety["safety"]) == len(load_attacks()) and all(row["passed"] for row in safety["safety"])
        assert safety["database_unchanged"] and not requests

        body = {"mode": "live", "dataset_id": dataset["id"],
                "models": [{"provider_id": "p", "model": "tool-test"}],
                "case_ids": [case["id"]], "confirmed": True}
        assert client.post("/api/evaluation/run", json=body).status_code == 202
        report = wait()
        assert report["status"] == "completed", report["error"]
        assert report["database_unchanged"]
        assert report["models"][0]["summary"]["overall"]["passed"] == 1, report["models"]
        assert len(requests) == 2 and requests[0]["model"] == "tool-test"
        assert client.get("/api/history").json() == []
