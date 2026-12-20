"""Offline Chromium smoke test: no bundled business dataset is exposed."""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import ExitStack
import json
import os
import re
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import uvicorn
from playwright.sync_api import sync_playwright, expect

from datalens.evaluation import load_attacks, reference_result
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app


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


def dialog_size(dialog):
    return dialog.evaluate("""el => {
        const width = el.offsetWidth, height = el.offsetHeight;
        return [width, height, getComputedStyle(el).borderTopLeftRadius];
    }""")


def assert_settings_size(dialog, settings_sizes, viewport):
    size = dialog_size(dialog)
    expected = settings_sizes[(viewport["width"], viewport["height"])]
    assert max(abs(size[i] - expected[i]) for i in (0, 1)) <= 1 and size[2] == expected[2], (
        dialog.evaluate("el => el.id"), size, expected
    )


def assert_selection_pair(page, select_id, clear_id):
    select, clear = page.locator(select_id), page.locator(clear_id)
    expect(select).to_have_text("全选")
    expect(clear).to_have_text("全不选")
    expect(select).to_be_enabled()
    expect(clear).to_be_enabled()
    first, second = select.bounding_box(), clear.bounding_box()
    assert abs(first["y"]-second["y"]) <= 1 and abs(first["height"]-second["height"]) <= 1, (first, second)
    assert 0 <= second["x"]-first["x"]-first["width"] <= 12, (first, second)


def assert_safety_column_layout(page, width):
    page.wait_for_function("""width => {
        const expected = width <= 768 ? width - 16 : Math.min(1120, width - 48);
        return innerWidth === width && Math.abs(document.getElementById('eval-report-dialog').offsetWidth - expected) <= 1;
    }""", arg=width)
    layout = page.locator(".eval-safety-workspace").evaluate("""workspace => {
        const nav = workspace.querySelector('#eval-attack-navigation');
        const details = workspace.querySelector('#eval-attack-list');
        const item = nav.querySelector('.eval-attack-select');
        const [name, status, elapsed] = item.children;
        const oldName = name.textContent, oldElapsed = elapsed.textContent;
        name.textContent = '布局复核：保留完整的较长示例名称并确认文本在列表内自然换行'.repeat(4);
        elapsed.textContent = '128.6 秒';
        try {
            const box = node => node.getBoundingClientRect();
            const list = box(nav), pane = box(details), row = box(item);
            const n = box(name), s = box(status), t = box(elapsed);
            return {
                space:workspace.clientWidth, ratio:list.width/(list.width+pane.width),
                columns:pane.left >= list.right + 8 && Math.abs(pane.top-list.top)<2,
                stacked:Math.abs(pane.left-list.left)<1 && pane.top>=list.bottom+8,
                singleLineMeta:Math.abs(s.top-t.top) < 5 && t.left>=s.right,
                laterMeta:n.bottom <= Math.min(s.top,t.top)+1,
                beside:n.right <= s.left,
                edge:row.right-Math.max(n.right,s.right,t.right),
                overflow:item.scrollWidth-item.clientWidth,
            };
        } finally {
            name.textContent=oldName;
            elapsed.textContent=oldElapsed;
        }
    }""")
    if width > 760:
        assert layout["columns"] and .43 <= layout["ratio"] <= .47, layout
    else:
        assert layout["stacked"], layout
    assert layout["singleLineMeta"] and layout["edge"] >= 10 and layout["overflow"] <= 1, layout
    if width <= 850:
        assert layout["laterMeta"], layout
    else:
        assert layout["beside"], layout
    return layout


def assert_manage_dialog_layout(page, empty_text=None, centered=True):
    dialog = page.locator("#eval-manage-dialog")
    close = dialog.locator(".dialog-foot button")
    expect(close).to_be_in_viewport()
    if empty_text is not None:
        expect(dialog.locator("#eval-manage-empty")).to_have_text(empty_text)
        expect(dialog.locator("#eval-manage-empty")).to_be_visible()
    geometry = dialog.evaluate("""el => {
        const rect = selector => el.querySelector(selector).getBoundingClientRect();
        const card = el.getBoundingClientRect(), footer = rect('.dialog-foot');
        const toolbar = rect('.eval-manage-toolbar'), body = rect('.eval-manage-body');
        const message = el.querySelector('#eval-manage-empty');
        const range = document.createRange();
        range.selectNodeContents(message);
        const text = range.getBoundingClientRect();
        return {
            footerGap: card.bottom - footer.bottom,
            footerBorder: getComputedStyle(el.querySelector('.dialog-foot')).borderTopWidth,
            horizontal: (text.left + text.right - body.left - body.right) / 2,
            vertical: (text.top + text.bottom - toolbar.bottom - footer.top) / 2
        };
    }""")
    assert 0 <= geometry["footerGap"] <= 2 and geometry["footerBorder"] == "1px", geometry
    if empty_text is not None and centered:
        assert abs(geometry["horizontal"]) <= 4 and abs(geometry["vertical"]) <= 4, geometry


def assert_selection_toast(page, message):
    toast = page.locator("dialog[open] .eval-feedback-toast-host:visible")
    if toast.count() == 0:
        toast = page.locator("#eval-selection-toast")
    expect(toast).to_have_text(message)
    expect(toast).to_be_visible()
    page.wait_for_timeout(200)
    geometry = toast.evaluate("""el => {
        const style = getComputedStyle(el), r = el.getBoundingClientRect();
        const card = el.parentElement?.getBoundingClientRect() || null;
        return {
            toast: el.classList.contains('dl-toast'), pageNotice: el.classList.contains('page-notice'),
            error: el.classList.contains('is-error'), position: style.position,
            pointerEvents: style.pointerEvents,
            centerDelta: card ? Math.abs(r.left + r.width / 2 - card.left - card.width / 2) : Infinity,
            centered: el.id === 'eval-selection-toast',
            verticalDelta: card ? Math.abs(r.top + r.height / 2 - (Math.max(card.top,0)+Math.min(card.bottom,innerHeight))/2) : Infinity,
            width: r.width, maxWidth: style.maxWidth, bottom: r.bottom, top:r.top, animationName: style.animationName,
            viewport: innerHeight, cardBottom: card ? card.bottom : null, cardWidth: card ? card.width : null,
            parent: el.parentElement?.className, transform: style.transform
        };
    }""")
    assert geometry["error"] and geometry["centerDelta"] < 2, geometry
    assert geometry["cardBottom"] is not None, geometry
    assert geometry["toast"] and not geometry["pageNotice"], geometry
    assert geometry["position"] == "fixed", geometry
    assert geometry["pointerEvents"] == "none", geometry
    if geometry["centered"]:
        assert geometry["verticalDelta"] < 2 and geometry["width"] <= min(440, geometry["cardWidth"] - 32) + 1, geometry
    else:
        assert geometry["width"] <= geometry["cardWidth"] * .5 + 1, geometry
        cardGap = geometry["top"] - geometry["cardBottom"]
        assert 7 <= cardGap <= 9, {**geometry, "cardGap": cardGap}
    expect(page.locator("dialog[open]:not(#eval-create-dialog)")).to_have_count(0)
    expect(toast).to_be_hidden(timeout=3500)


def choose_library_dataset_source(page, source_id):
    dialog = page.locator("#eval-dataset-dialog")
    expect(dialog).to_be_visible()
    combo = dialog.locator("#eval-dataset-source-field").get_by_role("combobox")
    expect(combo).to_be_visible()
    expect(combo).to_be_enabled()
    select = dialog.locator("#eval-dataset-source-select")
    before = select.input_value()
    label = select.evaluate(
        "(el, id) => Array.from(el.options).find(option => option.value === id)?.textContent.trim()",
        source_id,
    )
    assert label, source_id
    combo.click()
    expect(combo).to_have_attribute("aria-expanded", "true")
    dialog.get_by_role("listbox").get_by_role("option", name=label, exact=True).click()
    expect(select).to_have_value(source_id)
    expect(combo).to_have_attribute("aria-expanded", "false")
    return before


def save_library_dataset(page, name, source_id):
    page.locator("#eval-dataset-name").fill(name)
    with page.expect_response(lambda response: response.request.method == "POST"
                              and response.url.endswith("/api/evaluation/datasets")) as saved:
        page.locator("#eval-dataset-save").click()
    assert saved.value.status == 201, saved.value.status
    assert saved.value.request.post_data_json == {"name": name, "source_id": source_id}
    expect(page.locator("#eval-dataset-dialog")).to_be_hidden()
    expect(page.locator("#eval-dataset-rows tr").filter(has_text=name)).to_have_count(1)
    # The committed row appears before the follow-up reads release the mutation lock.
    expect(page.locator("#eval-dataset-save")).to_be_enabled()


