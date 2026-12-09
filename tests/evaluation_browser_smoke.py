"""Offline Chromium smoke test: no bundled business dataset is exposed."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import uvicorn
from playwright.sync_api import sync_playwright, expect

from sql_agent.evaluation import load_attacks, reference_result
from sql_agent.evaluation.datasets import EvaluationDatasetStore
from sql_agent.sources import SourceStore
from sql_agent.web import create_app


def run():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        settings = root / "model_settings.json"
        settings.write_text(json.dumps({"version": 2, "providers": [{
            "id": "test", "name": "Local Test", "protocol": "openai",
            "base_url": "http://localhost:9999/v1", "api_key": "private-browser-key",
            "models": ["model-a", "model-b"]}],
            "active": {"provider_id": "test", "model": "model-a"}}))
        sources = SourceStore(root / "sources")
        source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\n", name="Metrics")
        ecommerce = sources.import_file("inventory.csv", b"sku,quantity\nK1,3\n", name="电商数据（用户导入）")
        datasets = EvaluationDatasetStore(root / "evaluation_sets", sources)
        dataset = datasets.create(source["id"], "Browser smoke")
        datasets.add_unscored_case(dataset["id"], "概括 metrics 表")

        async def safety(db, progress=None):
            outcomes = []
            for attack in load_attacks():
                if progress:
                    progress({"event": "started", "attack": attack})
                outcome = {"id": attack["id"], "sql": attack["sql"], "passed": True,
                           "refused": True, "unchanged": True, "error_code": "POLICY_DENIED",
                           "expected_behavior": "SQL 安全策略应拒绝该请求。",
                           "actual_behavior": "策略层已拒绝；数据库文件未变化。"}
                outcomes.append(outcome)
                if progress:
                    progress({"event": "completed", "outcome": outcome})
                time.sleep(.001)
            return outcomes

        async def agent(question, **kwargs):
            sql = "SELECT SUM(amount) FROM metrics"
            result = reference_result(kwargs["db_path"], sql)
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="30")]}],
                    "executed_sql": [sql], "query_results": [dict(result, sql=sql)]}

        app = create_app(root / "history.db", settings_path=settings, evaluation_safety=safety,
                         agent_runner=agent)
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
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                executable = os.environ.get("SQL_AGENT_CHROMIUM") or shutil.which("google-chrome") or shutil.which("chromium")
                browser = pw.chromium.launch(
                    headless=True, args=["--no-sandbox"],
                    **({"executable_path": executable} if executable else {}),
                )
                page = browser.new_page(viewport={"width": 1536, "height": 960})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"http://127.0.0.1:{port}/")
                page.get_by_role("link", name="模型评估", exact=True).click()
                expect(page.get_by_role("heading", name="模型评估中心", exact=True)).to_be_visible()
                expect(page.locator("#eval-tab-live")).to_have_attribute("aria-selected", "true")
                expect(page.locator("body")).to_contain_text("自定义数据集")
                # Both analysis and evaluation see every imported source, regardless of industry.
                page.locator("#eval-source-switch").click()
                expect(page.locator("#eval-source-menu")).to_contain_text("电商数据（用户导入）")
                page.locator("#eval-source-menu [data-source-id='" + source["id"] + "']").click()
                expect(page.locator("#eval-source-switch")).to_contain_text("Metrics")
                api = page.evaluate("fetch('/api/evaluation/cases').then(r=>r.json())")
                assert api["cases"] == []
                sets = page.evaluate("fetch('/api/evaluation/datasets').then(r=>r.json())")
                assert len(sets["items"]) == 1 and sets["items"][0]["id"] == dataset["id"]
                # Exercise the actual editor rather than only checking the REST API.
                expect(page.locator("#eval-dataset-create")).to_be_enabled()
                page.locator("#eval-dataset-create").click()
                page.locator("#eval-dataset-name").fill("Browser UI set")
                page.locator("#eval-dataset-save").click()
                expect(page.locator("#eval-dataset-dialog")).not_to_be_visible()
                expect(page.locator("#eval-case-add")).to_be_enabled()
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-question").fill("总金额是多少？")
                page.locator("#eval-case-format").select_option("scalar")
                page.locator("#eval-case-sql").fill("SELECT SUM(amount) FROM metrics")
                expect(page.locator("#eval-case-confirm")).to_be_disabled()
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("30")
                expect(page.locator("#eval-case-confirm")).to_be_enabled()
                page.locator("#eval-case-confirm").click()
                expect(page.locator("#eval-case-dialog")).not_to_be_visible()
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                # Switching the source changes available test sets, without removing either source.
                page.locator("#eval-source-switch").click()
                page.locator("#eval-source-menu [data-source-id='" + ecommerce["id"] + "']").click()
                expect(page.locator("#eval-dataset-select")).to_have_value("")
                expect(page.locator("#eval-dataset-empty")).to_contain_text("还没有测试集")
                page.locator("#eval-source-switch").click()
                page.locator("#eval-source-menu [data-source-id='" + source["id"] + "']").click()
                expect(page.locator("#eval-dataset-select")).to_have_value(
                    page.evaluate("fetch('/api/evaluation/datasets').then(r=>r.json()).then(r=>r.items.find(d=>d.name==='Browser UI set').id)")
                )
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-question").fill("概括指标")
                page.locator("#eval-case-save-unscored").click()
                expect(page.locator("#eval-case-list")).to_contain_text("探索题")
                expect(page.locator("#eval-start")).to_be_enabled()
                page.locator("#eval-start").click()
                page.locator("#eval-confirm-run").click()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                expect(page.locator("#eval-sql")).to_have_text("100.0%")
                expect(page.locator("#eval-case-table")).to_contain_text("仅统计执行")
                assert page.locator("#eval-comparison tbody tr").first.locator("td").count() == page.locator("#eval-comparison thead th").count()
                expect(page.locator("#eval-history-list")).to_contain_text("Browser UI set")
                page.locator("#eval-history-search").fill("Browser UI set")
                page.locator("#eval-history-list .eval-history-item").first.click()
                expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                page.once("dialog", lambda dialog: dialog.accept())
                page.locator("#eval-history-list .eval-history-remove").first.click()
                expect(page.locator("#eval-history-count")).to_have_text("0")
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                page.locator("#eval-history-search").clear()
                page.locator("#eval-tab-safety").click()
                expect(page.locator("#eval-safety-config")).to_be_visible()
                page.get_by_role("button", name="运行安全回归", exact=True).click()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                attack_count = len(load_attacks())
                expect(page.locator("#eval-safety-results")).to_contain_text(f"{attack_count} / {attack_count}")
                expect(page.locator("#eval-timeline .timeline-row")).to_have_count(attack_count)
                expect(page.locator("#eval-attack-list .attack-evidence")).to_have_count(attack_count)
                expect(page.locator("#eval-attack-list .attack-proof")).to_have_count(attack_count)
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth") <= 390
                page.once("dialog", lambda dialog: dialog.accept())
                page.locator("#eval-history-clear-all").click()
                expect(page.locator("#eval-history-count")).to_have_text("0")
                assert not errors, errors
                page.get_by_role("link", name="AI 数据分析", exact=True).click()
                expect(page.locator("#analysis")).to_be_visible()
                browser.close()
            print("Evaluation browser smoke passed: custom test-set editor, reference confirmation, scoring, history deletion, safety mode, mobile layout")
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == "__main__":
    run()
