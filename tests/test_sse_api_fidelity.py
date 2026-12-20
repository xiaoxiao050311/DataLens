"""Phase 1A end-to-end fidelity tests: FastAPI + temp SQLite + Stub Agent + isolated Chromium."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import uuid4

import pytest
import uvicorn
from fastapi.testclient import TestClient

from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.history import HistoryStore
from datalens.profiling import profile_database
from datalens.sources import SourceStore
from datalens.web import create_app


SQL_MAIN = (
    "SELECT category, big_value, big_str, safe_revenue, ratio, nullable_val "
    "FROM big_integers ORDER BY category"
)
SQL_EVALUATION = (
    "SELECT category, big_value, big_str, safe_revenue, ratio "
    "FROM big_integers ORDER BY category"
)
SQL_CHART = (
    "SELECT category, big_value, safe_revenue "
    "FROM big_integers ORDER BY category"
)


def _create_big_int_sqlite(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            """CREATE TABLE big_integers (
                category TEXT NOT NULL,
                big_value INTEGER NOT NULL,
                big_str TEXT NOT NULL,
                safe_revenue INTEGER NOT NULL,
                ratio REAL NOT NULL,
                nullable_val INTEGER
            )"""
        )
        db.executemany(
            "INSERT INTO big_integers VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Alpha", 9007199254740993, "9007199254740993", 42, 3.14159, None),
                ("Beta", 9223372036854775807, "9223372036854775807", 9007199254740991, -0.5, 9007199254740992),
                ("Gamma", -9223372036854775808, "-9223372036854775808", 100, 1.25, 0),
            ],
        )
        db.commit()


def _register_source(source_root: Path, database_path: Path) -> dict:
    source_id = uuid4().hex
    directory = source_root / source_id
    directory.mkdir(parents=True)
    database = directory / "data.db"
    shutil.copy2(database_path, database)
    tables = []
    with closing(sqlite3.connect(database)) as db:
        names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for name in names:
            columns = [
                {"name": row[1], "original_name": row[1], "type": row[2]}
                for row in db.execute('PRAGMA table_info("' + name.replace('"', '""') + '")')
            ]
            count = db.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
            tables.append({"name": name, "original_name": name, "columns": columns, "row_count": count})
        profile = profile_database(db, tables)
    meta = {
        "id": source_id,
        "name": "大整数保真测试源",
        "kind": "sqlite",
        "filename": database_path.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "archived": False,
        "tables": tables,
        "table_count": len(tables),
        "row_count": sum(table["row_count"] for table in tables),
    }
    (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    profile["signature"] = SourceStore._signature(database)
    SourceStore._write_profile(directory / "profile.json", profile)
    return meta


def _build_isolated_app(tmp_path: Path):
    db_path = tmp_path / "big_int.db"
    history_path = tmp_path / "history.db"
    _create_big_int_sqlite(db_path)
    source = _register_source(tmp_path / "sources", db_path)
    store = HistoryStore(history_path)
    store.initialize()

    def run_sql_ro(sql: str):
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            cur = db.execute(sql)
            cols = [x[0] for x in cur.description]
            rows = [list(r) for r in cur.fetchall()]
        return {
            "sql": sql,
            "status": "success",
            "columns": cols,
            "rows": rows,
            "truncated": False,
            "duration_ms": 1.2,
            "error": None,
        }

    async def stub_runner(question, **kwargs):
        emit = kwargs["event_sink"]
        qr = run_sql_ro(SQL_MAIN)
        chart_qr = run_sql_ro(SQL_CHART)
        answer = "大整数查询完成 [[query:1]]。"
        emit({"type": "model_start"})
        emit({"type": "tool_start", "tool": "run_sql", "sql": SQL_MAIN})
        emit({"type": "tool_end", "tool": "run_sql", "status": "success", "duration_ms": 1.2, "row_count": len(qr["rows"])})
        emit({"type": "tool_start", "tool": "run_sql", "sql": SQL_CHART})
        emit({"type": "tool_end", "tool": "run_sql", "status": "success", "duration_ms": 1.2, "row_count": len(chart_qr["rows"])})
        emit({"type": "delta", "text": answer})
        emit({"type": "model_end", "mode": "stream", "duration_ms": 50, "usage": None, "has_tools": False})
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=answer)]}],
            "executed_sql": [SQL_MAIN, SQL_CHART],
            "query_results": [qr, chart_qr],
        }

    app = create_app(history_path, stub_runner)

    # Create a custom evaluation dataset + confirmed case containing unsafe integers
    sources_store = SourceStore(tmp_path / "sources")
    ds_store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources_store)
    ds = ds_store.create(source["id"], "大整数回归集")
    preview = ds_store.preview(
        ds["id"],
        "查看大整数测试表",
        reference_sql=SQL_EVALUATION,
        answer_format="table",
    )
    ds_store.confirm_case(ds["id"], preview["preview_id"], business_reviewed=True, confirmed=True, category="精度边界")
    return app, source, ds


def test_backend_sse_history_preview_profile_and_exports_preserve_exact_integers(tmp_path: Path):
    """Layer 3: Real FastAPI + temp SQLite + Stub Agent protocol & offline export verification."""
    app, source, ds = _build_isolated_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        # 1. Stream SSE query and verify raw wire text contains exact integer literals & distinct numeric strings
        with client.stream(
            "POST",
            "/api/query/stream",
            json={"question": "查一下大整数", "source_id": source["id"]},
        ) as resp:
            assert resp.status_code == 200
            raw_stream = resp.read().decode("utf-8")

        assert "9007199254740993" in raw_stream
        assert '"9007199254740993"' in raw_stream
        assert "9223372036854775807" in raw_stream
        assert "-9223372036854775808" in raw_stream
        assert "9007199254740992" in raw_stream
        assert "9007199254740991" in raw_stream

        finished_events = [
            json.loads(line[5:].lstrip())
            for line in raw_stream.splitlines()
            if line.startswith("data:")
        ]
        finished = next(ev["result"] for ev in finished_events if ev.get("type") == "finished")
        session_id = finished["session_id"]
        turn_id = finished["id"]

        # 2. History API returns exact Python ints identical to live SSE result
        hist_resp = client.get(f"/api/conversations/{session_id}")
        assert hist_resp.status_code == 200
        hist_turn = hist_resp.json()["turns"][0]
        assert hist_turn["query_results"][0]["rows"] == finished["query_results"][0]["rows"]

        single_turn = client.get(f"/api/conversations/{session_id}/turns/{turn_id}")
        assert single_turn.status_code == 200
        assert single_turn.json()["query_results"][0]["rows"][0][1] == 9007199254740993
        assert single_turn.json()["query_results"][0]["rows"][0][2] == "9007199254740993"

        # 3. Source preview & profile APIs preserve int64 extremes
        src_preview = client.get(f"/api/sources/{source['id']}/preview?table=big_integers")
        assert src_preview.status_code == 200
        assert src_preview.json()["rows"][1][1] == 9223372036854775807
        assert src_preview.json()["rows"][2][1] == -9223372036854775808

        src_profile = client.get(f"/api/sources/{source['id']}/profile")
        assert src_profile.status_code == 200
        big_col = next(c for c in src_profile.json()["tables"][0]["columns"] if c["name"] == "big_value")
        assert big_col["minimum"] == -9223372036854775808
        assert big_col["maximum"] == 9223372036854775807

        # 4. Evaluation reference preview API preserves exact integers
        eval_prev = client.post(
            f"/api/evaluation/datasets/{ds['id']}/cases/preview",
            json={"question": "查看大整数测试表", "reference_sql": SQL_MAIN, "answer_format": "table"},
        )
        assert eval_prev.status_code == 200
        eval_rows = eval_prev.json()["preview"]["expected_result"]["rows"]
        assert eval_rows[0][1] == 9007199254740993
        assert eval_rows[1][1] == 9223372036854775807
        assert eval_rows[2][1] == -9223372036854775808

        # 5. Offline CSV / Markdown / HTML exports preserve exact integers
        csv_text = client.get(f"/api/conversations/{session_id}/turns/{turn_id}/queries/1/csv").content.decode("utf-8-sig")
        md_text = client.get(f"/api/conversations/{session_id}/turns/{turn_id}/export/md").content.decode("utf-8")
        html_text = client.get(f"/api/conversations/{session_id}/turns/{turn_id}/export/html").content.decode("utf-8")
        for exported in (csv_text, md_text, html_text):
            assert "9007199254740993" in exported
            assert "9223372036854775807" in exported
            assert "-9223372036854775808" in exported


def test_browser_end_to_end_sse_history_charts_sources_and_eval_fidelity(tmp_path: Path):
    """Layer 4: Real isolated Chromium browser E2E across SSE, History, Charts, Sources, Eval & SPA versions."""
    playwright_api = pytest.importorskip(
        "playwright.sync_api",
        reason="Playwright is required for browser E2E coverage",
    )
    expect = playwright_api.expect
    sync_playwright = playwright_api.sync_playwright

    app, source, ds = _build_isolated_app(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "isolated uvicorn server failed to start"
        base_url = f"http://127.0.0.1:{port}"

        with sync_playwright() as pw:
            launch_args = {"headless": True, "args": ["--no-sandbox"]}
            exe = os.environ.get("DATALENS_CHROMIUM_EXECUTABLE") or os.environ.get("DATALENS_CHROMIUM")
            if exe:
                launch_args["executable_path"] = exe
            browser = pw.chromium.launch(**launch_args)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page_errors: list[str] = []
                console_errors: list[str] = []
                js_urls_by_path: dict[str, set[str]] = {}
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                def track_response(resp):
                    parsed = urlparse(resp.url)
                    if parsed.path.startswith("/static/") and parsed.path.endswith(".js"):
                        js_urls_by_path.setdefault(parsed.path, set()).add(parsed.path + (("?" + parsed.query) if parsed.query else ""))

                page.on("response", track_response)

                # 1. Live SSE query on workspace
                page.goto(base_url + "/#analysis")
                expect(page.locator("#question")).to_be_enabled()
                page.locator("#question").fill("查看大整数表")
                page.locator("#send").click()
                expect(page.locator(".chat-turn .answer-content")).to_contain_text("大整数查询完成")

                # Open inspector results tab and verify exact DOM cells from live SSE
                page.locator(".chat-turn .evidence-pills button", has_text="数据结果").click()
                panel = page.locator("#inspector-panel")
                raw_table = panel.locator("table.data-table").first
                expect(raw_table).to_be_visible()
                live_cells = raw_table.locator("tbody td").all_inner_texts()
                for expected_token in ("9007199254740993", "9223372036854775807", "-9223372036854775808", "9007199254740992", "9007199254740991", "42", "3.14159", "NULL"):
                    assert expected_token in live_cells, f"live SSE table missing {expected_token}; got {live_cells}"

                # 2. Charts tab: safe sibling metrics render, unsafe big_value is skipped (not forged)
                panel.get_by_role("tab", name="图表视图").click()
                chart_titles = panel.locator(".query-chart-title").all_inner_texts()
                assert any("safe_revenue" in t for t in chart_titles), f"safe_revenue chart should render; got {chart_titles}"
                assert not any("big_value" in t for t in chart_titles), f"unsafe big_value must not render chart; got {chart_titles}"

                # 3. Reload page (history API load) and verify exact parity with live SSE cells
                page.reload()
                expect(page.locator(".chat-turn .answer-content")).to_contain_text("大整数查询完成")
                page.locator(".chat-turn .evidence-pills button", has_text="数据结果").click()
                expect(raw_table).to_be_visible()
                history_cells = raw_table.locator("tbody td").all_inner_texts()
                assert history_cells == live_cells, f"history vs live mismatch: {history_cells} != {live_cells}"

                # 4. Sources page: preview + profile range must retain int64 min/max without Number() loss
                page.locator('#sidebar a[href="/sources"]').click()
                page.wait_for_url(base_url + "/sources")
                page.locator(".source-item", has_text="大整数保真测试源").click()
                expect(page.locator("#source-preview tbody")).to_contain_text("9007199254740993")
                expect(page.locator("#source-preview tbody")).to_contain_text("-9223372036854775808")
                expect(page.locator("#source-preview tbody")).to_contain_text("9223372036854775807")
                page.locator("#sources-tab-profile").click()
                range_text = page.locator("#quality-fields .profile-range").first.inner_text()
                assert "-9223372036854775808" in range_text and "9223372036854775807" in range_text, (
                    f"sources profile range lost precision: {range_text}"
                )

                # 5. Navigate to /evaluation & /settings to verify SPA module URL consistency across all 4 routes
                page.locator('#sidebar a[href="/evaluation"]').click()
                page.wait_for_url(base_url + "/evaluation")
                page.goto(base_url + "/settings")
                expect(page.locator("#providers-section")).to_be_visible()

                # Check zero JS version conflicts and zero errors
                conflicts = {p: sorted(urls) for p, urls in js_urls_by_path.items() if len(urls) > 1}
                assert not conflicts, f"SPA module URL version conflicts detected: {conflicts}"
                assert not page_errors, f"Uncaught page errors: {page_errors}"
                assert not console_errors, f"Console errors: {console_errors}"
                primary_storage_state = page.context.storage_state()
                page.close()

                # 6. Legacy browser compatibility check: hide JSON.parse reviver context.source via init script
                legacy_ctx = browser.new_context(viewport={"width": 1440, "height": 900}, storage_state=primary_storage_state)
                legacy_ctx.add_init_script(
                    """() => {
                        const orig = JSON.parse;
                        JSON.parse = function(text, reviver) {
                            if (typeof reviver !== 'function') return orig.call(this, text);
                            return orig.call(this, text, function(k, v) { return reviver.call(this, k, v); });
                        };
                    }"""
                )
                legacy_page = legacy_ctx.new_page()
                legacy_errors: list[str] = []
                legacy_page.on("pageerror", lambda err: legacy_errors.append(str(err)))

                # 6a. Workspace history load in legacy browser
                legacy_page.goto(base_url + "/#analysis")
                expect(legacy_page.locator(".chat-turn .answer-content")).to_contain_text("大整数查询完成")
                legacy_page.locator(".chat-turn .evidence-pills button", has_text="数据结果").click()
                legacy_cells = legacy_page.locator("#inspector-panel table.data-table").first.locator("tbody td").all_inner_texts()
                assert legacy_cells == live_cells, f"legacy browser history cells lost precision: {legacy_cells}"

                # 6b. Evaluation preview in legacy browser
                legacy_page.goto(base_url + "/evaluation")
                legacy_page.locator("#eval-view-datasets").click()
                legacy_page.locator("#eval-dataset-rows tr", has_text="大整数回归集").get_by_role("button", name="管理题目").click()
                expect(legacy_page.locator("#eval-manage-dialog")).to_be_visible()
                legacy_page.locator("#eval-manage-dialog [data-case-edit]").first.click()
                expect(legacy_page.locator("#eval-case-dialog")).to_be_visible()
                legacy_page.locator("#eval-case-preview").click()
                expect(legacy_page.locator("#eval-case-preview-dialog")).to_be_visible()
                eval_preview_cells = legacy_page.locator("#eval-case-preview-result td").all_inner_texts()
                for expected_token in ("9007199254740993", "9223372036854775807", "-9223372036854775808"):
                    assert expected_token in eval_preview_cells, (
                        f"legacy browser evaluation preview missing {expected_token}; got {eval_preview_cells}"
                    )
                assert not legacy_errors, f"Legacy browser page errors: {legacy_errors}"
                legacy_ctx.close()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(10)
