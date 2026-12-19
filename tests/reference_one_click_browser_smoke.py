"""Windows Chrome check for one-click reference answers using synthetic data only."""
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

os.environ.update({"PYTHON_DOTENV_DISABLED": "1", "LLM_PROVIDER": "openai",
                   "OPENAI_MODEL": "fixture", "OPENAI_BASE_URL": "http://127.0.0.1:1/v1", "OPENAI_API_KEY": ""})

import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_reference_one_click import DRAFT, QUESTION, fixture_app


def replies(stage, payload):
    dates = {"columns":["first","last"],"group_by":[],"population":"按所写状态筛选的订单",
             "metrics":["first: 最早时间","last: 最晚时间"]}
    first = {"label": "已完成时间", "purpose": "已完成最早最晚","contract": dates,
             "sql": "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='placed'"}
    second = {"label": "已取消时间", "purpose": "已取消最早最晚","contract": dates,
              "sql": "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='cancelled'"}
    missing = {"label": "无时间记录", "purpose": "缺失时间记录数",
               "contract":{"columns":["missing"],"group_by":[],"population":"所有订单","metrics":["missing: 空日期行"]},
               "sql": "SELECT COUNT(*) AS missing FROM orders WHERE ordered_at IS NULL"}
    if stage == "compose":
        return {"checks": [first, second, missing]}
    sqls = {
        "已完成时间": "SELECT MAX(ordered_at) AS last, MIN(ordered_at) AS first FROM orders WHERE status='placed'",
        "已取消时间": "SELECT MAX(ordered_at) AS last, MIN(ordered_at) AS first FROM orders WHERE status='cancelled'",
        "无时间记录": "SELECT SUM(ordered_at IS NULL) AS missing FROM orders",
    }
    if "缺口样例" in payload["question"]:
        return {"coverage": False, "checks": [], "add": [], "uncovered": ["未核实缺失时间"]}
    assert stage == "crosscheck"
    return {"coverage": True, "checks":[{"ref":item["ref"],"sql":sqls[item["label"]]} for item in payload["checks"]],
            "add": [], "uncovered": []}


def exercise(browser, base, width, height, variant):
    page = browser.new_page(viewport={"width": max(width,390), "height": max(height,650)}, reduced_motion="reduce")
    page.set_default_timeout(9000)
    writes = []
    page.on("request", lambda req: writes.append(req.url.rsplit("/",1)[-1]) if req.method == "POST" else None)
    try:
        page.goto(base + "/evaluation")
        page.get_by_role("button", name="测试集", exact=True).click()
        page.locator("#eval-dataset-rows").get_by_role("button", name="管理题目", exact=True).click()
        page.locator("#eval-case-add").click()
        page.set_viewport_size({"width":width, "height":height})
        editor=page.locator("#eval-case-dialog")
        expect(editor).to_be_visible()
        expect(editor.locator("#eval-case-sql")).to_be_hidden()
        question = QUESTION + f"（{variant}，{width}）"
        editor.locator("#eval-case-question").fill(question)

        def generate():
            editor.locator("#eval-case-suggest").click()
            page.get_by_role("button", name="确认生成", exact=True).click()
        generate()
        state = editor.locator("#eval-case-preview-state")
        expect(page.locator("#eval-case-preview-dialog")).to_be_hidden()
        if variant == "缺口样例":
            expect(state).to_contain_text("未核实缺失时间")
            editor.locator("#eval-case-confirm").click()
            expect(editor).to_be_visible()
            expect(editor.locator("#eval-case-error")).to_contain_text("不能保存")
            assert writes.count("suggest-sql") == 1 and "confirm" not in writes and "preview" not in writes
        else:
            expect(state).to_contain_text("复算一致")
            expect(state).to_contain_text("待人工核对业务口径")
            review = editor.locator("#eval-case-coverage-checked")
            expect(review).not_to_be_checked()
            if variant == "修改题意":
                editor.locator("#eval-case-question").fill(question + "，另算找不到客户的记录")
                editor.locator("#eval-case-confirm").click()
                expect(editor).to_be_visible()
                expect(editor.locator("#eval-case-error")).to_contain_text("重新生成")
                editor.locator("#eval-case-advanced summary").click()
                editor.locator("#eval-case-check-label").fill("只改名称")
                editor.locator("#eval-case-confirm").click()
                expect(editor.locator("#eval-case-preview-state")).to_contain_text("问题已修改")
                assert "confirm" not in writes and "preview" not in writes
                print(f"{width}×{height}: {variant} OK",flush=True)
                return
            if variant == "可选查看":
                button = editor.locator("#eval-case-preview")
                button.click()
                preview = page.locator("#eval-case-preview-dialog")
                expect(preview.get_by_role("heading",name="已完成时间",exact=True)).to_be_visible()
                expect(preview.get_by_role("heading",name="已取消时间",exact=True)).to_be_visible()
                assert preview.get_by_role("columnheader",name="first").count() == 2
                expect(preview.locator("pre")).to_have_count(0)
                page.keyboard.press("Escape")
                expect(preview).to_be_hidden()
                expect(button).to_be_focused()
            editor.locator("#eval-case-confirm").click()
            expect(editor.locator("#eval-case-error")).to_contain_text("覆盖整道题")
            assert "confirm" not in writes
            review.check()
            editor.locator("#eval-case-confirm").click()
            expect(editor).to_be_hidden()
            expect(page.locator("#eval-case-list").get_by_text(question,exact=True)).to_be_visible()
            assert writes.count("confirm") == writes.count("suggest-sql") == 1 and "preview" not in writes
        print(f"{width}×{height}: {variant} OK",flush=True)
    finally:
        page.close()


