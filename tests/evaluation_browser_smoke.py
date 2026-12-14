"""Offline Chromium smoke test: no bundled business dataset is exposed."""
from __future__ import annotations

import base64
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


def screenshot(page, label):
    if os.getenv("CI"):
        encoded = base64.b64encode(page.screenshot(type="jpeg", quality=65)).decode()
        for index in range(0, len(encoded), 6000):
            print(label + ":" + encoded[index:index + 6000])


def assert_dialog_accessible(page, selector, action):
    dialog = page.locator(selector)
    expect(dialog).to_be_visible()
    bounds = dialog.bounding_box()
    viewport = page.viewport_size
    assert bounds["x"] >= -1 and bounds["y"] >= -1, (selector, bounds)
    assert bounds["x"] + bounds["width"] <= viewport["width"] + 1, (selector, bounds)
    assert bounds["y"] + bounds["height"] <= viewport["height"] + 1, (selector, bounds)
    assert dialog.evaluate("(d) => d.scrollWidth <= d.clientWidth + 1"), selector
    button = page.locator(action)
    button.scroll_into_view_if_needed()
    expect(button).to_be_in_viewport()
    expect(button).to_be_enabled()
    # Playwright trial click tests real hit-testing, without submitting or running anything.
    button.click(trial=True)


