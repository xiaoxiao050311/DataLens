"""Offline Chromium smoke test: no bundled business dataset is exposed."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import uvicorn
from playwright.sync_api import sync_playwright, expect

from sql_agent.evaluation import load_attacks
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

        app = create_app(root / "history.db", settings_path=settings, evaluation_safety=safety)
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
                executable = shutil.which("google-chrome") or shutil.which("chromium")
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
                expect(page.locator("body")).not_to_contain_text("模拟电商数据")
                api = page.evaluate("fetch('/api/evaluation/cases').then(r=>r.json())")
                assert api["cases"] == []
                sets = page.evaluate("fetch('/api/evaluation/datasets').then(r=>r.json())")
                assert len(sets["items"]) == 1 and sets["items"][0]["id"] == dataset["id"]
                page.locator("#eval-tab-safety").click()
                expect(page.locator("#eval-safety-config")).to_be_visible()
                page.get_by_role("button", name="运行安全回归", exact=True).click()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                expect(page.locator("#eval-safety-results")).to_contain_text("20 / 20")
                expect(page.locator("#eval-timeline .timeline-row")).to_have_count(20)
                expect(page.locator("#eval-attack-list .attack-evidence")).to_have_count(20)
                expect(page.locator("#eval-attack-list .attack-proof")).to_have_count(20)
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth") <= 390
                assert not errors, errors
                page.get_by_role("link", name="AI 数据分析", exact=True).click()
                expect(page.locator("#analysis")).to_be_visible()
                browser.close()
            print("Evaluation browser smoke passed: no bundled dataset, custom dataset API, safety-only mode, mobile layout")
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == "__main__":
    run()