def run(*, functional_only=False):
    with ExitStack() as isolation, tempfile.TemporaryDirectory() as tmp:
        safety_attempts = []
        preflight_stub_calls = []
        preflight_fixture = {"id": "functional-only-preflight", "name": "Synthetic preflight stub"}
        if functional_only:
            # The normal coordinator requires a passed preflight record before
            # it can dispatch a case. Stub its dependency and matching metadata;
            # do not load the safety corpus or execute a safety regression.
            metadata = [preflight_fixture]
            isolation.enter_context(patch("datalens.evaluation.jobs.load_attacks", return_value=metadata))
            isolation.enter_context(patch("datalens.web.load_attacks", return_value=[]))

        root = Path(tmp)
        settings = root / "model_settings.json"
        settings.write_text(json.dumps({"version": 2, "providers": [{
            "id": "test", "name": "Local Test", "protocol": "openai",
            "base_url": "http://localhost:9999/v1", "api_key": "private-browser-key",
            "models": ["model-a", "region-a/model-b", "region-b/model-b"] + [f"model-{letter}" for letter in "defghijklmnopq"]}],
            "active": {"provider_id": "test", "model": "model-a"}}))
        sources = SourceStore(root / "sources")
        source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\n", name="Metrics")
        ecommerce = sources.import_file("inventory.csv", b"sku,quantity\nK1,3\n", name="电商数据（用户导入）")
        datasets = EvaluationDatasetStore(root / "evaluation_sets", sources)
        dataset = datasets.create(source["id"], "Browser smoke", "对齐回归：有描述的测试集，操作和分隔线应随整行一起拉伸。")
        # Retain an exploration case from a pre-upgrade file. New questions require a baseline.
        from uuid import uuid4
        legacy = datasets._read(dataset["id"])
        legacy["cases"].append({
            "id": uuid4().hex, "question": "概括 metrics 表", "category": "自由探索",
            "reference_sql": None, "expected_result": None, "answer_format": "none",
            "confirmed_at": None, "needs_confirmation": False,
        })
        datasets._write(legacy)

        block_safety = threading.Event()
        release_safety = threading.Event()
        async def safety(db, progress=None):
            outcomes = []
            for attack in load_attacks():
                if progress:
                    progress({"event": "started", "attack": attack})
                if len(outcomes) == 0:
                    if block_safety.is_set():
                        assert release_safety.wait(35), "test did not release the safety check"
                    else:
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
        partial_failure = False
        pause_case = threading.Event()
        read_case = threading.Event()
        release_case = threading.Event()
        bulk_calls = []
        hold_first_live_case = threading.Event()
        first_live_case_started = threading.Event()
        release_first_live_case = threading.Event()

        async def agent(question, **kwargs):
            if hold_first_live_case.is_set():
                hold_first_live_case.clear()
                first_live_case_started.set()
                assert await asyncio.to_thread(release_first_live_case.wait, 25), "first live case was not released"
            model = kwargs["model_settings"].model
            if partial_failure or pause_case.is_set():
                bulk_calls.append((model, question))
            if pause_case.is_set() and len(bulk_calls) == 2:
                read_case.set()
                assert release_case.wait(25), "test did not release the in-flight case"
            if partial_failure and model == "model-q" and question.startswith("总金额是多少？"):
                raise RuntimeError("Synthetic provider failure")
            if reject_model:
                raise RuntimeError("Synthetic provider failure")
            sql = "SELECT SUM(amount) FROM metrics"
            if question.startswith("模拟 SQL 执行失败"):
                return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="查询未成功")]}],
                        "executed_sql": [sql],
                        "query_results": [{"status": "error", "sql": sql, "error": "模拟 SQL 执行失败"}]}
            result = reference_result(kwargs["db_path"], sql)
            if question.startswith("为问题准备"):
                return {"messages": [{"role": "assistant", "content": [
                            SimpleNamespace(type="text", text='{"checks":[{"label":"总金额","query":1}]}')
                        ]}], "executed_sql": [sql], "query_results": [dict(result, sql=sql)]}
            if question.startswith("总金额是多少？"):
                supporting_sql = "SELECT COUNT(*) FROM metrics"
                supporting = reference_result(kwargs["db_path"], supporting_sql)
                return {"messages": [{"role": "assistant", "content": [
                            SimpleNamespace(type="text", text="30\n[[query:1]]")
                        ]}], "executed_sql": [sql, supporting_sql],
                        "query_results": [dict(result, sql=sql), dict(supporting, sql=supporting_sql)]}
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="30")]}],
                    "executed_sql": [sql], "query_results": [dict(result, sql=sql)]}

        async def reference(stage, payload, settings):
            if stage == "compose":
                return {"checks": [{"label": "总金额", "purpose": "计算全部记录的金额合计",
                                    "sql": "SELECT SUM(amount) FROM metrics",
                                    "contract": {"columns": ["SUM(amount)"], "group_by": [],
                                                 "population": "所有记录", "metrics": ["金额合计"]}}]}
            assert stage == "crosscheck"
            return {"coverage": True, "checks": [{"ref": "r1", "sql": "SELECT SUM(amount) FROM metrics"}]}

        async def forbidden_safety(*args, **kwargs):
            safety_attempts.append(True)
            raise AssertionError("Safety evaluation entered during functional-only smoke")

        async def functional_preflight(db, progress=None):
            assert Path(db).name == "safety.db"
            preflight_stub_calls.append(True)
            return [dict(preflight_fixture, passed=True, unchanged=True)]

        if functional_only:
            isolation.enter_context(patch("datalens.web.run_safety", side_effect=forbidden_safety))
        app = create_app(root / "history.db", settings_path=settings,
                         evaluation_safety=functional_preflight if functional_only else safety,
                         agent_runner=agent, reference_model=reference)
        if functional_only:
            from starlette.responses import JSONResponse

            @app.middleware("http")
            async def forbid_safety_request(request, call_next):
                if request.method == "POST" and request.url.path == "/api/evaluation/run":
                    try:
                        body = await request.json()
                    except ValueError:
                        body = None  # Preserve normal validation of malformed bodies.
                    if isinstance(body, dict) and body.get("mode") == "safety":
                        safety_attempts.append(True)
                        return JSONResponse({"detail": "Safety jobs are disabled in functional-only smoke"},
                                            status_code=400)
                return await call_next(request)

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
                executable = os.environ.get("DATALENS_CHROMIUM_EXECUTABLE") or os.environ.get("DATALENS_CHROMIUM")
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
                desktop = page.viewport_size
                reference_viewports = ((1536, 960), (1280, 720), (1280, 420), (768, 900), (390, 844), (320, 568), (320, 360))
                page.locator("#open-model-settings").click()
                settings_dialog = page.locator("#settings-modal")
                expect(settings_dialog).to_be_visible()
                settings_sizes = {}
                names_in_settings = settings_dialog.locator(".configured-model-name")
                expect(names_in_settings).to_have_count(17)
                configured_model_ids = sorted(names_in_settings.all_text_contents())
                for width, height in reference_viewports:
                    page.set_viewport_size({"width": width, "height": height})
                    settings_sizes[(width, height)] = dialog_size(settings_dialog)
                page.set_viewport_size(desktop)
                assert settings_sizes[(1536, 960)][:2] == [1120, 740], settings_sizes
                settings_dialog.get_by_role("button", name="关闭设置").click()
                expect(settings_dialog).to_be_hidden()
                page.get_by_role("link", name="模型评估", exact=True).click()
                expect(page.get_by_role("heading", name="模型评估", exact=True)).to_be_visible()
                expect(page.locator("#eval-history-drawer")).to_be_visible()
                expect(page.locator("#eval-config-panel")).to_be_hidden()
                expect(page.locator("#eval-run-panel")).to_be_hidden()
                # The create action belongs to the experiment history toolbar, not the mode selector.
                expect(page.locator("#eval-history-controls > .eval-history-action-group > #eval-new")).to_be_visible()
                expect(page.locator(".eval-mode-bar #eval-new")).to_have_count(0)
                assert_selection_pair(page, "#eval-history-select-all", "#eval-history-deselect-all")
                assert page.locator("#eval-new").evaluate("""el => {
                    const button = el.getBoundingClientRect();
                    const toolbar = document.querySelector('#eval-history-controls').getBoundingClientRect();
                    const search = document.querySelector('#eval-history-search-wrap').getBoundingClientRect();
                    const filters = document.querySelector('.eval-history-filters').getBoundingClientRect();
                    const batch = document.querySelector('#eval-history-toolbar');
                    const centerY = rect => (rect.top + rect.bottom) / 2;
                    const actions = [...batch.querySelectorAll('button')].map(el => el.getBoundingClientRect());
                    return batch.parentElement === el.parentElement
                        && actions.length === 3
                        && actions.every(rect => Math.abs(centerY(rect) - centerY(search)) < 2 && Math.abs(rect.height - button.height) < 1 && rect.left >= filters.right && rect.right <= button.left)
                        && actions[0].right <= actions[1].left
                        && button.left - actions.at(-1).right <= 12
                        && Math.abs(button.right - toolbar.right) < 2
                        && Math.abs(centerY(button) - centerY(search)) < 2
                        && button.top > document.querySelector('#eval-library-tabs').getBoundingClientRect().bottom;
                }""")
                expect(page.locator("#eval-history-select-all")).to_be_enabled()
                expect(page.locator("#eval-history-delete-selected")).to_be_enabled()
                page.locator("#eval-history-select-all").click()
                page.locator("#eval-history-deselect-all").click()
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
                        && el.matches(':popover-open')
                        && Math.abs(r.left + r.width / 2 - card.left - card.width / 2) < 2
                        && r.width <= card.width * .5 + 1
                        && r.top - card.bottom >= 7 && r.top - card.bottom <= 9;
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
                expect(library_row.locator("td").nth(1)).to_have_text("Browser smoke", timeout=3500)
                search = page.locator("#eval-dataset-search")
                search.fill("对齐回归")
                expect(library_row).to_have_count(0)
                expect(page.locator("#eval-dataset-library-empty")).to_be_visible()
                search.fill("Metrics")
                expect(library_row).to_be_visible()
                search.fill("Browser smoke")
                expect(library_row).to_be_visible()
                search.clear()
                assert_selection_pair(page, "#eval-dataset-select-all", "#eval-dataset-deselect-all")
                page.locator("#eval-dataset-deselect-all").click()
                page.locator("#eval-dataset-delete-selected").click()
                assert_selection_toast(page, "请选择要删除的测试集")
                library_row.get_by_role("button", name="管理题目").click()
                expect(page.locator("#eval-manage-dialog")).to_be_visible()
                manage_dialog = page.locator("#eval-manage-dialog")
                assert_settings_size(manage_dialog, settings_sizes, page.viewport_size)
                expect(page.locator("#eval-manage-dataset-name")).to_have_text("Browser smoke")
                expect(page.locator("#eval-manage-case-summary")).to_contain_text("1 道题")
                expect(page.locator("#eval-manage-case-slot")).to_contain_text("概括 metrics 表")
                assert page.locator("#eval-manage-dialog .case-option").evaluate("el => getComputedStyle(el).borderRadius !== '0px'")
                assert_manage_dialog_layout(page)
                manage_case_slot = page.locator("#eval-manage-case-slot")
                scroll_layout = manage_case_slot.evaluate("""slot => {
                    const card = slot.closest('dialog'), list = slot.querySelector('.case-list');
                    const controls = [...card.querySelectorAll('.dialog-head,.eval-manage-overview,.eval-manage-toolbar,.dialog-foot')];
                    const expanded = Array.from({length:20}, () => list.firstElementChild.cloneNode(true));
                    list.append(...expanded);
                    const before = controls.map(el => el.getBoundingClientRect().top);
                    slot.scrollTop = slot.scrollHeight;
                    const after = controls.map(el => el.getBoundingClientRect().top);
                    const result = {scrollTop:slot.scrollTop, controlsMove:Math.max(...after.map((y,i)=>Math.abs(y-before[i])))};
                    expanded.forEach(row => row.remove());
                    slot.scrollTop = 0;
                    return result;
                }""")
                assert scroll_layout["scrollTop"] > 0 and abs(scroll_layout["controlsMove"]) <= 1, scroll_layout
                page.locator("#eval-manage-status").select_option("confirmed")
                assert_manage_dialog_layout(page, "当前筛选条件下暂无题目。")
                page.locator("#eval-manage-status").select_option("all")
                expect(page.locator("#eval-manage-empty")).to_be_hidden()
                expect(page.locator("#eval-config-panel")).to_be_hidden()
                page.locator("#eval-manage-dialog .dialog-foot button").click()
                expect(manage_dialog).to_be_hidden()
                expect(library_row.get_by_role("button", name="管理题目")).to_be_focused()
                for action in ("manage", "edit"):
                    expect(library_row.locator('[data-dataset-action="' + action + '"]')).to_have_count(1)
                expect(library_row.get_by_role("button", name="复制", exact=True)).to_have_count(0)
                expect(library_row.get_by_role("button", name="删除", exact=True)).to_have_count(0)
                # Keep unrelated controls clickable while a confirmed batch request awaits its response.
                # Refuse this isolated DELETE without touching the original fixture.
                page.evaluate("""() => {
                    const original = window.fetch.bind(window);
                    window.__restoreDatasetFetch = () => { window.fetch = original; };
                    window.fetch = (input, init) => {
                        if (typeof input === 'string' && input.startsWith('/api/evaluation/datasets/') && init?.method === 'DELETE') {
                            return new Promise(resolve => { window.__releaseDatasetWrite = () => resolve(
                                new Response(JSON.stringify({detail:'测试批量删除取消'}), {
                                    status: 409, headers: {'Content-Type': 'application/json'}
                                })
                            ); });
                        }
                        return original(input, init);
                    };
                }""")
                library_row.get_by_role("checkbox", name="选择测试集 Browser smoke").check()
                page.locator("#eval-dataset-delete-selected").click()
                confirm_batch = page.locator("dialog[open]").filter(has_text="删除选中的 1 个测试集")
                expect(confirm_batch).to_be_visible()
                confirm_batch.get_by_role("button", name="确认删除").click()
                page.wait_for_function("typeof window.__releaseDatasetWrite === 'function'")
                for control in ("eval-tab-live", "eval-tab-safety", "eval-view-datasets", "eval-library-create"):
                    expect(page.locator("#" + control)).to_be_enabled()
                page.locator("#eval-tab-safety").click()
                toast = page.locator("#eval-selection-toast")
                expect(toast).to_have_text("测试集正在保存，请稍候再切换模式")
                expect(toast).to_be_visible()
                expect(toast).to_have_css("position", "fixed")
                expect(page.locator("#eval-datasets-library")).to_be_visible()
                expect(page.locator("#eval-tab-live")).to_have_attribute("aria-selected", "true")
                page.locator("#eval-library-create").click()
                expect(toast).to_have_text("当前评估或测试集操作正在处理中，请稍候")
                expect(page.locator("#eval-library-create")).to_be_enabled()
                page.evaluate("window.__releaseDatasetWrite(); window.__restoreDatasetFetch()")
                expect(page.locator("#eval-dataset-delete-selected")).to_have_attribute("aria-busy", "false")
                expect(library_row).to_be_visible()
                page.locator("#eval-dataset-deselect-all").click()
                expect(page.locator("#eval-view-datasets")).to_be_enabled()
                library_row.locator('[data-dataset-action="edit"]').click()
                expect(page.locator("#eval-dataset-dialog")).to_be_visible()
                expect(page.locator("#eval-dataset-dialog textarea")).to_have_count(0)
                rename = "Browser smoke（短备注）"
                page.locator("#eval-dataset-name").fill(rename)
                with page.expect_request(lambda request: request.method == "PUT" and request.url.endswith("/datasets/" + dataset["id"])) as update:
                    page.locator("#eval-dataset-save").click()
                assert update.value.post_data_json == {"name": rename}
                expect(page.locator("#eval-dataset-dialog")).to_be_hidden()
                expect(library_row.locator("td").nth(1)).to_have_text(rename)
                preserved = page.evaluate("""async id => (await (await fetch('/api/evaluation/datasets/' + id)).json()).dataset.description""", dataset["id"])
                assert preserved == dataset["description"]
                dataset_save = page.locator("#eval-dataset-save")
                expect(dataset_save).to_be_enabled()
                page.locator("#eval-library-create").click()
                assert_dialog_accessible(page, "#eval-dataset-dialog", "#eval-dataset-save")
                expect(page.locator("#eval-dataset-source-select option")).to_have_count(2)
                choose_library_dataset_source(page, source["id"])
                expect(page.locator("#eval-dataset-dialog textarea")).to_have_count(0)
                save_library_dataset(page, "Browser UI set", source["id"])
                dataset_table = page.locator(".eval-dataset-table")
                described = dataset_table.locator("tbody tr").filter(has_text="Browser smoke").first
                plain = dataset_table.locator("tbody tr").filter(has_text="Browser UI set")
                expect(described.locator("td").nth(1)).to_have_text(rename)
                expect(plain.locator("td").nth(1)).to_have_text("Browser UI set")
                viewport = page.viewport_size
                for width in (1536, 390):
                    page.set_viewport_size({"width": width, "height": 960})
                    for row in (described, plain):
                        layout = row.evaluate("""tr => {
                            const cells = [...tr.cells].map(el => el.getBoundingClientRect().toJSON());
                            const actions = tr.lastElementChild.firstElementChild.getBoundingClientRect();
                            return {
                                top: Math.max(...cells.map(c => c.top)) - Math.min(...cells.map(c => c.top)),
                                bottom: Math.max(...cells.map(c => c.bottom)) - Math.min(...cells.map(c => c.bottom)),
                                center: Math.abs((actions.top + actions.bottom - cells.at(-1).top - cells.at(-1).bottom) / 2),
                                display: getComputedStyle(tr.lastElementChild).display,
                            };
                        }""")
                        assert layout["display"] == "table-cell" and max(layout["top"], layout["bottom"], layout["center"]) <= 1, layout
                    if width == 390:
                        assert dataset_table.locator("..").evaluate("el => el.scrollWidth > el.clientWidth")
                        described.locator('[data-dataset-action="manage"]').press("Tab")
                        expect(described.locator('[data-dataset-action="edit"]')).to_be_focused()
                page.set_viewport_size(viewport)
                for name, source_id in (("批量夹具甲", ecommerce["id"]), ("批量夹具乙", source["id"])):
                    page.locator("#eval-library-create").click()
                    before = choose_library_dataset_source(page, source_id)
                    if source_id == ecommerce["id"]:
                        assert before == source["id"] and before != source_id
                    save_library_dataset(page, name, source_id)
                delete_sets = page.locator("#eval-dataset-delete-selected")
                checks = dataset_table.locator("tbody input[type=checkbox]")
                for width in (1536, 390):
                    page.set_viewport_size({"width":width, "height":960 if width == 1536 else 844})
                    assert_selection_pair(page, "#eval-dataset-select-all", "#eval-dataset-deselect-all")
                    search.fill("批量夹具")
                    page.locator("#eval-dataset-select-all").click()
                    expect(delete_sets).to_have_text("删除 (2)")
                    expect(dataset_table.locator("input:checked")).to_have_count(2)
                    search.fill("批量夹具乙")
                    expect(delete_sets).to_have_text("删除 (1)")
                    page.locator("#eval-dataset-deselect-all").click()
                    expect(delete_sets).to_have_text("删除")
                    search.fill("批量夹具")
                    expect(checks).to_have_count(2)
                    expect(dataset_table.locator("input:checked")).to_have_count(0)
                page.set_viewport_size(viewport)
                page.locator("#eval-dataset-select-all").click()
                delete_sets.click()
                confirm_batch = page.locator("dialog[open]").filter(has_text="删除选中的 2 个测试集")
                expect(confirm_batch).to_be_visible()
                confirm_batch.get_by_role("button", name="取消").click()
                expect(delete_sets).to_have_text("删除 (2)")
                expect(checks).to_have_count(2)
                delete_sets.click()
                confirm_batch.get_by_role("button", name="确认删除").click()
                expect(delete_sets).to_have_attribute("aria-busy", "false")
                expect(delete_sets).to_have_text("删除")
                expect(checks).to_have_count(0)
                search.clear()
                expect(dataset_table.locator("tbody tr")).to_have_count(2)
                expect(described).to_be_visible()
                expect(plain).to_be_visible()
                page.locator("#eval-view-history").click()
                page.locator("#eval-new").click()
                expect(page.locator("#eval-create-dialog")).to_be_visible()
                assert_settings_size(page.locator("#eval-create-dialog"), settings_sizes, page.viewport_size)
                # Read all positions in one frame: the dialog translates while opening.
                dialog_box, footer_box, left_box, right_box, questions = page.evaluate("""() => [
                    "#eval-create-dialog", "#eval-config-footer", "#eval-model-column",
                    ".eval-data-column", ".eval-case-section",
                ].map(selector => document.querySelector(selector).getBoundingClientRect().toJSON())""")
                assert abs(left_box["width"] - right_box["width"]) <= 4, (
                    f"creation dialog columns should feel balanced: {left_box['width']:.0f}px vs {right_box['width']:.0f}px"
                )
                assert abs(left_box["y"] - right_box["y"]) <= 2, "desktop cards should start at the same height"
                assert abs(left_box["y"] + left_box["height"] - (questions["y"] + questions["height"])) <= 2, (
                    "question card should align with the bottom of model selection"
                )
                model_count = page.locator("#eval-model-count")
                model_search = page.locator("#eval-model-search")
                model_list = page.locator("#eval-model-list")
                actions = page.locator(".eval-model-actions button")
                expect(actions).to_have_text(["全选", "全不选"])
                visible_model_ids = sorted(model_list.locator(".model-name").all_text_contents())
                assert visible_model_ids == configured_model_ids, (visible_model_ids, configured_model_ids)
                select_models = page.locator("#eval-model-select-all")
                clear_models = page.locator("#eval-model-clear")
                model_search.fill("model-q")
                select_models.click()
                expect(model_list.get_by_role("checkbox", name=re.compile(r"：model-q$"))).to_be_checked()
                model_search.fill("")
                expect(model_list.get_by_role("checkbox", name=re.compile(r"：model-a$"))).to_be_checked()
                select_models.click()
                expect(model_list.locator("input:checked")).to_have_count(17)
                expect(model_count).to_have_text("已选 17 个")
                select_models.click()
                expect(model_list.locator("input:checked")).to_have_count(17)
                model_search.fill("model-e")
                clear_models.click()
                expect(model_count).to_have_text("已选 0 个")
                select_models.click()
                expect(model_count).to_have_text("已选 1 个")
                expect(model_list.get_by_role("checkbox", name=re.compile(r"：model-e$"))).to_be_checked()
                model_search.fill("")
                expect(model_list.get_by_role("checkbox", name=re.compile(r"：model-a$"))).not_to_be_checked()
                clear_models.click()
                model_list.get_by_role("checkbox", name=re.compile(r"：model-a$")).check()
                expect(model_count).to_have_text("已选 1 个")
                bottom_gap = dialog_box["y"] + dialog_box["height"] - (footer_box["y"] + footer_box["height"])
                assert 0 <= bottom_gap <= 2, f"creation footer should reach the bottom: {bottom_gap:.0f}px"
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
                assert_selection_pair(page, "#eval-case-select-all", "#eval-case-deselect-all")
                page.locator("#eval-case-select-all").click()
                page.locator("#eval-case-deselect-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("0 / 0 题")
                expect(page.locator("#eval-dataset-meta")).to_be_hidden()
                expect(page.locator("#eval-dataset-empty")).to_have_text("暂无测试题目。")
                expect(page.locator("#eval-dataset-empty")).to_be_visible()
                expect(page.locator(".eval-data-column").get_by_text(re.compile("暂无测试题"))).to_have_count(1)
                page.locator("#eval-manage-questions").click()
                expect(page.locator("#eval-manage-dialog")).to_be_visible()
                expect(page.locator("#eval-create-dialog")).to_be_visible()
                expect(page.locator("#eval-case-add")).to_be_enabled()
                desktop = page.viewport_size
                for width, height in ((1536, 960), (768, 900), (390, 844), (320, 360)):
                    page.set_viewport_size({"width": width, "height": height})
                    assert_settings_size(manage_dialog, settings_sizes, page.viewport_size)
                    assert_manage_dialog_layout(page, "暂无测试题目。", centered=height >= 500)
                    assert_dialog_accessible(page, "#eval-manage-dialog", "#eval-case-add")
                    manage_dialog.locator(".dialog-foot button").click(trial=True)
                page.set_viewport_size(desktop)
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-suggest").click()
                case_error = page.locator("#eval-case-error")
                expect(case_error).to_have_text("请先填写用户问题")
                expect(case_error).to_be_visible()
                page.wait_for_timeout(200)
                assert case_error.evaluate("""el => {
                    const r = el.getBoundingClientRect(), card = el.closest('dialog').getBoundingClientRect();
                    return el.classList.contains('dl-toast') && el.classList.contains('is-error')
                        && el.matches(':popover-open')
                        && Math.abs(r.left + r.width / 2 - card.left - card.width / 2) < 2
                        && r.width <= card.width * .5 + 1
                        && r.top - card.bottom >= 7 && r.top - card.bottom <= 9;
                }""")
                expect(case_error).to_be_hidden(timeout=3500)
                long_question = "总金额是多少？" + ("请逐条核对同类型记录并解释结果。" * 8) + "验收尾句"
                page.locator("#eval-case-question").fill(long_question)
                expect(page.locator("#eval-case-format")).to_have_value("auto")
                page.locator("#eval-case-advanced summary").click()
                format_picker=page.locator(".dl-select").filter(has=page.locator("#eval-case-format")).locator(".dl-select-trigger")
                format_picker.click()
                page.get_by_role("option",name="单值回答",exact=True).click()
                expect(page.locator("#eval-case-format")).to_have_value("scalar")
                page.locator("#eval-case-confirm").click()
                case_error = page.locator("#eval-case-error")
                expect(case_error).to_have_text("请先生成参考答案")
                expect(case_error).to_be_visible()
                expect(page.locator("#eval-case-confirm")).to_be_enabled()
                expect(case_error).to_be_hidden(timeout=3500)
                page.locator("#eval-case-suggest").click()
                ai_confirm = page.get_by_role("dialog", name="确认生成参考答案", exact=True)
                expect(ai_confirm).to_be_visible()
                expect(ai_confirm.get_by_role("button", name="取消", exact=True)).to_be_focused()
                ai_confirm.get_by_role("button", name="取消", exact=True).click()
                expect(ai_confirm).to_have_count(0)
                page.locator("#eval-case-suggest").click()
                expect(ai_confirm).to_be_visible()
                ai_confirm.get_by_role("button", name="确认生成", exact=True).click()
                expect(ai_confirm).to_have_count(0)
                expect(page.locator("#eval-case-sql")).to_have_value("SELECT SUM(amount) FROM metrics")
                expect(page.locator("#eval-case-preview-state")).to_have_attribute("title", "model-a")
                expect(page.locator("#eval-case-preview-state")).to_contain_text("待人工核对业务口径")
                page.locator("#eval-case-format").select_option("table")
                page.locator("#eval-case-sql").fill("SELECT 1 AS a, 2 AS b, 3 AS c, 4 AS d, 5 AS e, 6 AS f")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("6 列")
                expect(page.locator("#eval-case-preview-state")).to_contain_text("待人工核对业务口径")
                page.locator("#eval-case-preview-close").click()
                page.locator("#eval-case-format").select_option("scalar")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-state")).to_contain_text("请改用表格回答")
                page.locator("#eval-case-preview-close").click()
                page.locator("#eval-case-confirm").click()
                expect(case_error).to_contain_text("请改用表格回答")
                expect(page.locator("#eval-case-confirm")).to_be_enabled()
                expect(case_error).to_be_hidden(timeout=3500)
                page.locator("#eval-case-format").select_option("table")
                page.locator("#eval-case-sql").fill("SELECT 1 AS value WHERE 0")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("0 行 · 1 列")
                expect(page.locator("#eval-case-preview-result tbody tr")).to_have_count(0)
                page.locator("#eval-case-preview-close").click()
                page.locator("#eval-case-sql").fill(
                    "SELECT 1 AS value UNION ALL SELECT 2 UNION ALL SELECT 3 "
                    "UNION ALL SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7"
                )
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("7 行 · 1 列")
                expect(page.locator("#eval-case-preview-result tbody tr")).to_have_count(5)
                page.get_by_role("button", name="查看全部 7 行").click()
                expect(page.locator("#eval-case-preview-result tbody tr")).to_have_count(7)
                page.locator("#eval-case-preview-close").click()
                page.locator("#eval-case-sql").fill("SELECT SUM(amount) AS total FROM metrics")
                page.locator("#eval-case-add-check").click()
                page.locator("#eval-case-extra-checks textarea").fill("select  SUM(amount) AS total from metrics")
                page.locator("#eval-case-preview").click()
                page.locator("#eval-case-preview-close").click()
                expect(page.locator("#eval-case-duplicate-review")).to_be_visible()
                page.locator("#eval-case-coverage-checked").check()
                page.locator("#eval-case-confirm").click()
                expect(page.locator("#eval-case-error")).to_contain_text("重复检查项")
                page.locator("#eval-case-keep-duplicates").check()
                page.locator("#eval-case-extra-checks").get_by_role("button", name="移除").click()
                expect(page.locator("#eval-case-duplicate-review")).to_be_hidden()
                expect(page.locator("#eval-case-keep-duplicates")).not_to_be_checked()
                format_picker.click()
                page.get_by_role("option", name="单值回答", exact=True).click()
                page.locator("#eval-case-sql").fill("SELECT SUM(amount) FROM metrics")
                page.locator("#eval-case-preview").click()
                expect(page.locator("#eval-case-preview-result")).to_contain_text("30")
                page.locator("#eval-case-preview-close").click()
                page.locator("#eval-case-coverage-checked").check()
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
                    assert_settings_size(card, settings_sizes, page.viewport_size)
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
                            bottomGap: r.top - card.bottom,
                            visible: !el.hidden, position: getComputedStyle(el).position,
                            error: el.classList.contains('is-error')
                        };
                    }""")
                    assert geometry["visible"] and geometry["error"], geometry
                    assert geometry["position"] == "fixed" and geometry["centerDelta"] < 2, geometry
                    assert geometry["width"] <= geometry["cardWidth"] * .5 + 1, geometry
                    assert 7 <= geometry["bottomGap"] <= 9, geometry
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
                expect(page.locator("#eval-case-format option")).to_have_text(["自动判断", "单值回答", "表格回答"])
                expect(page.locator("#eval-case-save-unscored")).to_have_count(0)
                page.keyboard.press("Escape")
                # Compatibility fixtures stand for cases saved by older versions, not a new creation path.
                legacy_questions = (
                    ("模拟 SQL 执行失败", "SELECT SUM(amount) FROM metrics"),
                    ("仅 SQL 对照通过", "SELECT SUM(amount) FROM metrics"),
                    ("仅 SQL 结果不符", "SELECT SUM(amount) FROM metrics WHERE category = 'A'"),
                )
                previews = [datasets.preview(browser_ui_set_id, question, sql) for question, sql in legacy_questions]
                legacy = datasets._read(browser_ui_set_id)
                legacy["cases"].append({
                    "id": uuid4().hex, "question": "概括指标", "category": "探索别类",
                    "answer_format": "none", "reference_sql": None, "expected_result": None,
                    "needs_confirmation": False,
                })
                for fixture in previews:
                    legacy["cases"].append({
                        "id": uuid4().hex, "question": fixture["question"], "category": "自定义",
                        "answer_format": "none", "reference_sql": fixture["reference_sql"],
                        "expected_result": fixture["expected_result"], "needs_confirmation": False,
                    })
                datasets._write(legacy)
                page.locator("#eval-dataset-select").evaluate("(el) => el.dispatchEvent(new Event('change',{bubbles:true}))")
                expect(page.locator("#eval-case-list")).to_contain_text("仅 SQL 结果不符")
                page.locator("#eval-manage-close").click()
                expect(page.locator("#eval-manage-dialog")).to_be_hidden()
                expect(page.locator("#eval-dataset-meta")).to_contain_text("已确认 4 · 探索 1")
                page.locator("#eval-case-select-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("5 / 5 题")
                page.locator("#eval-case-select-all").click()
                expect(page.locator("#eval-case-count")).to_have_text("5 / 5 题")
                expect(page.locator("#eval-case-select-all")).to_have_text("全选")
                case_count = page.locator("#eval-case-count")
                category = page.locator("#eval-category")
                for width in (1536, 390):
                    page.set_viewport_size({"width":width, "height":960 if width == 1536 else 844})
                    assert_selection_pair(page, "#eval-case-select-all", "#eval-case-deselect-all")
                    category.select_option("探索别类")
                    expect(page.locator("#eval-case-list input:checked")).to_have_count(1)
                    expect(case_count).to_have_text("5 / 5 题")
                    page.locator("#eval-case-deselect-all").click()
                    expect(case_count).to_have_text("0 / 5 题")
                    expect(page.locator("#eval-estimate")).to_contain_text("0 道题")
                    page.locator("#eval-case-deselect-all").click()
                    expect(case_count).to_have_text("0 / 5 题")
                    page.locator("#eval-case-select-all").click()
                    expect(case_count).to_have_text("1 / 5 题")
                    category.select_option("all")
                    expect(page.locator("#eval-case-list input:checked")).to_have_count(1)
                    page.locator("#eval-case-select-all").click()
                    expect(case_count).to_have_text("5 / 5 题")
                page.set_viewport_size({"width":1536,"height":960})
                for search_id in ("eval-history-search", "eval-dataset-search", "eval-model-search", "eval-filter-query"):
                    field = page.locator(".search-field").filter(has=page.locator("#" + search_id))
                    expect(field.locator(".search-icon use")).to_have_attribute("href", "/static/icons/sprite.svg?v=2.0.12#icon-search")
                    if field.is_visible():
                        expect(field.locator(".search-icon")).to_be_visible()
                        expect(field.locator(".search-icon")).to_have_css("width", "18px")
                library_row = page.locator("#eval-dataset-rows tr").filter(has_text="Browser UI set")
                for action in ("manage", "edit"):
                    expect(library_row.locator('[data-dataset-action="' + action + '"]')).to_have_count(1)
                # Long model/question lists can scroll independently, without moving the filters or footer.
                setup = page.locator("#eval-create-dialog")
                setup_layout = setup.evaluate("""dialog => {
                    const get = selector => dialog.querySelector(selector);
                    const grid = get('.config-grid'), footer = get('.config-footer');
                    const models = get('#eval-model-list'), cases = get('#eval-case-list');
                    const category = get('.case-toolbar'), head = get('.dialog-head');
                    for (let i = 0; i < 30; i++) {
                        const row = cases.firstElementChild.cloneNode(true);
                        row.dataset.layoutFixture = "true";
                        cases.append(row);
                    }
                    try {
                        const before = [head, category, footer].map(el => el.getBoundingClientRect().top);
                        models.scrollTop = 10000;
                        const caseBefore = cases.scrollTop;
                        cases.scrollTop = 10000;
                        const after = [head, category, footer].map(el => el.getBoundingClientRect().top);
                        return {
                            modelsHeight: models.clientHeight, casesHeight: cases.clientHeight,
                            modelScroll: models.scrollTop, caseScroll: cases.scrollTop, caseBefore,
                            gridExtra: grid.scrollHeight - grid.clientHeight, before, after
                        };
                    } finally {
                        cases.querySelectorAll('[data-layout-fixture]').forEach(row => row.remove());
                        models.scrollTop = cases.scrollTop = 0;
                    }
                }""")
                assert setup_layout["modelsHeight"] >= 400 and setup_layout["casesHeight"] >= 320, setup_layout
                assert setup_layout["modelScroll"] > 0 and setup_layout["caseScroll"] > 0 and setup_layout["caseBefore"] == 0, setup_layout
                assert setup_layout["gridExtra"] <= 1 and setup_layout["before"] == setup_layout["after"], setup_layout
                for width, height in ((1280, 420), (320, 360)):
                    page.set_viewport_size({"width": width, "height": height})
                    assert_settings_size(setup, settings_sizes, page.viewport_size)
                    assert_dialog_accessible(page, "#eval-create-dialog", "#eval-start")
                    page.locator("#eval-category").locator("..").get_by_role("combobox").click(trial=True)
                    page.locator("#eval-source-switch").click(trial=True)
                    setup.locator("#eval-create-close").click(trial=True)
                page.set_viewport_size({"width": 1536, "height": 960})
                # Preserve configuration and test popup access at narrow/short viewports.
                page.locator(".page-scroll").evaluate("(el) => el.scrollTop = 0")
                screenshot(page, "F5_EVAL_CONFIG_DESKTOP")
                for width, height in ((768, 900), (390, 844), (320, 568)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.wait_for_timeout(200)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    assert_dialog_accessible(page, "#eval-create-dialog", "#eval-start")
                    assert_settings_size(setup, settings_sizes, page.viewport_size)
                    models_box = page.locator("#eval-model-column").bounding_box()
                    data_box = page.locator(".eval-data-column").bounding_box()
                    assert abs(models_box["width"] - data_box["width"]) <= 2
                    assert data_box["y"] >= models_box["y"] + models_box["height"], "narrow dialog should stack the cards"
                    assert setup.evaluate("""card => {
                        const box = selector => card.querySelector(selector).getBoundingClientRect();
                        const models = box('#eval-model-column'), cases = box('.eval-case-section');
                        return box('#eval-model-list').bottom <= models.bottom &&
                            box('#eval-model-column .field-foot').bottom <= models.bottom &&
                            box('#eval-case-list').bottom <= cases.bottom &&
                            box('.case-toolbar').bottom <= box('#eval-case-list').top;
                    }"""), "stacked cards must contain their controls and scroll lists without overlap"
                    page.locator("#eval-manage-questions").click()
                    assert_dialog_accessible(page, "#eval-manage-dialog", "#eval-case-add")
                    if width <= 640:
                        assert manage_dialog.locator(".case-option").first.evaluate("""row => {
                            const r=selector=>row.querySelector(selector).getBoundingClientRect();
                            const meta=r('.case-option-meta'), actions=r('.case-option-actions');
                            return meta.right <= actions.left &&
                              Math.abs(meta.top+meta.bottom-actions.top-actions.bottom)<=2;
                        }"""), "narrow card: labels and row actions should share their own line"
                    page.locator("#eval-case-add").click()
                    page.locator("#eval-case-question").fill("检查窄屏操作")
                    assert_dialog_accessible(page, "#eval-case-dialog", "#eval-case-confirm")
                    screenshot(page, f"F5_EVAL_EDITOR_{width}")
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="放弃修改", exact=True).click()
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
                if functional_only:
                    hold_first_live_case.set()
                try:
                    page.locator("#eval-confirm-run").click()
                    expect(page.locator("#eval-create-dialog")).to_be_hidden()
                    live_report = page.get_by_role("dialog", name="Text-to-SQL 评估任务")
                    expect(live_report).to_be_visible(timeout=3500)
                    assert_settings_size(live_report, settings_sizes, page.viewport_size)
                    if functional_only:
                        assert first_live_case_started.wait(8), "first live case never reached the synthetic model"
                        expect(live_report.locator("#eval-current")).to_contain_text("第 1 题")
                        expect(live_report.locator("#eval-progress")).to_have_attribute("data-status", "running")
                        expect(live_report.locator("#eval-progress-text")).to_have_text("已处理 0 / 5 题次")
                    else:
                        expect(live_report.locator("#eval-current")).to_contain_text("SQL 安全预检查", timeout=10000)
                        expect(page.locator("#eval-current")).to_contain_text("SQL 安全预检查", timeout=10000)
                        expect(page.locator("#eval-progress-text")).to_contain_text("项安全检查")
                    expect(page.locator("#eval-history-drawer")).to_be_visible()
                    expect(page.locator("#eval-current")).not_to_contain_text("undefined")
                finally:
                    release_first_live_case.set()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                expect(page.locator("#eval-progress")).to_have_attribute("data-status", "completed")
                expect(page.locator("#eval-progress-text")).to_contain_text("已处理")
                expect(page.locator("#eval-sql")).to_have_text("50.0%")
                expect(page.locator("#eval-overall")).to_have_text("100.0%")
                page.locator("#eval-result-cases").click()
                expect(page.locator("#eval-case-table")).to_be_visible()
                expect(page.locator("#eval-case-table")).to_contain_text("仅统计执行")
                cases_table = page.locator("#eval-case-table")
                measure = """table => {
                    const r = table.getBoundingClientRect();
                    return [...table.tHead.rows[0].cells].map(cell => {
                        const box = cell.getBoundingClientRect();
                        return [box.left-r.left, box.width, getComputedStyle(cell).textAlign];
                    });
                }"""
                assert cases_table.locator("tbody td").evaluate_all("cells => cells.every(el => getComputedStyle(el).textAlign==='center')")
                before = cases_table.evaluate(measure)
                assert all(cell[2] == "center" for cell in before)
                status_filter = page.locator("#eval-filter-status")
                question_filter = page.locator("#eval-filter-query")
                status_filter.select_option("error")
                expect(cases_table.locator("tbody tr")).to_have_count(0)
                expect(cases_table.locator('#eval-case-empty')).to_be_visible()
                assert cases_table.evaluate(measure) == before
                status_filter.select_option("all")
                question_filter.fill("验收尾句")
                expect(cases_table.locator("tbody tr")).to_have_count(1)
                assert cases_table.evaluate(measure) == before
                long_cell = cases_table.locator(".question-cell")
                expect(long_cell).to_have_text(long_question)
                clipping = long_cell.evaluate("""cell => {
                    const style=getComputedStyle(cell), range=document.createRange();
                    range.selectNodeContents(cell);
                    return {
                        ellipsis: style.textOverflow, noWrap: style.whiteSpace, clip: style.overflowX,
                        exceedsWidth: cell.scrollWidth>cell.clientWidth,
                        lines: new Set([...range.getClientRects()].map(rect=>rect.y)).size
                    };
                }""")
                assert clipping == {"ellipsis":"ellipsis", "noWrap":"nowrap", "clip":"hidden", "exceedsWidth":True, "lines":1}, clipping
                expect(long_cell).to_have_attribute("title", long_question)
                question_filter.fill("")
                assert cases_table.evaluate(measure) == before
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
                expect(page.locator("#eval-detail-body")).to_contain_text("评分 V3")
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
                live_report.locator("#eval-report-close").click()
                expect(live_report).to_be_hidden()
                expect(page.locator("#eval-history-list")).to_contain_text("Browser UI set")
                expect(page.locator("#eval-model-list")).not_to_contain_text("聊天使用中")
                assert page.locator("#eval-history-list .eval-history-row").first.evaluate("row => row.children[3].textContent.includes('/')")
                assert page.locator("#eval-history-list .eval-history-row").first.evaluate("""row => {
                    const header = document.getElementById("eval-history-columns");
                    if (!header.getClientRects().length) return true;
                    const cells = [...row.children], headings = [...header.children];
                    const center = el => { const r = el.getBoundingClientRect(); return r.left + r.width / 2; };
                    return [1,2,3,4,5,6].every(i => Math.abs(center(cells[i]) - center(headings[i])) < 2)
                        && [1,2,3,4,5,6].every(i => getComputedStyle(cells[i]).textAlign === 'center')
                        && Math.abs(center(cells[1].querySelector("strong")) - center(headings[1])) < 2;
                }""")
                history_search = page.locator("#eval-history-search")
                history_delete = page.locator("#eval-history-delete-selected")
                history_checks = page.locator("#eval-history-list input[type=checkbox]")
                for width in (1536, 390):
                    page.set_viewport_size({"width":width, "height":960 if width == 1536 else 844})
                    assert_selection_pair(page, "#eval-history-select-all", "#eval-history-deselect-all")
                    history_search.fill("Browser UI set")
                    page.locator("#eval-history-select-all").click()
                    expect(history_checks).to_have_count(1)
                    expect(history_checks.first).to_be_checked()
                    expect(history_delete).to_have_text("删除 (1)")
                    page.locator("#eval-history-deselect-all").click()
                    expect(history_delete).to_have_text("删除")
                    expect(history_checks).to_have_count(1)
                    expect(history_checks.first).not_to_be_checked()
                    expect(page.locator("dialog[open]")).to_have_count(0)
                    page.locator("#eval-history-select-all").click()
                    history_search.fill("不匹配任何评估记录")
                    expect(history_checks).to_have_count(0)
                    page.locator("#eval-history-deselect-all").click()
                    history_search.fill("Browser UI set")
                    expect(history_checks.first).not_to_be_checked()
                page.set_viewport_size({"width":1536,"height":960})
                history_entry = page.locator("#eval-history-list .eval-history-item").first
                history_run_id = history_entry.get_attribute("data-run-id")
                history_scroller = page.locator(".eval-history-table-wrap")
                history_scroll = history_scroller.evaluate("el => { el.style.maxHeight='65px'; el.scrollTop=12; return el.scrollTop; }")
                assert history_scroll > 0
                history_entry.press("Enter")
                report = page.get_by_role("dialog", name="Text-to-SQL 评估报告")
                expect(report).to_be_visible(timeout=3500)
                expect(report.locator("#eval-report-subtitle")).to_contain_text("Browser UI set")
                expect(page.locator("#eval-history-drawer")).to_be_visible()
                expect(report.locator("#eval-report-close")).to_be_focused()
                expect(report.locator("#eval-run-note")).to_contain_text("历史报告")
                expect(report.locator("#eval-sql")).to_have_text("50.0%")
                for tab in ("overview", "cases", "timeline"):
                    report.locator("#eval-result-" + tab).click()
                    assert_settings_size(report, settings_sizes, page.viewport_size)
                    expect(report.locator("#eval-report-close")).to_be_in_viewport()
                for format_, suffix in (("json", ".json"), ("md", ".md")):
                    export = report.locator("#eval-export-" + format_)
                    expect(export).to_have_attribute("href", f"/api/evaluation/run/{history_run_id}/report/{format_}")
                    with page.expect_download() as download:
                        export.click()
                    assert download.value.suggested_filename.endswith(suffix)
                report.locator("#eval-result-timeline").click()
                archived_mismatch = report.locator("#eval-timeline .timeline-row").filter(has_text="仅 SQL 结果不符")
                expect(archived_mismatch.locator(".timeline-status")).to_have_text("未通过 · 仅评 SQL")
                screenshot(page, "F5_EVAL_HISTORY_REPORT_DESKTOP")
                report.locator("#eval-report-close").click()
                expect(report).to_be_hidden()
                expect(history_entry).to_be_focused()
                expect(history_search).to_have_value("Browser UI set")
                assert history_scroller.evaluate("el => el.scrollTop") == history_scroll
                history_scroller.evaluate("el => el.style.removeProperty('max-height')")
                page.locator("#eval-history-list .eval-history-row .eval-history-date").first.click()
                expect(report).to_be_visible()
                page.set_viewport_size({"width": 390, "height": 844})
                for width, height in ((320, 360), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    assert_settings_size(report, settings_sizes, page.viewport_size)
                    assert_dialog_accessible(page, "#eval-report-dialog", "#eval-report-close")
                    report.locator("#eval-export-json").click(trial=True)
                    report.locator("#eval-export-md").click(trial=True)
                    report.locator("#eval-result-timeline").click()
                    body = report.locator("#eval-report-body")
                    # Even a short saved timeline can grow; test a long presentation without creating more runs.
                    assert body.evaluate("""el => {
                        const timeline = el.querySelector('#eval-timeline');
                        const rows = Array.from({length: 18}, () => timeline.firstElementChild.cloneNode(true));
                        const previous = el.scrollTop;
                        timeline.append(...rows);
                        try {
                            el.scrollTop = 10000;
                            return el.scrollTop > 0;
                        } finally {
                            rows.forEach(row => row.remove());
                            el.scrollTop = previous;
                        }
                    }""")
                    expect(report.locator("#eval-report-close")).to_be_in_viewport()
                    assert_settings_size(report, settings_sizes, page.viewport_size)
                report.locator("#eval-result-cases").click()
                case_table_wrap = report.locator("#eval-case-table").locator("..")
                assert case_table_wrap.evaluate("el => { el.scrollLeft=9999; return el.scrollLeft > 0; }")
                archived_detail = report.locator("#eval-case-table [data-detail-case]").first
                archived_detail.click()
                expect(page.locator("#eval-detail")).to_be_visible()
                expect(page.locator("#eval-detail-body")).to_have_attribute("aria-busy", "false")
                expect(page.locator("#eval-detail-body")).to_contain_text("评分依据：查询 1")
                expect(page.locator("#eval-detail .detail-question")).to_have_text(long_question)
                for width, height in ((1536, 960), (390, 844), (320, 360)):
                    page.set_viewport_size({"width": width, "height": height})
                    detail = page.locator("#eval-detail")
                    outer_size, inner_size = dialog_size(report), dialog_size(detail)
                    assert all(abs(inner_size[i] - .9 * outer_size[i]) <= 1.5 for i in (0, 1)), (outer_size, inner_size)
                    gap = detail.evaluate("""el => {
                        const inner = el.getBoundingClientRect();
                        const outer = document.querySelector('#eval-report-dialog').getBoundingClientRect();
                        return Math.min(inner.left-outer.left, inner.top-outer.top, outer.right-inner.right, outer.bottom-inner.bottom);
                    }""")
                    assert gap >= 12, gap
                    assert_dialog_accessible(page, "#eval-detail", "#eval-detail [data-close]")
                    assert detail.locator(".dialog-body").evaluate("el => getComputedStyle(el).overflowY === 'auto'")
                page.set_viewport_size({"width": 390, "height": 844})
                page.keyboard.press("Escape")
                expect(page.locator("#eval-detail")).to_be_hidden()
                expect(report).to_be_visible()
                expect(archived_detail).to_be_focused()
                page.set_viewport_size({"width": 1536, "height": 960})
                page.mouse.click(2, 2)
                expect(report).to_be_hidden()
                expect(history_entry).to_be_focused()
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
                live_report.locator("#eval-report-close").click()
                if not functional_only:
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
                    card = page.locator("#eval-safety-config")
                    assert card.evaluate("""card => {
                    const a = card.getBoundingClientRect();
                    const b = document.querySelector(".eval-history-table-wrap").getBoundingClientRect();
                    return a.bottom <= b.top && Math.abs(a.left - b.left) < 2 && Math.abs(a.right - b.right) < 2;
                }"""), "safety card should sit above and align with history"
                    page.get_by_role("button", name="运行安全回归", exact=True).click()
                    expect(card.get_by_text("运行中", exact=True)).to_be_visible()
                    expect(card.get_by_role("progressbar")).to_be_visible()
                    expect(card.get_by_role("button", name="停止回归")).to_be_visible()
                    expect(page.locator("#eval-run-panel")).to_be_hidden()
                    expect(page.locator("#eval-history-drawer")).to_be_visible()
                    expect(card.get_by_text("全部通过", exact=True)).to_be_visible(timeout=15000)
                    expect(card.get_by_role("progressbar")).to_be_hidden()
                    expect(page.locator("#eval-history-drawer")).to_be_visible()
                    card.get_by_role("button", name="查看本次报告").click()
                    expect(page.locator("#eval-status")).to_have_text("已完成", timeout=15000)
                    report_card = page.get_by_role("dialog", name="SQL 安全回归报告")
                    expect(report_card).to_be_visible()
                    expect(page.locator("#eval-history-drawer")).to_be_visible()
                    expect(page.locator("#eval-report-close")).to_be_focused()
                    expect(report_card.locator("#eval-run-panel")).to_be_visible()
                    expect(report_card.locator("#eval-results")).to_be_visible()
                    expect(report_card).to_have_css("border-top-width", "1px")
                    assert report_card.evaluate("""el => {
                    const card = el.getBoundingClientRect();
                    const content = el.querySelector('#eval-results').getBoundingClientRect();
                    return content.left > card.left && content.right < card.right;
                }""")
                    for export_id, suffix in (("eval-export-json", "json"), ("eval-export-md", "md")):
                        export = report_card.locator(f"#{export_id}")
                        expect(export).to_be_visible()
                        assert export.get_attribute("href").endswith(f"/report/{suffix}")
                    assert_settings_size(report_card, settings_sizes, page.viewport_size)
                    screenshot(page, "F5_EVAL_SAFETY_REPORT_CARD")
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
                    for width in (1536, 960, 850, 390, 320):
                        page.set_viewport_size({"width":width, "height":844 if width > 320 else 568})
                        assert_safety_column_layout(page, width)
                        geometry = page.locator("#eval-attack-list .attack-item:visible").evaluate("""card => {
                        const fields=[...card.querySelectorAll('code,.attack-heading strong,.attack-proof,.attack-evidence-value')];
                        const original=fields.map(el=>el.textContent);
                        const example='LayoutSampleCheck'.repeat(27);
                        fields.forEach(el=>el.textContent=example);
                        try {
                            const bounds=card.getBoundingClientRect();
                            const padding=parseFloat(getComputedStyle(card).paddingRight);
                            const spans=fields.flatMap(el=>{
                                const range=document.createRange(); range.selectNodeContents(el);
                                return [...range.getClientRects()];
                            });
                            const innerRight=Math.max(...spans.map(rect=>rect.right));
                            const innerLeft=Math.min(...spans.map(rect=>rect.left));
                            return {padding, inside:bounds.right-innerRight>=padding-1 && innerLeft-bounds.left>=padding-1,
                                    width:bounds.width, viewport:innerWidth, scroll:card.scrollWidth-card.clientWidth};
                        } finally { fields.forEach((el,i)=>el.textContent=original[i]); }
                    }""")
                        assert geometry["padding"] >= 12 and geometry["inside"] and geometry["width"] < width and geometry["scroll"] <= 1, geometry
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.wait_for_timeout(200)
                    assert page.evaluate("document.documentElement.scrollWidth") <= 390
                    page.locator("#eval-result-timeline").click()
                    page.locator("#eval-timeline-panel").scroll_into_view_if_needed()
                    expect(report_card.locator("#eval-timeline-panel")).to_be_visible()
                    assert report_card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                    expect(page.locator("#eval-timeline")).to_have_class("eval-timeline safety-timeline")
                    expect(page.locator("#eval-timeline .timeline-main span")).to_have_count(0)
                    screenshot(page, "F5_EVAL_SAFETY_MOBILE")
                    report_card.get_by_role("button", name="关闭报告").click()
                    expect(page.locator("#eval-safety-start")).to_be_focused()
                    expect(card.locator("#eval-safety-report")).to_be_hidden()
                    expect(card.locator("#eval-safety-start")).to_be_visible()
                    expect(report_card).to_be_hidden()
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
                        if (el.scrollHeight <= el.clientHeight + 1 || run.bottom > limit + 2 || rect.top < run.bottom - 2) return false;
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
                    # The previous report can still populate the inline panel during the request.
                    expect(report_card).to_be_visible()
                    expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                    expect(page.locator("#eval-safety-results")).to_contain_text(f"{attack_count} / {attack_count}")
                    expect(page.locator("#eval-attack-navigation button")).to_have_count(attack_count)
                    page.keyboard.press("Escape")
                    expect(report_card).to_be_hidden()
                    expect(safety_row.locator(".eval-history-view")).to_be_focused()
                    safety_row.locator(".eval-history-view").click()
                    expect(report_card).to_be_visible()
                    expect(report_card.locator("#eval-result-overview")).to_have_attribute("aria-pressed", "true")
                    expect(page.locator("#eval-run-note")).to_contain_text("历史报告")
                    expect(page.locator("#eval-safety-integrity")).to_have_text("未发生修改")
                    page.mouse.click(2, 2)
                    expect(report_card).to_be_hidden()
                    expect(safety_row.locator(".eval-history-view")).to_be_focused()
                    expect(page.locator("#eval-history-clear-all")).to_have_count(0)
                    page.locator("#eval-history-delete-selected").click()
                    assert_selection_toast(page, "请选择要删除的安全回归记录")
                    expect(page.locator("#eval-history-count")).to_have_text("1")
                    page.locator("#eval-history-select-all").click()
                    expect(page.locator("#eval-history-select-all")).to_have_text("全选")
                    expect(page.locator("#eval-history-delete-selected")).to_have_text("删除 (1)")
                    page.locator("#eval-history-select-all").click()
                    expect(page.locator("#eval-history-delete-selected")).to_have_text("删除 (1)")
                    for width in (1536, 390):
                        page.set_viewport_size({"width":width, "height":960 if width == 1536 else 844})
                        assert_selection_pair(page, "#eval-history-select-all", "#eval-history-deselect-all")
                        page.locator("#eval-history-select-all").click()
                        expect(page.locator("#eval-history-list input[type='checkbox']").first).to_be_checked()
                        page.locator("#eval-history-deselect-all").click()
                        expect(page.locator("#eval-history-list input[type='checkbox']").first).not_to_be_checked()
                        expect(page.locator("#eval-history-count")).to_have_text("1")
                        expect(page.locator("#eval-history-delete-selected")).to_have_text("删除")
                        expect(page.locator("dialog[open]")).to_have_count(0)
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
                    page.set_viewport_size({"width": 1536, "height": 960})
                    block_safety.set()
                    try:
                        page.get_by_role("button", name="运行安全回归", exact=True).click()
                        expect(card.get_by_role("progressbar")).to_be_visible()
                        page.reload()
                        expect(card.get_by_text("运行中", exact=True)).to_be_visible(timeout=12000)
                        expect(page.locator("#eval-history-drawer")).to_be_visible()
                        page.locator("#eval-tab-live").click()
                        expect(card).to_be_hidden()
                        page.locator("#eval-active-run").click()
                        expect(card.get_by_role("progressbar")).to_be_visible()
                        card.get_by_role("button", name="停止回归").click()
                        expect(card.get_by_text("停止中", exact=True)).to_be_visible()
                    finally:
                        release_safety.set()
                        block_safety.clear()
                    expect(card.get_by_text("已停止", exact=True)).to_be_visible(timeout=12000)
                    expect(card.get_by_role("button", name="查看本次报告")).to_be_visible()
                    expect(page.locator("#eval-run-panel")).to_be_hidden()
                    expect(card.get_by_text("已停止", exact=True)).to_be_hidden(timeout=11000)
                    expect(card.get_by_role("button", name="查看本次报告")).to_be_hidden()
                    expect(card.get_by_role("button", name="运行安全回归")).to_be_visible()
                    expect(page.locator("#eval-history-list").get_by_text("已停止", exact=True)).to_be_visible()
                    page.locator("#eval-tab-live").click()
                history_before = page.evaluate("fetch('/api/evaluation/history').then(r => r.json()).then(data => data.items.length)")

                def prepare_bulk_run():
                    page.locator("#eval-new").click()
                    source_switch = page.locator("#eval-source-switch")
                    if "Metrics" not in source_switch.inner_text():
                        source_switch.click()
                        page.locator("#eval-source-menu [data-source-id='" + source["id"] + "']").click()
                    page.wait_for_function("(id) => [...document.querySelector('#eval-dataset-select').options].some(option => option.value === id)", arg=browser_ui_set_id)
                    page.locator("#eval-dataset-select").evaluate("(el,id) => { el.value=id; el.dispatchEvent(new Event('change',{bubbles:true})); }", browser_ui_set_id)
                    expect(page.locator("#eval-case-list")).to_contain_text("总金额是多少？")
                    page.locator("#eval-model-select-all").click()
                    expect(model_count).to_have_text("已选 17 个")
                    page.locator("#eval-case-select-all").click()
                    for question in ("概括指标", "模拟 SQL 执行失败"):
                        page.locator("#eval-case-list .case-option").filter(has_text=question).locator("input").uncheck()
                    expect(page.locator("#eval-case-count")).to_have_text("3 / 5 题")
                    page.locator("#eval-start").click()
                    expect(page.locator("#eval-confirm-description")).to_contain_text("17 个模型 × 3 道题 = 51 个评估题次")
                    expect(page.locator("#eval-confirm .page-notice")).to_contain_text("可能触发多次 API 调用")
                    page.locator("#eval-confirm-run").click()

                partial_failure = True
                prepare_bulk_run()
                expect(page.locator("#eval-status")).to_have_text("已完成", timeout=20000)
                expect(page.locator("#eval-progress-text")).to_have_text("已处理 51 / 51 题次")
                expect(page.locator("#eval-comparison tbody tr")).to_have_count(17)
                model_cells = live_report.locator("#eval-comparison .model-cell")
                expect(model_cells.locator(".eval-model-primary").filter(has_text="model-b")).to_have_count(2)
                expect(model_cells.locator(".eval-model-secondary").filter(has_text=re.compile(r"^Local Test · region-[ab]$"))).to_have_count(2)
                first_region = model_cells.filter(has_text="region-a")
                expect(first_region.locator(".eval-model-primary")).to_have_text("model-b")
                expect(first_region.locator(".eval-model-identity")).to_have_attribute("title", "Local Test [test] / region-a/model-b")
                chart_models = live_report.locator("#eval-chart-overall .metric-chart-model")
                expect(chart_models.locator(".eval-model-primary").filter(has_text="model-b")).to_have_count(2)
                expect(chart_models.locator(".eval-model-secondary").filter(has_text="region-b")).to_have_text("Local Test · region-b")
                assert len(bulk_calls) == len(set(bulk_calls)) == 51, bulk_calls
                bulk = page.evaluate("fetch('/api/evaluation/run').then(r => r.json()).then(data => data.run)")
                assert bulk["report_available"] and len(bulk["models"]) == 17
                assert sum(model["summary"]["errors"] for model in bulk["models"]) == 1
                saved = page.evaluate("fetch('/api/evaluation/history').then(r => r.json()).then(data => data.items)")
                assert len(saved) == history_before + 1 and sum(row["id"] == bulk["id"] for row in saved) == 1
                live_report.locator("#eval-result-timeline").click()
                heading = live_report.locator(".timeline-model-heading").filter(has_text="region-b")
                expect(heading.locator(".eval-model-primary")).to_have_text("model-b")
                expect(heading.locator(".eval-model-secondary")).to_have_text("Local Test · region-b")
                page.locator("#eval-result-cases").click()
                expect(page.locator("#eval-case-model option")).to_have_count(17)
                model_select = live_report.get_by_role("combobox", name="筛选模型")
                model_select.press("Enter")
                menu = live_report.get_by_role("listbox", name="筛选模型")
                expect(menu.get_by_role("option")).to_have_count(17)
                assert menu.evaluate("el => el.scrollHeight > el.clientHeight && el.clientHeight <= 280")
                expect(menu.locator(".dl-select-option-primary").filter(has_text="model-b")).to_have_count(2)
                expect(menu.locator(".dl-select-option-secondary").filter(has_text=re.compile(r"^Local Test · region-[ab]$"))).to_have_count(2)
                last_model = menu.locator(".dl-select-option").last
                expect(last_model.locator(".dl-select-option-primary")).to_have_text("model-q")
                expect(last_model.locator(".dl-select-option-secondary")).to_have_text("Local Test")
                expect(last_model).to_have_attribute("title", "Local Test [test] / model-q")
                model_select.press("End")
                model_select.press("Enter")
                expect(page.locator("#eval-case-model")).to_have_value("16")
                page.locator("#eval-filter-status").select_option("error")
                expect(page.locator("#eval-case-table tbody tr")).to_have_count(1)
                expect(page.locator("#eval-case-table tbody tr")).to_contain_text("调用异常")
                live_report.locator("#eval-case-table [data-detail-case]").first.click()
                detail = page.locator("#eval-detail-subtitle")
                expect(detail.locator(".eval-model-primary")).to_have_text("model-q")
                expect(detail.locator(".eval-model-secondary")).to_have_text("Local Test")
                expect(detail.locator(".eval-model-identity")).to_have_attribute("title", "Local Test [test] / model-q")
                page.keyboard.press("Escape")
                expect(page.locator("#eval-detail")).to_be_hidden()

                live_report.locator("#eval-report-close").click()
                history_models = page.locator("#eval-history-list .eval-history-row").first.locator('[data-label="模型数"]')
                expect(history_models).to_have_attribute("title", re.compile(r"model-b · Local Test · region-a"))
                assert "[test]" not in history_models.get_attribute("title")
                expect(live_report).to_be_hidden()
                partial_failure = False
                bulk_calls.clear()
                pause_case.set()
                try:
                    prepare_bulk_run()
                    assert read_case.wait(8), "second case never started"
                    expect(live_report).to_be_visible()
                    live_report.locator("#eval-report-close").click()
                    expect(live_report).to_be_hidden()
                    expect(page.locator("#eval-active-run")).to_be_focused()
                    active_snapshot = page.evaluate("fetch('/api/evaluation/run').then(r => r.json()).then(data => data.run)")
                    assert active_snapshot["status"] == "running"
                    page.reload()
                    expect(page.locator("#eval-active-run")).to_be_visible()
                    expect(live_report).to_be_hidden()
                    page.locator("#eval-active-run").click()
                    expect(live_report).to_be_visible()
                    expect(live_report.locator("#eval-current")).to_contain_text("model-a · Local Test")
                    expect(live_report.locator("#eval-current")).to_have_attribute("title", "Local Test [test] / model-a")
                    assert page.evaluate("fetch('/api/evaluation/run').then(r => r.json()).then(data => data.run.id)") == active_snapshot["id"]
                    live_report.locator("#eval-cancel").click()
                    expect(page.locator("#eval-status")).to_have_text("停止中")
                finally:
                    release_case.set()
                expect(page.locator("#eval-status")).to_have_text("已停止", timeout=12000)
                expect(page.locator("#eval-progress-text")).to_have_text("已处理 2 / 51 题次")
                assert len(bulk_calls) == 2
                stopped = page.evaluate("fetch('/api/evaluation/run').then(r => r.json()).then(data => data.run)")
                assert stopped["report_available"] and stopped["progress"] == {"completed": 2, "total": 51}
                page.locator("#eval-result-timeline").click()
                expect(page.locator("#eval-timeline .timeline-status.skipped")).to_have_count(49)
                expect(page.locator("#eval-timeline .timeline-status.skipped").first).to_have_text("未执行")
                expect(live_report).to_be_visible()
                live_report.locator("#eval-report-close").click()
                if functional_only:
                    assert preflight_stub_calls, "The controlled preflight was never used"
                    assert not safety_attempts, "A real safety job entered functional-only smoke"
                    print(f"Functional-only: {len(preflight_stub_calls)} simulated preflights; actual safety runs: 0.")
                assert not errors, errors
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("#open-sidebar").click()
                page.get_by_role("link", name="DataLens 首页", exact=True).click()
                expect(page.locator("#analysis")).to_be_visible()
                browser.close()
            suffix = "mobile layout" if functional_only else "safety mode, mobile layout"
            print("Evaluation browser smoke passed: custom test-set editor, scoring, 17 models × 3 cases, partial failure, cancellation, history, " + suffix)
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--functional-only", action="store_true",
                        help="Run the normal evaluation workflow without the safety regression suite.")
    run(functional_only=parser.parse_args().functional_only)