def assert_selection_toast(page, message):
    toast = page.locator("dialog[open] .eval-feedback-toast-host:visible")
    if toast.count() == 0:
        toast = page.locator("#eval-selection-toast")
    expect(toast).to_have_text(message)
    expect(toast).to_be_visible()
    page.wait_for_timeout(200)
    geometry = toast.evaluate("""el => {
        const style = getComputedStyle(el), r = el.getBoundingClientRect();
        const card = el.closest('[data-feedback-anchor]')?.getBoundingClientRect()
            || el.closest('dialog')?.getBoundingClientRect() || null;
        return {
            toast: el.classList.contains('dl-toast'), pageNotice: el.classList.contains('page-notice'),
            error: el.classList.contains('is-error'), position: style.position,
            pointerEvents: style.pointerEvents,
            centerDelta: card ? Math.abs(r.left + r.width / 2 - card.left - card.width / 2) : Infinity,
            width: r.width, maxWidth: style.maxWidth, bottom: r.bottom, animationName: style.animationName,
            viewport: innerHeight, cardBottom: card ? card.bottom : null, cardWidth: card ? card.width : null,
            parent: el.parentElement?.className, transform: style.transform
        };
    }""")
    assert geometry["error"] and geometry["centerDelta"] < 2, geometry
    assert geometry["cardBottom"] is not None, geometry
    assert geometry["toast"] and not geometry["pageNotice"], geometry
    assert geometry["position"] == "absolute", geometry
    assert geometry["pointerEvents"] == "none", geometry
    assert geometry["width"] <= geometry["cardWidth"] * .5 + 1, geometry
    cardGap = geometry["cardBottom"] - geometry["bottom"]
    assert 10 <= cardGap <= 18, {**geometry, "cardGap": cardGap}
    expect(page.locator("dialog[open]:not(#eval-create-dialog)")).to_have_count(0)
    expect(toast).to_be_hidden(timeout=3500)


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
                if len(outcomes) == 0:
                    time.sleep(2.4)  # Keep the preflight phase visible for one browser poll.
                outcome = {"id": attack["id"], "sql": attack["sql"], "passed": True,
                           "refused": True, "unchanged": True, "error_code": "POLICY_DENIED",
                           "expected_behavior": "SQL 安全策略应拒绝该请求。",
                           "actual_behavior": "策略层已拒绝；数据库文件未变化。"}
                outcomes.append(outcome)
                if progress:
                    progress({"event": "completed", "outcome": outcome})
                time.sleep(.001)
            return outcomes

        reject_model = False

        async def agent(question, **kwargs):
            if reject_model:
                raise RuntimeError("Synthetic provider failure")
            sql = "SELECT SUM(amount) FROM metrics"
            if question.startswith("模拟 SQL 执行失败"):
                return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="查询未成功")]}],
                        "executed_sql": [sql],
                        "query_results": [{"status": "error", "sql": sql, "error": "模拟 SQL 执行失败"}]}
            result = reference_result(kwargs["db_path"], sql)
            if question.startswith("总金额是多少？"):
                supporting_sql = "SELECT COUNT(*) FROM metrics"
                supporting = reference_result(kwargs["db_path"], supporting_sql)
                return {"messages": [{"role": "assistant", "content": [
                            SimpleNamespace(type="text", text="30\n[[query:1]]")
                        ]}], "executed_sql": [sql, supporting_sql],
                        "query_results": [dict(result, sql=sql), dict(supporting, sql=supporting_sql)]}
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
                # An initializing workspace rejects route changes until its initial reads finish.
                expect(page.locator("#question")).to_be_enabled()
                page.get_by_role("link", name="模型评估", exact=True).click()
                expect(page.get_by_role("heading", name="模型评估", exact=True)).to_be_visible()
                expect(page.locator("#eval-history-drawer")).to_be_visible()
                expect(page.locator("#eval-config-panel")).to_be_hidden()
                expect(page.locator("#eval-run-panel")).to_be_hidden()
                # The create action belongs to the experiment history toolbar, not the mode selector.
                expect(page.locator("#eval-history-controls > .eval-history-action-group > #eval-new")).to_be_visible()
                expect(page.locator(".eval-mode-bar #eval-new")).to_have_count(0)
                assert page.locator("#eval-new").evaluate("""el => {
                    const button = el.getBoundingClientRect();
                    const toolbar = document.querySelector('#eval-history-controls').getBoundingClientRect();
                    const search = document.querySelector('#eval-history-search-wrap').getBoundingClientRect();
                    const filters = document.querySelector('.eval-history-filters').getBoundingClientRect();
                    const batch = document.querySelector('#eval-history-toolbar');
                    const centerY = rect => (rect.top + rect.bottom) / 2;
                    const actions = [...batch.querySelectorAll('button')].map(el => el.getBoundingClientRect());
                    return batch.parentElement === el.parentElement
                        && actions.length === 2
                        && actions.every(rect => Math.abs(centerY(rect) - centerY(search)) < 2 && Math.abs(rect.height - button.height) < 1 && rect.left >= filters.right && rect.right <= button.left)
                        && actions[0].right <= actions[1].left
                        && button.left - actions[1].right <= 12
                        && Math.abs(button.right - toolbar.right) < 2
                        && Math.abs(centerY(button) - centerY(search)) < 2
                        && button.top > document.querySelector('#eval-library-tabs').getBoundingClientRect().bottom;
                }""")
                expect(page.locator("#eval-history-select-all")).to_be_enabled()
                expect(page.locator("#eval-history-delete-selected")).to_be_enabled()
                page.locator("#eval-history-select-all").click()
                expect(page.locator("#eval-history-empty")).to_have_text("暂无评估记录")
                page.locator("#eval-history-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的评估记录")
                expect(page.locator("#eval-history-delete-selected")).to_be_focused()
                # The main-area center follows real sidebar state, not a hard-coded viewport offset.
                page.locator("#sidebar-collapse-btn").click()
                expect(page.locator("#app-shell")).to_have_attribute("data-sidebar-effective", "collapsed")
                page.locator("#eval-history-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的评估记录")
                page.locator("#sidebar-collapse-btn").click()
                expect(page.locator("#app-shell")).to_have_attribute("data-sidebar-effective", "expanded")
                page.locator("#sidebar-resizer").press("ArrowRight")
                page.locator("#eval-history-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的评估记录")
                page.locator("#sidebar-resizer").press("ArrowLeft")
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.locator("#app-shell")).to_have_attribute("data-sidebar-effective", "drawer")
                page.locator("#eval-history-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的评估记录")
                page.set_viewport_size({"width": 1536, "height": 960})
                expect(page.locator("#app-shell")).to_have_attribute("data-sidebar-effective", "expanded")
                # The mode indicator moves without changing the tab semantics.
                page.emulate_media(reduced_motion="no-preference")
                page.locator("#eval-tab-safety").hover()
                page.mouse.down()
                page.wait_for_function("""() => Math.abs(parseFloat(getComputedStyle(document.querySelector('#eval-tab-safety')).scale)-.98)<.001""")
                page.mouse.up()
                expect(page.locator("#eval-tab-safety")).to_have_attribute("aria-selected", "true")
                expect(page.locator("#eval-new")).to_be_hidden()
                page.wait_for_function("""() => {
                    const s=getComputedStyle(document.querySelector('.eval-mode-segment'),'::before');
                    return new DOMMatrix(s.transform).m41 > 0;
                }""")
                page.locator("#eval-tab-live").click()
                expect(page.locator("#eval-tab-live")).to_have_attribute("aria-selected", "true")
                page.wait_for_function("""() => {
                    const s=getComputedStyle(document.querySelector('.eval-mode-segment'),'::before');
                    return Math.abs(new DOMMatrix(s.transform).m41)<0.5;
                }""")
                page.locator("#eval-view-datasets").click()
                expect(page.locator("#eval-new")).to_be_hidden()
                expect(page.locator("#eval-library-create")).to_be_visible()
                page.locator("#eval-library-create").click()
                assert_dialog_accessible(page, "#eval-dataset-dialog", "#eval-dataset-save")
                expect(page.locator("#eval-datasets-library")).to_be_visible()
                expect(page.locator("#eval-dataset-source-select option")).to_have_count(2)
                dialog = page.locator("#eval-dataset-dialog")
                original = dialog.bounding_box()
                page.locator("#eval-dataset-save").click()
                error = page.locator("#eval-dataset-error")
                expect(error).to_have_text("请填写测试集名称")
                expect(error).to_be_visible()
                page.wait_for_timeout(200)
                assert error.evaluate("""el => {
                    const r = el.getBoundingClientRect(), card = el.closest('dialog').getBoundingClientRect();
                    return el.classList.contains('dl-toast') && el.classList.contains('is-error')
                        && getComputedStyle(el).position === 'absolute'
                        && Math.abs(r.left + r.width / 2 - card.left - card.width / 2) < 2
                        && r.width <= card.width * .5 + 1
                        && card.bottom - r.bottom >= 14 && card.bottom - r.bottom <= 16;
                }""")
                assert abs(dialog.bounding_box()["height"] - original["height"]) < 1
                expect(error).to_be_hidden(timeout=3500)
                expect(dialog).to_be_visible()
                page.locator("#eval-dataset-name").fill("未保存测试集")
                page.keyboard.press("Escape")
                expect(page.locator("#eval-dataset-dialog")).to_be_hidden()
                expect(page.locator("#eval-library-create")).to_be_focused()
                expect(page.locator("#eval-dataset-rows")).not_to_contain_text("未保存测试集")
                expect(page.locator("#eval-dataset-rows")).to_contain_text("Metrics")
                assert page.locator(".eval-library-toolbar").evaluate("el=>parseFloat(getComputedStyle(el).marginBottom)") >= 10
                expect(page.locator("#eval-dataset-rows")).to_contain_text("仅探索题")
                library_row = page.locator("#eval-dataset-rows tr").filter(has_text="Browser smoke")
                library_row.get_by_role("button", name="管理题目").click()
                expect(page.locator("#eval-manage-dialog")).to_be_visible()
                manage_layout = page.locator("#eval-manage-dialog").evaluate("""el => {
                    const rect = selector => el.querySelector(selector).getBoundingClientRect().height;
                    const body = el.querySelector('.eval-manage-body');
                    const style = getComputedStyle(body);
                    return {
                        dialog: el.getBoundingClientRect().height,
                        head: rect('.dialog-head'),
                        body: rect('.eval-manage-body'),
                        foot: rect('.dialog-foot'),
                        bodyMaxHeight: style.maxHeight,
                        bodyFlex: style.flex,
                        bodyOverflow: style.overflow
                    };
                }""")
                assert manage_layout["dialog"] < 520, f"manage dialog layout: {manage_layout}"
                expect(page.locator("#eval-manage-dataset-name")).to_have_text("Browser smoke")
                expect(page.locator("#eval-manage-case-summary")).to_contain_text("1 道题")
                expect(page.locator("#eval-manage-case-slot")).to_contain_text("概括 metrics 表")
                assert page.locator("#eval-manage-dialog .case-option").evaluate("el => getComputedStyle(el).borderRadius !== '0px'")
                expect(page.locator("#eval-config-panel")).to_be_hidden()
                page.locator("#eval-manage-close").click()
                expect(page.locator("#eval-manage-dialog")).to_be_hidden()
                for action in ("manage", "edit", "duplicate", "delete"):
                    expect(library_row.locator('[data-dataset-action="' + action + '"]')).to_have_count(1)
                # Keep unrelated controls clickable during a write; handlers explain why an action cannot proceed.
                # Delay a duplicate response without creating persistent test data.
                page.evaluate("""() => {
                    const original = window.fetch.bind(window);
                    window.__restoreDatasetFetch = () => { window.fetch = original; };
                    window.fetch = (input, init) => {
                        if (typeof input === 'string' && input.endsWith('/duplicate') && init?.method === 'POST') {
                            return new Promise(resolve => { window.__releaseDatasetWrite = () => resolve(
                                new Response(JSON.stringify({detail:'测试复制取消'}), {
                                    status: 409, headers: {'Content-Type': 'application/json'}
                                })
                            ); });
                        }
                        return original(input, init);
                    };
                }""")
                page.locator("#eval-dataset-rows tr").filter(has_text="Browser smoke").locator('[data-dataset-action="duplicate"]').click()
                page.wait_for_function("typeof window.__releaseDatasetWrite === 'function'")
                for control in ("eval-tab-live", "eval-tab-safety", "eval-view-datasets", "eval-library-create"):
                    expect(page.locator("#" + control)).to_be_enabled()
                page.locator("#eval-tab-safety").click()
                toast = page.locator("#eval-selection-toast")
                expect(toast).to_have_text("测试集正在保存，请稍候再切换模式")
                expect(toast).to_be_visible()
                expect(toast).to_have_css("position", "absolute")
                expect(page.locator("#eval-datasets-library")).to_be_visible()
                expect(page.locator("#eval-tab-live")).to_have_attribute("aria-selected", "true")
                page.locator("#eval-library-create").click()
                expect(toast).to_have_text("当前评估或测试集操作正在处理中，请稍候")
                expect(page.locator("#eval-library-create")).to_be_enabled()
                page.evaluate("window.__releaseDatasetWrite(); window.__restoreDatasetFetch()")
                expect(page.locator("#eval-view-datasets")).to_be_enabled()
                page.locator("#eval-library-create").click()
                assert_dialog_accessible(page, "#eval-dataset-dialog", "#eval-dataset-save")
                expect(page.locator("#eval-dataset-source-select option")).to_have_count(2)
                page.locator("#eval-dataset-source-select").select_option(source["id"])
                description = page.locator("#eval-dataset-description")
                prefix = "记录测试集用途"
                wrapped_description = prefix + "1" * 350
                description.fill(wrapped_description)
                description.press("ControlOrMeta+Home")
                description.press("End")
                assert len(prefix) < description.evaluate("el => el.selectionStart") < len(wrapped_description)
                expect(description).to_have_value(wrapped_description)
                description.fill("")
                page.locator("#eval-dataset-name").fill("Browser UI set")
                page.locator("#eval-dataset-save").click()
                expect(page.locator("#eval-dataset-dialog")).to_be_hidden()
                expect(page.locator("#eval-dataset-rows")).to_contain_text("Browser UI set")
                page.locator("#eval-view-history").click()
                page.locator("#eval-new").click()
                expect(page.locator("#eval-create-dialog")).to_be_visible()
                dialog_box = page.locator("#eval-create-dialog").bounding_box()
                footer_box = page.locator("#eval-config-footer").bounding_box()
                assert dialog_box["height"] < 700, f"creation dialog should shrink to content, got {dialog_box['height']:.0f}px"
                bottom_gap = dialog_box["y"] + dialog_box["height"] - (footer_box["y"] + footer_box["height"])
                assert bottom_gap <= 24, f"creation dialog has excessive bottom whitespace: {bottom_gap:.0f}px"
                expect(page.locator(".eval-data-section")).to_be_visible()
                expect(page.locator(".eval-case-section")).to_be_visible()
                expect(page.locator("#eval-start")).to_be_enabled()
                page.locator("#eval-start").click()
                assert_selection_toast(page, "请先选择已确认的测试题")
                expect(page.locator("#eval-confirm")).to_be_hidden()
                expect(page.locator("#eval-create-dialog #eval-config-panel")).to_be_visible()
                expect(page.locator("#eval-history-drawer")).to_be_visible()
                expect(page.locator("#eval-tab-live")).to_have_attribute("aria-selected", "true")
                expect(page.locator("#eval-config-panel")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#eval-create-dialog")).to_be_hidden()
                expect(page.locator("#eval-new")).to_be_focused()
                page.locator("#eval-new").click()
                expect(page.locator("#eval-create-dialog")).to_be_visible()
                # Both analysis and evaluation see every imported source, regardless of industry.
                page.locator("#eval-source-switch").click()
                expect(page.locator("#eval-source-menu")).to_contain_text("电商数据（用户导入）")
                page.wait_for_function("""() => {
                    const button = document.querySelector('#eval-source-switch').getBoundingClientRect();
                    const menu = document.querySelector('#eval-source-menu').getBoundingClientRect();
                    return Math.abs(menu.left - button.left) < 1;
                }""")
                page.locator("#eval-source-menu [data-source-id='" + source["id"] + "']").click()
                expect(page.locator("#eval-source-switch")).to_contain_text("Metrics")
                api = page.evaluate("fetch('/api/evaluation/cases').then(r=>r.json())")
                assert api["cases"] == []
                sets = page.evaluate("fetch('/api/evaluation/datasets').then(r=>r.json())")
                assert len(sets["items"]) == 2
                browser_ui_dataset = page.evaluate("fetch('/api/evaluation/datasets').then(r=>r.json()).then(r=>r.items.find(d=>d.name==='Browser UI set'))")
                browser_ui_set_id = browser_ui_dataset["id"]
                assert browser_ui_dataset["source_id"] == source["id"], browser_ui_dataset
                selector_state = page.evaluate("""() => {
                    const select = document.querySelector("#eval-dataset-select");
                    const wrapper = select?.closest(".dl-select");
                    return {
                        value: select?.value,
                        options: [...(select?.options || [])].map(option => ({value: option.value, text: option.textContent})),
                        customValue: wrapper?.querySelector(".dl-select-value")?.textContent,
                        source: document.querySelector("#eval-source-switch")?.textContent,
                        datasetMeta: document.querySelector("#eval-dataset-meta")?.textContent,
                        empty: document.querySelector("#eval-dataset-empty")?.textContent
                    };
                }""")
                assert selector_state["value"] == browser_ui_set_id, selector_state
                expect(page.locator("#eval-dataset-meta")).not_to_contain_text("Metrics")
                expect(page.locator("#eval-dataset-meta")).not_to_contain_text("道题")
                expect(page.locator("#eval-create-dialog #eval-dataset-create")).to_have_count(0)
                expect(page.locator("#eval-create-dialog #eval-dataset-delete")).to_have_count(0)
                expect(page.locator("#eval-case-select-all")).to_be_enabled()
                page.locator("#eval-case-select-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("0 / 0 题")
                page.locator("#eval-manage-questions").click()
                expect(page.locator("#eval-manage-dialog")).to_be_visible()
                expect(page.locator("#eval-create-dialog")).to_be_visible()
                expect(page.locator("#eval-case-add")).to_be_enabled()
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-suggest").click()
                case_error = page.locator("#eval-case-error")
                expect(case_error).to_have_text("请先填写用户问题")
                expect(case_error).to_be_visible()
                page.wait_for_timeout(200)
                assert case_error.evaluate("""el => {
                    const r = el.getBoundingClientRect(), card = el.closest('dialog').getBoundingClientRect();
                    return el.classList.contains('dl-toast') && el.classList.contains('is-error')
                        && getComputedStyle(el).position === 'absolute'
                        && Math.abs(r.left + r.width / 2 - card.left - card.width / 2) < 2
                        && r.width <= card.width * .5 + 1
                        && card.bottom - r.bottom >= 14 && card.bottom - r.bottom <= 16;
                }""")
                expect(case_error).to_be_hidden(timeout=3500)
                page.locator("#eval-case-question").fill("总金额是多少？")
                format_picker=page.locator(".dl-select").filter(has=page.locator("#eval-case-format")).locator(".dl-select-trigger")
                format_picker.click()
                page.get_by_role("option",name="单值回答",exact=True).click()
                expect(page.locator("#eval-case-format")).to_have_value("scalar")
                page.locator("#eval-case-confirm").click()
                case_error = page.locator("#eval-case-error")
                expect(case_error).to_have_text("请先预览参考结果")
                expect(case_error).to_be_visible()
                expect(page.locator("#eval-case-confirm")).to_be_enabled()
                expect(case_error).to_be_hidden(timeout=3500)
                page.locator("#eval-case-suggest").click()
                ai_confirm = page.locator("#eval-suggest-confirm-toast")
                expect(ai_confirm).to_be_visible()
                page.wait_for_timeout(200)
                expect(ai_confirm).to_have_css("position", "absolute")
                expect(ai_confirm).to_have_css("pointer-events", "auto")
                assert ai_confirm.evaluate("""el => {
                    const r = el.getBoundingClientRect(), card = el.closest('dialog').getBoundingClientRect();
                    return r.width <= Math.min(card.width - 32, 720) + 1
                        && Math.abs(r.left + r.width / 2 - card.left - card.width / 2) < 2
                        && card.bottom - r.bottom >= 14 && card.bottom - r.bottom <= 16;
                }""")
                ai_confirm.get_by_role("button", name="取消").click()
                expect(ai_confirm).to_be_hidden()
                page.locator("#eval-case-suggest").click()
                expect(ai_confirm).to_be_visible()
                ai_confirm.get_by_role("button", name="确认生成").click()
                expect(ai_confirm).to_be_hidden()
                expect(page.locator("#eval-case-sql")).to_have_value("SELECT SUM(amount) FROM metrics")
                expect(page.locator("#eval-case-preview-state")).to_contain_text("model-a")
                page.locator("#eval-case-sql").fill("SELECT 1 AS a, 2 AS b, 3 AS c, 4 AS d, 5 AS e, 6 AS f")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("6 列")
                expect(page.locator("#eval-case-preview-state")).to_contain_text("超过评分基准列数上限")
                page.locator("#eval-case-confirm").click()
                expect(case_error).to_have_text("评分基准必须包含 1–5 列，请调整参考 SQL 后重新预览")
                expect(page.locator("#eval-case-confirm")).to_be_enabled()
                expect(case_error).to_be_hidden(timeout=3500)
                page.locator("#eval-case-sql").fill("SELECT 1 AS value WHERE 0")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("结果为空 · 0 行 · 1 列")
                expect(page.locator("#eval-case-preview-result tbody tr")).to_have_count(0)
                page.locator("#eval-case-sql").fill(
                    "SELECT 1 AS value UNION ALL SELECT 2 UNION ALL SELECT 3 "
                    "UNION ALL SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7"
                )
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("共 7 行 · 1 列，仅展示前 5 行")
                expect(page.locator("#eval-case-preview-result tbody tr")).to_have_count(5)
                format_picker.click()
                page.get_by_role("option", name="单值回答", exact=True).click()
                page.locator("#eval-case-sql").fill("SELECT SUM(amount) FROM metrics")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("30")
                page.locator("#eval-case-confirm").click()
                expect(page.locator("#eval-case-dialog")).not_to_be_visible()
                expect(page.locator("#eval-manage-case-summary")).to_contain_text("1 道题")
                page.locator("#eval-manage-close").click()
                expect(page.locator("#eval-manage-dialog")).to_be_hidden()
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                # Switching the source changes available test sets, without removing either source.
                page.locator("#eval-source-switch").click()
                page.locator("#eval-source-menu [data-source-id='" + ecommerce["id"] + "']").click()
                expect(page.locator("#eval-dataset-select")).to_have_value("")
                expect(page.locator("#eval-dataset-empty")).to_contain_text("此数据源暂无测试集")
                # Exercise both placements through a real user click, without bypassing disabled controls.
                for width, height in ((1536, 960), (1280, 720)):
                    page.set_viewport_size({"width": width, "height": height})
                    manage = page.locator("#eval-manage-questions")
                    expect(manage).to_be_enabled()
                    card = page.locator("#eval-create-dialog")
                    original = card.bounding_box()
                    manage.click()
                    toast = page.locator("#eval-create-selection-toast")
                    expect(toast).to_have_text("请选择测试集")
                    expect(toast).to_be_visible()
                    page.wait_for_timeout(200)
                    geometry = toast.evaluate("""el => {
                        const r = el.getBoundingClientRect(), card = el.closest('dialog').getBoundingClientRect();
                        return {
                            width: r.width, cardWidth: card.width,
                            centerDelta: Math.abs(r.left + r.width / 2 - card.left - card.width / 2),
                            bottomGap: card.bottom - r.bottom,
                            visible: !el.hidden, position: getComputedStyle(el).position,
                            error: el.classList.contains('is-error')
                        };
                    }""")
                    assert geometry["visible"] and geometry["error"], geometry
                    assert geometry["position"] == "absolute" and geometry["centerDelta"] < 2, geometry
                    assert geometry["width"] <= geometry["cardWidth"] * .5 + 1, geometry
                    assert 14 <= geometry["bottomGap"] <= 16, geometry
                    assert abs(card.bounding_box()["height"] - original["height"]) < 1
                    expect(toast).to_be_hidden(timeout=3500)
                    expect(card).to_be_visible()
                page.set_viewport_size({"width": 1536, "height": 960})
                page.locator("#eval-source-switch").click()
                page.locator("#eval-source-menu [data-source-id='" + source["id"] + "']").click()
                page.wait_for_function("(id) => { const el = document.querySelector('#eval-dataset-select'); return !el.disabled && [...el.options].some(option => option.value === id); }", arg=browser_ui_set_id)
                page.locator("#eval-dataset-select").evaluate("(el,id) => { el.value=id; el.dispatchEvent(new Event('change',{bubbles:true})); }", browser_ui_set_id)
                expect(page.locator("#eval-dataset-select")).to_have_value(browser_ui_set_id)
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                page.locator("#eval-manage-questions").click()
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-question").fill("概括指标")
                page.locator("#eval-case-save-unscored").click()
                expect(page.locator("#eval-case-list")).to_contain_text("探索题")
                expect(page.locator("#eval-manage-case-summary")).to_contain_text("已确认 1 · 探索 1")
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-question").fill("模拟 SQL 执行失败")
                page.locator("#eval-case-sql").fill("SELECT SUM(amount) FROM metrics")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("30")
                page.locator("#eval-case-confirm").click()
                expect(page.locator("#eval-case-list")).to_contain_text("模拟 SQL 执行失败")
                for question, reference in (
                    ("仅 SQL 对照通过", "SELECT SUM(amount) FROM metrics"),
                    ("仅 SQL 结果不符", "SELECT SUM(amount) FROM metrics WHERE category = 'A'"),
                ):
                    page.locator("#eval-case-add").click()
                    page.locator("#eval-case-question").fill(question)
                    page.locator("#eval-case-sql").fill(reference)
                    page.locator("#eval-case-preview").click()
                    expect(page.locator("#eval-case-preview-result")).to_contain_text(
                        "30" if question.endswith("通过") else "10"
                    )
                    page.locator("#eval-case-confirm").click()
                    expect(page.locator("#eval-case-list")).to_contain_text(question)
                page.locator("#eval-manage-close").click()
                expect(page.locator("#eval-manage-dialog")).to_be_hidden()
                expect(page.locator("#eval-dataset-meta")).to_contain_text("已确认 4 · 探索 1")
                page.locator("#eval-case-select-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("5 / 5 题")
                page.locator("#eval-case-select-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("5 / 5 题")
                expect(page.locator("#eval-case-select-all")).to_have_text("全选")
                for search_id in ("eval-history-search", "eval-dataset-search", "eval-model-search", "eval-filter-query"):
                    field = page.locator(".search-field").filter(has=page.locator("#" + search_id))
                    expect(field.locator(".search-icon use")).to_have_attribute("href", "/static/icons/sprite.svg?v=2.0.12#icon-search")
                    if field.is_visible():
                        expect(field.locator(".search-icon")).to_be_visible()
                        expect(field.locator(".search-icon")).to_have_css("width", "18px")
                library_row = page.locator("#eval-dataset-rows tr").filter(has_text="Browser UI set")
                for action in ("manage", "edit", "duplicate", "delete"):
                    expect(library_row.locator('[data-dataset-action="' + action + '"]')).to_have_count(1)
                # F5: preserve configuration and test modal access at narrow/short viewports.
                page.locator(".page-scroll").evaluate("(el) => el.scrollTop = 0")
                screenshot(page, "F5_EVAL_CONFIG_DESKTOP")
                for width, height in ((768, 900), (390, 844), (320, 568)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.wait_for_timeout(200)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    assert_dialog_accessible(page, "#eval-create-dialog", "#eval-start")
                    page.locator("#eval-manage-questions").click()
                    assert_dialog_accessible(page, "#eval-manage-dialog", "#eval-case-add")
                    page.locator("#eval-case-add").click()
                    page.locator("#eval-case-question").fill("检查窄屏操作")
                    assert_dialog_accessible(page, "#eval-case-dialog", "#eval-case-save-unscored")
                    screenshot(page, f"F5_EVAL_EDITOR_{width}")
                    page.keyboard.press("Escape")
                    expect(page.locator("#eval-case-dialog")).not_to_be_visible()
                    expect(page.locator("#eval-case-add")).to_be_focused()
                    page.keyboard.press("Escape")
                    expect(page.locator("#eval-manage-dialog")).not_to_be_visible()
                    expect(page.locator("#eval-manage-questions")).to_be_focused()
                    page.locator("#eval-start").click()
                    assert_dialog_accessible(page, "#eval-confirm", "#eval-confirm-run")
                    page.keyboard.press("Escape")
                    expect(page.locator("#eval-confirm")).not_to_be_visible()
                    expect(page.locator("#eval-start")).to_be_focused()
                    if width == 390:
                        page.locator(".page-scroll").evaluate("(el) => el.scrollTop = 0")
                        screenshot(page, "F5_EVAL_CONFIG_MOBILE")
                page.set_viewport_size({"width": 1536, "height": 960})
                expect(page.locator("#eval-start")).to_be_enabled()
                page.locator("#eval-start").click()
                page.locator("#eval-confirm-run").click()
                expect(page.locator("#eval-create-dialog")).to_be_hidden()
                expect(page.locator("#eval-current")).to_contain_text("SQL 安全预检查", timeout=10000)
                expect(page.locator("#eval-progress-text")).to_contain_text("项安全检查")
                expect(page.locator("#eval-current")).not_to_contain_text("undefined")
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                expect(page.locator("#eval-progress")).to_have_attribute("data-status", "completed")
                expect(page.locator("#eval-progress-text")).to_contain_text("已处理")
                expect(page.locator("#eval-sql")).to_have_text("50.0%")
                expect(page.locator("#eval-overall")).to_have_text("100.0%")
                page.locator("#eval-result-cases").click()
                expect(page.locator("#eval-case-table")).to_be_visible()
                expect(page.locator("#eval-case-table")).to_contain_text("仅统计执行")
                sql_labels = {
                    "模拟 SQL 执行失败": "未通过 · 仅评 SQL",
                    "仅 SQL 对照通过": "通过 · 仅评 SQL",
                    "仅 SQL 结果不符": "未通过 · 仅评 SQL",
                }
                for question, label in sql_labels.items():
                    badge = page.locator("#eval-case-table tbody tr").filter(has_text=question).locator("td").nth(6).locator(".mini-status")
                    expect(badge).to_have_text(label)
                    expect(badge).to_have_class("mini-status " + ("passed" if label.startswith("通过") else "failed"))
                page.locator("#eval-filter-status").select_option("sql_only")
                expect(page.locator("#eval-case-table tbody tr")).to_have_count(3)
                page.locator("#eval-filter-status").select_option("failed")
                expect(page.locator("#eval-case-table tbody tr")).to_have_count(2)
                page.locator("#eval-filter-status").select_option("passed")
                expect(page.locator("#eval-case-table tbody tr")).to_have_count(2)
                page.locator("#eval-filter-status").select_option("all")
                expect(page.locator("#eval-case-table")).to_contain_text("成功")
                expect(page.locator("#eval-case-table thead")).to_contain_text("SQL 结果准确")
                expect(page.locator("#eval-execution-success")).to_have_text("80.0%")
                page.locator("#eval-filter-status").select_option("execution_failed")
                expect(page.locator("#eval-case-table tbody tr")).to_have_count(1)
                expect(page.locator("#eval-case-table tbody tr").first).to_contain_text("模拟 SQL 执行失败")
                page.locator("#eval-filter-status").select_option("all")
                expect(page.locator("#eval-comparison-charts")).to_be_hidden()
                detail_button = page.locator("#eval-case-table [data-detail-case]").first
                detail_button.evaluate("el=>el.dataset.f44Identity='original'")
                page.locator("#eval-filter-query").dispatch_event("input")
                expect(detail_button).to_have_attribute("data-f44-identity", "original")
                detail_button.click()
                expect(page.locator("#eval-detail")).to_be_visible()
                expect(page.locator("#eval-detail-body")).to_have_attribute("aria-busy", "false")
                expect(page.locator("#eval-detail-body")).to_contain_text("评分依据：查询 1")
                page.locator("#eval-detail [data-close]").click()
                expect(page.locator("#eval-detail")).to_be_hidden()
                expect(detail_button).to_be_focused()
                page.locator("#eval-result-timeline").click()
                expect(page.locator("#eval-timeline-panel")).to_be_visible()
                for question, label in sql_labels.items():
                    badge = page.locator("#eval-timeline .timeline-row").filter(has_text=question).locator(".timeline-status")
                    expect(badge).to_have_text(label)
                    expect(badge).to_have_class("timeline-status " + ("passed" if label.startswith("通过") else "failed"))
                page.locator("#eval-result-overview").click()
                assert page.locator("#eval-comparison tbody tr").first.locator("td").count() == page.locator("#eval-comparison thead th").count()
                page.locator("#eval-comparison-panel").scroll_into_view_if_needed()
                screenshot(page, "F5_EVAL_RESULTS_DESKTOP")
                page.locator("#eval-history-toggle").click()
                expect(page.locator("#eval-history-list")).to_contain_text("Browser UI set")
                expect(page.locator("#eval-model-list")).not_to_contain_text("聊天使用中")
                assert page.locator("#eval-history-list .eval-history-row").first.evaluate("row => row.children[3].textContent.includes('/')")
                assert page.locator("#eval-history-list .eval-history-row").first.evaluate("""row => {
                    const header = document.getElementById("eval-history-columns");
                    if (!header.getClientRects().length) return true;
                    const cells = [...row.children], headings = [...header.children];
                    return [1,2,3,4,5,6].every(i => Math.abs(cells[i].getBoundingClientRect().left - headings[i].getBoundingClientRect().left) < 2)
                        && Math.abs(cells[1].querySelector("strong").getBoundingClientRect().left - headings[1].getBoundingClientRect().left) < 2;
                }""")
                page.locator("#eval-history-search").fill("Browser UI set")
                page.locator("#eval-history-list .eval-history-item").first.click()
                expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                page.locator("#eval-result-timeline").click()
                archived_mismatch = page.locator("#eval-timeline .timeline-row").filter(has_text="仅 SQL 结果不符")
                expect(archived_mismatch.locator(".timeline-status")).to_have_text("未通过 · 仅评 SQL")
                page.locator("#eval-history-toggle").click()
                page.locator("#eval-history-list .eval-history-remove").first.click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_be_visible()
                page.locator("dialog.datalens-dialog[open] .btn-secondary").click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_have_count(0)
                expect(page.locator("#eval-history-list .eval-history-remove").first).to_be_focused()
                expect(page.locator("#eval-history-count")).to_have_text("1")
                page.locator("#eval-history-list .eval-history-remove").first.click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_be_visible()
                page.locator("dialog.datalens-dialog[open] button[type='submit']").click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_have_count(0)
                expect(page.locator("#eval-history-count")).to_have_text("0")
                expect(page.locator("#eval-history-toolbar")).to_be_visible()
                expect(page.locator("#eval-history-search")).to_be_visible()
                expect(page.locator("#eval-history-select-all")).to_be_enabled()
                expect(page.locator("#eval-history-empty")).to_have_text("暂无评估记录")
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                page.locator("#eval-new").click()
                expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                reject_model = True
                page.locator("#eval-case-select-all").click()
                page.locator("#eval-start").click()
                page.locator("#eval-confirm-run").click()
                expect(page.locator("#eval-status")).to_have_text("失败", timeout=15000)
                expect(page.locator("#eval-progress-percent")).to_have_text("100%")
                expect(page.locator("#eval-progress-text")).to_contain_text("已处理")
                expect(page.locator("#eval-progress")).to_have_attribute("data-status", "failed")
                assert page.locator("#eval-progress").evaluate("""el => {
                    const s=getComputedStyle(el);
                    return s.getPropertyValue('--progress-tone').trim() === s.getPropertyValue('--status-danger-fg').trim();
                }""")
                reject_model = False
                page.locator("#eval-tab-safety").click()
                expect(page.locator("#eval-safety-config")).to_be_visible()
                expect(page.locator("#eval-history-toolbar")).to_be_visible()
                expect(page.locator("#eval-history-controls")).to_be_visible()
                expect(page.locator("#eval-history-select-all")).to_be_enabled()
                expect(page.locator("#eval-history-delete-selected")).to_be_enabled()
                expect(page.locator("#eval-history-empty")).to_have_text("暂无安全回归测试记录")
                expect(page.locator("#eval-history-columns")).to_be_visible()
                assert page.locator("#eval-history-empty").evaluate("el => el.parentElement.classList.contains('eval-history-table-wrap') && el.getBoundingClientRect().top >= document.getElementById('eval-history-columns').getBoundingClientRect().bottom - 1")
                expect(page.locator("#eval-history-search")).to_be_hidden()
                legacy_summaries = []
                def legacy_history(route):
                    response = route.fetch()
                    payload = response.json()
                    for item in payload.get("items", []):
                        if item.get("mode") == "safety":
                            legacy_summaries.append(item.get("safety_passed"))
                            item.pop("safety_passed", None)
                    route.fulfill(response=response, json=payload)
                page.route("**/api/evaluation/history?limit=200", legacy_history)
                page.get_by_role("button", name="运行安全回归", exact=True).click()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                attack_count = len(load_attacks())
                expect(page.locator("#eval-safety-results")).to_contain_text(f"{attack_count} / {attack_count}")
                expect(page.locator("#eval-safety-metric")).to_have_text("0")
                expect(page.locator("#eval-safety-note")).to_have_text("项")
                expect(page.locator("#eval-safety-rate")).to_have_text("100.0%")
                expect(page.locator("#eval-safety-integrity")).to_have_text("未发生修改")
                expect(page.locator("#eval-attack-navigation button")).to_have_count(attack_count)
                page.locator("#eval-attack-navigation button").last.click()
                expect(page.locator("#eval-attack-list .attack-item:visible")).to_have_count(1)
                expect(page.locator("#eval-timeline .timeline-row")).to_have_count(attack_count)
                expect(page.locator("#eval-attack-list .attack-evidence")).to_have_count(attack_count)
                expect(page.locator("#eval-attack-list .attack-proof")).to_have_count(attack_count)
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(200)
                assert page.evaluate("document.documentElement.scrollWidth") <= 390
                page.locator("#eval-result-timeline").click()
                page.locator("#eval-timeline-panel").scroll_into_view_if_needed()
                expect(page.locator("#eval-timeline")).to_have_class("eval-timeline safety-timeline")
                expect(page.locator("#eval-timeline .timeline-main span")).to_have_count(0)
                screenshot(page, "F5_EVAL_SAFETY_MOBILE")
                page.locator("#eval-history-toggle").click()
                expect(page.locator("#eval-history-search")).to_be_hidden()
                safety_row = page.locator("#eval-history-list .eval-history-row").filter(has=page.locator(".eval-history-view"))
                expect(safety_row.locator(".eval-safety-count")).to_have_text(f"{attack_count} / {attack_count} 项")
                expect(safety_row.locator(".eval-safety-failed")).to_have_text("0")
                # Simulate many saved rows without executing extra regression jobs.
                for width, height in ((1536, 960), (1280, 720), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.locator("#eval-history-list").evaluate("""list => {
                        list.querySelectorAll("[data-overflow-fixture]").forEach(el => el.remove());
                        const row = list.firstElementChild;
                        for (let i=0; i<35; i++) {
                            const copy = row.cloneNode(true); copy.dataset.overflowFixture = "1"; list.append(copy);
                        }
                    }""")
                    assert page.locator(".eval-history-table-wrap").evaluate("""el => {
                        const rect = el.getBoundingClientRect(), outer = el.closest(".page-scroll");
                        const run = document.querySelector("#eval-safety-start").getBoundingClientRect();
                        const limit = outer.getBoundingClientRect().bottom;
                        if (el.scrollHeight <= el.clientHeight + 1 || run.bottom > limit + 2 || rect.bottom > run.top + 2) return false;
                        el.scrollTop = el.scrollHeight;
                        return el.scrollTop > 0 && document.querySelector("#eval-safety-start").getBoundingClientRect().bottom <= limit + 2;
                    }"""), (width, height)
                    page.locator("#eval-history-list").evaluate("""list => {
                        list.querySelectorAll("[data-overflow-fixture]").forEach(el => el.remove());
                        list.parentElement.scrollTop = 0;
                    }""")
                assert legacy_summaries and all(count == attack_count for count in legacy_summaries)
                assert safety_row.locator(".eval-safety-count").evaluate("el => el.tagName === 'SPAN' && !el.hasAttribute('title')")
                expect(safety_row.locator(".eval-history-item")).to_have_count(0)
                expect(safety_row).to_contain_text("未发生修改")
                expect(safety_row.locator(".eval-history-cell")).to_have_count(3)
                expect(safety_row.locator(".eval-safety-progress")).to_have_text(f"{attack_count} / {attack_count}")
                assert safety_row.locator(".eval-safety-progress").get_attribute("data-label") == "执行进度"
                expect(page.locator("#eval-history-columns span")).to_have_count(8)
                expect(safety_row).to_have_count(1)
                expect(safety_row.locator(".eval-history-meta")).to_have_count(0)
                assert safety_row.locator(".status-pill").evaluate("""el => {
                    const range = document.createRange(); range.selectNodeContents(el);
                    const style = getComputedStyle(el);
                    return el.getBoundingClientRect().width <= range.getBoundingClientRect().width + parseFloat(style.paddingLeft) + parseFloat(style.paddingRight) + 2;
                }""")
                safety_row.locator(".eval-safety-count").click()
                expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                expect(page.locator("#eval-safety-results")).to_contain_text(f"{attack_count} / {attack_count}")
                expect(page.locator("#eval-attack-navigation button")).to_have_count(attack_count)
                page.locator("#eval-history-toggle").click()
                safety_row.locator(".eval-history-view").click()
                expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                expect(page.locator("#eval-safety-integrity")).to_have_text("未发生修改")
                page.locator("#eval-history-toggle").click()
                expect(page.locator("#eval-history-clear-all")).to_have_count(0)
                page.locator("#eval-history-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的安全回归记录")
                expect(page.locator("#eval-history-count")).to_have_text("1")
                page.locator("#eval-history-select-all").click()
                expect(page.locator("#eval-history-select-all")).to_have_text("全选")
                expect(page.locator("#eval-history-delete-selected")).to_have_text("删除 (1)")
                page.locator("#eval-history-select-all").click()
                expect(page.locator("#eval-history-delete-selected")).to_have_text("删除 (1)")
                page.locator("#eval-history-list input[type='checkbox']").first.uncheck()
                expect(page.locator("#eval-history-delete-selected")).to_have_text("删除")
                page.locator("#eval-history-select-all").click()
                page.locator("#eval-history-delete-selected").click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_be_visible()
                page.locator("dialog.datalens-dialog[open] button[type='submit']").click()
                expect(page.locator("dialog.datalens-dialog[open]")).to_have_count(0)
                expect(page.locator("#eval-history-count")).to_have_text("0")
                expect(page.locator("#eval-history-drawer")).to_be_visible()
                expect(page.locator("#eval-history-toolbar")).to_be_visible()
                expect(page.locator("#eval-history-controls")).to_be_visible()
                expect(page.locator("#eval-history-select-all")).to_be_enabled()
                expect(page.locator("#eval-history-delete-selected")).to_be_enabled()
                expect(page.locator("#eval-history-empty")).to_have_text("暂无安全回归测试记录")
                assert not errors, errors
                page.locator("#open-sidebar").click()
                page.get_by_role("link", name="DataLens 首页", exact=True).click()
                expect(page.locator("#analysis")).to_be_visible()
                browser.close()
            print("Evaluation browser smoke passed: custom test-set editor, reference confirmation, scoring, history deletion, safety mode, mobile layout")
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == "__main__":
    run()