def exercise_saved_and_manual(browser, base, dataset):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page.set_default_timeout(7000)
    el = page.locator
    calls = []
    page.on("request", lambda req: calls.append(req.method) if "/cases/" in req.url else None)
    page.goto(base + "/evaluation")
    page.get_by_role("button", name="测试集", exact=True).click()
    el("#eval-dataset-rows").get_by_role("button", name="管理题目", exact=True).click()
    dialog = el("#eval-case-dialog")
    preview = el("#eval-case-preview-dialog")
    saved = el("[data-case-edit]").first
    saved.click()
    expect(el("#eval-case-preview-state")).to_contain_text("已确认")
    el("#eval-case-preview").click()
    expect(preview).to_contain_text("缺失时间记录数")
    el("#eval-case-preview-close").click()
    el("#eval-case-advanced summary").click()
    el("#eval-case-category").fill("日期")
    el("#eval-case-confirm").click()
    expect(dialog).to_be_hidden()
    assert calls == ["PUT"], calls

    el("#eval-case-add").click()
    el("#eval-case-question").fill("统计全部订单")
    el("#eval-case-advanced summary").click()
    el("#eval-case-sql").fill("SELECT COUNT(*) AS n FROM orders")
    el("#eval-case-confirm").click()
    expect(preview).to_be_visible()
    expect(preview.locator(".reference-value strong")).to_have_text("5")
    el("#eval-case-preview-close").click()
    assert calls == ["PUT", "POST"]
    from datalens.evaluation import datasets
    ttl = datasets.PREVIEW_TTL_SECONDS
    try:
        datasets.PREVIEW_TTL_SECONDS = -1
        el("#eval-case-coverage-checked").check()
        el("#eval-case-confirm").click()
        expect(el("#eval-case-preview-state")).to_contain_text("过期")
    finally:
        datasets.PREVIEW_TTL_SECONDS = ttl
    el("#eval-case-preview").click()
    expect(preview).to_be_visible()
    el("#eval-case-preview-close").click()
    expect(el("#eval-case-coverage-checked")).not_to_be_checked()
    el("#eval-case-coverage-checked").check()
    el("#eval-case-confirm").click()
    expect(dialog).to_be_hidden()
    data = page.request.get(base + "/api/evaluation/datasets/" + dataset).json()["dataset"]
    assert data["cases"][-1]["answer_format"] == "scalar"

    el("#eval-case-add").click()
    el("#eval-case-question").fill("统计订单表各字段的缺失数量和缺失率")
    el("#eval-case-suggest").click()
    page.get_by_role("button", name="确认生成", exact=True).click()
    expect(el("#eval-case-preview-state")).to_contain_text("未调用模型")
    expect(el("#eval-case-outline")).to_contain_text("订单字段缺失统计")
    el(".case-outline-row").click()
    expect(preview.locator("tbody tr")).to_have_count(2)
    expect(preview.locator("tbody tr").first).to_have_text("ordered_at10.2")
    el("#eval-case-preview-close").click()
    expect(el(".case-outline-row")).to_be_focused()
    el("#eval-case-confirm").click()
    expect(dialog).to_be_hidden()
    el("[data-case-edit]").last.click()
    el("#eval-case-question").fill(QUESTION)
    el("#eval-case-suggest").click()
    with page.expect_request("**/cases/suggest-sql") as req:
        page.get_by_role("button", name="确认生成", exact=True).click()
    assert req.value.post_data_json["checks"] == []
    expect(el(".case-outline-row")).to_have_count(3)
    page.keyboard.press("Escape")
    page.get_by_role("button", name="放弃修改", exact=True).click()
    expect(dialog).to_be_hidden()

    el("#eval-case-add").click()
    el("#eval-case-question").fill("多项结果核对")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="继续编辑", exact=True).click()
    expect(el("#eval-case-question")).to_have_value("多项结果核对")
    el("#eval-case-advanced summary").click()
    el("#eval-case-sql").fill("SELECT 9007199254740993 AS 编号")
    for i in range(1, 12):
        el("#eval-case-add-check").click()
        row = el("#eval-case-extra-checks .case-reference-check").last
        row.locator("input").fill("明细 " + str(i))
        row.locator("textarea").fill(
            "WITH RECURSIVE nums(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM nums WHERE n<100) SELECT n FROM nums"
            if i == 11 else f"SELECT {i} AS n"
        )
    el("#eval-case-preview").click()
    expect(preview.locator(".reference-entry")).to_have_count(12)
    expect(preview.locator(".reference-value strong")).to_have_text("9007199254740993")
    for width, height in [(1440, 900), (390, 650), (320, 360)]:
        page.set_viewport_size({"width": width, "height": height})
        preview.locator(".reference-entry").last.click()
        expect(preview.locator("h3")).to_have_text("明细 11")
        preview.get_by_role("button", name="查看全部 100 行").click()
        expect(preview.locator("tbody tr")).to_have_count(100)
        expect(preview.locator("tbody tr").last).to_have_text("100")
        preview.locator(".reference-sql summary").click()
        expect(preview.locator("pre")).to_contain_text("WITH RECURSIVE")
        assert preview.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if width < 680:
            preview.get_by_role("button", name="返回目录").click()
            expect(preview.locator(".reference-entry").last).to_be_focused()
        else:
            el("#eval-case-preview-close").click()
            el("#eval-case-preview").click()
    page.close()
    print("Saved view, metadata edits, expired manual preview, 12 checks and 100 rows OK", flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="datalens-one-click-browser-") as temp:
        app, dataset, _ = fixture_app(Path(temp), replies)
        with socket.socket() as soc:
            soc.bind(("127.0.0.1",0))
            port=soc.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="warning"))
        thread=threading.Thread(target=server.run,daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(.05)
            assert server.started
            base=f"http://127.0.0.1:{port}"
            with sync_playwright() as pw:
                chrome=os.environ.get("DATALENS_CHROMIUM")
                browser=pw.chromium.launch(headless=True,**({"executable_path":chrome} if chrome else {}))
                exercise(browser,base,1440,900,"直接保存")
                exercise(browser,base,390,650,"可选查看")
                exercise(browser,base,320,360,"缺口样例")
                exercise(browser,base,390,650,"修改题意")
                exercise_saved_and_manual(browser, base, dataset)
                page = browser.new_page(viewport={"width":390, "height":650}, reduced_motion="reduce")
                page.goto(base + "/evaluation")
                page.get_by_role("button", name="测试集", exact=True).click()
                page.locator("#eval-dataset-rows").get_by_role("button", name="管理题目", exact=True).click()
                page.locator("#eval-case-add").click()
                page.locator("#eval-case-question").fill("统计 orders 表所有订单条数，包括未填写日期的订单")
                page.locator("#eval-case-advanced summary").click()
                page.locator("#eval-case-sql").fill("SELECT COUNT(ordered_at) AS n FROM orders")
                page.locator("#eval-case-preview").click()
                page.locator("#eval-case-preview-close").click()
                expect(page.locator("#eval-case-preview-state")).to_contain_text("业务口径存在冲突")
                expect(page.locator("#eval-case-confirm")).to_be_disabled()
                expect(page.locator("#eval-case-coverage-review")).to_be_hidden()
                page.locator("#eval-case-sql").fill("SELECT COUNT(*) AS n FROM orders")
                page.locator("#eval-case-preview").click()
                page.locator("#eval-case-preview-close").click()
                expect(page.locator("#eval-case-preview-state")).to_contain_text("业务口径已核对")
                page.locator("#eval-case-confirm").click()
                expect(page.locator("#eval-case-dialog")).to_be_hidden()
                page.close()
                print("Definite business conflict blocked; corrected entity count confirmed", flush=True)
                browser.close()
        finally:
            server.should_exit=True
            thread.join(timeout=5)


if __name__=="__main__":
    main()
