"""4B browser regression for dataset commits, compact tables and initialization.

This is a standalone smoke test for the 4C gate, not a true-model test.
DATALENS_CHROMIUM selects installed Chrome; --evidence-dir keeps synthetic evidence.
"""
import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import urlparse

os.environ.update(PYTHON_DOTENV_DISABLED="1", LLM_PROVIDER="openai",
                  OPENAI_MODEL="fixture", OPENAI_BASE_URL="http://127.0.0.1:1/v1", OPENAI_API_KEY="")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import uvicorn
from playwright.async_api import async_playwright, expect
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app

VIEWPORTS = [(1440, 900), (390, 650), (320, 360)]
DATASETS = "/api/evaluation/datasets"
attempts = []


async def no_model(*_args, **_kw):
    attempts.append("unexpected")
    raise AssertionError("This test must not call any model")


@contextmanager
def fixture(root, extra_rows=False):
    root.mkdir()
    sources = SourceStore(root / "sources")
    a = sources.import_file("sample.csv", b"item,amount\nA,1\nB,2\n", name="Fixture A")
    b = sources.import_file("other.csv", b"item,amount\nC,3\n", name="Fixture B")
    store = EvaluationDatasetStore(root / "evaluation_sets", sources)
    row = store.create(a["id"], "Initial fixture")
    other = store.create(b["id"], "Other source fixture")
    if extra_rows:
        for i in range(4):
            store.create(a["id"], f"Extra narrow layout fixture {i+1}")
    app = create_app(root / "history.db", agent_runner=no_model, reference_model=no_model)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    assert port != 8010
    sock.listen()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", timeout_graceful_shutdown=4))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    worker.start()
    try:
        for _ in range(120):
            if server.started:
                break
            time.sleep(.04)
        assert server.started
        yield "http://127.0.0.1:" + str(port), store, a["id"], b["id"], row["id"], other["id"]
    finally:
        server.should_exit = True
        worker.join(12)
        sock.close()
        assert not worker.is_alive()


async def shot(page, path, suffix):
    p = path / (suffix + ".png")
    await page.screenshot(path=str(p), timeout=6500)
    return p.name


async def layout_state(page):
    return await page.locator("#eval-datasets-library .table-scroll").evaluate("""n=>{
        const r=n.getBoundingClientRect(), t=n.querySelector('table'), b=t.getBoundingClientRect();
        const first=t.tBodies[0].rows[0].getBoundingClientRect();
        const root=document.documentElement;
        return {viewport:[innerWidth,innerHeight],bounds:[r.left,r.top,r.width,r.height],
            content:[b.width,b.height],visibleFirst:first.bottom<=Math.min(r.bottom,innerHeight)+1,
            scroll:[n.scrollLeft,n.scrollTop],rootOverflow:[root.scrollWidth-innerWidth,root.scrollHeight-innerHeight]};
    }""")


async def init_library(page, base):
    # Wait for the document request and the app's initial history acknowledgement.
    async with page.expect_response(lambda r: urlparse(r.url).path == "/api/evaluation/history"):
        await page.goto(base + "/evaluation")
    await expect(page.locator("#eval-view-history")).to_have_attribute("aria-pressed", "true")
    await page.wait_for_function("document.querySelectorAll('#eval-dataset-select option').length > 1")
    await page.locator("#eval-view-datasets").click()
    await expect(page.locator("#eval-dataset-search")).to_be_visible()
    await expect(page.locator("#eval-dataset-rows tr").first).to_be_visible()


async def set_source(page, selector, sid):
    await page.locator(selector).evaluate("""(el,id)=>{
        el.value=id; el.dispatchEvent(new Event('change',{bubbles:true}));
    }""", sid)


async def form(page, name, source=None, create=True):
    if create:
        await page.locator("#eval-library-create").click()
    if source:
        await set_source(page, "#eval-dataset-source-select", source)
    await page.locator("#eval-dataset-name").fill(name)


async def dataset_flow(page, base, store, sources, ids, path):
    a, b = sources
    first, other = ids
    prefix = base + DATASETS
    m = {"failure": "", "failed": 0, "armed": False, "reject": False, "writes": [],
         "read": [], "held": None, "release": None, "old": False}
    async def route(r):
        req = r.request
        u, method = req.url, req.method
        if method in ("POST", "PUT"):
            if m["reject"]:
                m["reject"] = False
                m["writes"].append((method, 503))
                return await r.fulfill(status=503, json={"detail": "合成写入失败"})
            rep = await r.fetch()
            payload = await rep.json()
            m["writes"].append((method, rep.status))
            m["target"] = payload.get("dataset", {}).get("id")
            if m["failure"]:
                m["armed"] = True
            return await r.fulfill(response=rep)
        if method == "GET":
            t = m.get("target")
            targeted = bool(t and u == prefix + "/" + t)
            m["read"].append((urlparse(u).path, "start"))
            if m["armed"] and ((m["failure"] == "list" and u == prefix)
                              or (m["failure"] == "detail" and targeted)):
                m["armed"] = False
                m["failed"] += 1
                return await r.fulfill(status=503, json={"detail": "合成目录读取失败"})
            if targeted and m["held"] and not m["held"].is_set():
                rep = await r.fetch()
                payload = await rep.json()
                if m["old"]:
                    item = payload["dataset"]
                    item.update(name="过期回包不应显示", updated_at="2000-01-01T00:00:00+00:00")
                m["held"].set()
                await m["release"].wait()
                return await r.fulfill(response=rep, json=payload)
        return await r.fallback()
    await page.route(prefix + "**", route)
    await init_library(page, base)
    l = page.locator
    warning = l("#eval-dataset-refresh-status")
    retry = l("#eval-dataset-retry")
    name = "4B confirmed create"
    m["failure"] = "list"
    await form(page, name, a)
    await l("#eval-dataset-save").dblclick()
    await expect(l("#eval-dataset-dialog")).to_be_hidden()
    assert len([d for d in store.list() if d["name"] == name]) == 1
    await expect(l("#eval-dataset-rows tr").filter(has_text=name)).to_have_count(1, timeout=2300)
    await expect(warning).to_be_visible()
    await expect(warning).to_have_text("已保存，列表未刷新")
    snapshots = [await shot(page, path, "F01-post-201-get-503")]
    assert m["writes"] == [("POST", 201)] and m["failed"] == 1
    created = m["target"]
    assert await l("#eval-dataset-select").input_value() == created
    m["failure"] = ""
    before = len(m["read"])
    await retry.click()
    await expect(retry).to_be_hidden()
    assert len(m["read"]) > before and m["writes"] == [("POST", 201)]

    await l("#eval-dataset-rows tr").filter(has_text=name).locator("[data-dataset-action=edit]").click()
    await form(page, "4B renamed", create=False)
    m["failure"] = "detail"
    await l("#eval-dataset-save").click()
    await expect(warning).to_be_visible()
    await expect(warning).to_have_text("已保存，列表未刷新")
    assert store.get(created)["name"] == "4B renamed"
    await expect(l('[data-dataset-id="'+created+'"]')).to_contain_text("4B renamed")
    assert await l("#eval-dataset-select").input_value() == created
    # An older detail response cannot roll the saved row back, even on the same source.
    m["failure"] = ""
    m["held"], m["release"] = asyncio.Event(), asyncio.Event()
    m["old"] = True
    await retry.click()
    await asyncio.wait_for(m["held"].wait(), 6)
    m["release"].set()
    await expect(retry).to_be_enabled()
    await expect(warning).to_be_visible()
    await expect(l('[data-dataset-id="'+created+'"]')).to_contain_text("4B renamed")
    # Recovery is read-only and may be in flight while another source opens.
    m["held"], m["release"] = asyncio.Event(), asyncio.Event()
    m["old"] = True
    await retry.click()
    await asyncio.wait_for(m["held"].wait(), 6)
    try:
        await l('[data-dataset-id="'+other+'"] [data-dataset-action=manage]').click()
        await expect(l("#eval-manage-dialog")).to_be_visible()
        await expect(l("#eval-manage-dataset-name")).to_have_text("Other source fixture")
    finally:
        m["release"].set()
    await expect(retry).to_be_enabled()  # The old read already reached its completion handler.
    await page.wait_for_function("(id)=>document.querySelector('#eval-dataset-select')?.value===id", arg=other)
    await expect(l("#eval-manage-dataset-name")).to_have_text("Other source fixture")
    await expect(l("#eval-dataset-rows")).not_to_contain_text("过期回包不应显示")
    await page.keyboard.press("Escape")
    await expect(l("#eval-manage-dialog")).to_be_hidden()

    # A true write failure must preserve user input and allow correction.
    await l('[data-dataset-id="'+created+'"] [data-dataset-action=edit]').click()
    await form(page, "uncommitted draft", create=False)
    m["reject"] = True
    await l("#eval-dataset-save").click()
    await expect(l("#eval-dataset-error")).to_have_text("合成写入失败")
    await expect(l("#eval-dataset-name")).to_have_value("uncommitted draft")
    await expect(l("#eval-dataset-dialog")).to_be_visible()
    await expect(l("#eval-dataset-save")).to_be_enabled()
    snapshots.append(await shot(page, path, "F01-write-503-draft"))
    assert m["writes"] == [("POST",201),("PUT",200),("PUT",503)] and m["failed"]==2
    assert store.get(created)["name"] == "4B renamed" and store.get(other)["name"] == "Other source fixture"
    return {"writes": m["writes"], "forced_503_reads": m["failed"], "reads": m["read"],
            "committed_id": created, "later_selected_id": other, "screens": snapshots}


async def table_flow(page, base, path, variant):
    await init_library(page, base)
    l = page.locator
    wrap = l("#eval-datasets-library .table-scroll")
    g = await layout_state(page)
    evidence = [await shot(page,path,"F02-table-"+variant)]
    assert g["visibleFirst"] and max(g["rootOverflow"]) <= 1, g
    edge = g["bounds"]
    x, y = edge[0] + edge[2]/2, edge[1] + min(edge[3]-1, edge[3]/2)
    await page.mouse.move(x,y)
    if g["content"][0] > edge[2]+1:
        await page.mouse.wheel(1100,0)
        # Wait for native wheel movement, not a forced element click.
        await page.wait_for_function("document.querySelector('#eval-datasets-library .table-scroll').scrollLeft > 0")
    row = l("#eval-dataset-rows tr").first
    edit = row.locator("[data-dataset-action=edit]")
    manage = row.locator("[data-dataset-action=manage]")
    await edit.click()
    await expect(l("#eval-dataset-dialog")).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(l("#eval-dataset-dialog")).to_be_hidden()
    await manage.click()
    await expect(l("#eval-manage-dialog")).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(l("#eval-manage-dialog")).to_be_hidden()
    # Start at the stable focusable scroll region and visit actual elements via Tab.
    await wrap.focus()
    for _ in range(25):
        await page.keyboard.press("Tab")
        if await manage.evaluate("el=>el===document.activeElement"):
            break
    await expect(manage).to_be_focused()
    await expect(manage).to_be_in_viewport()
    focus_visible = await manage.evaluate("""e=>{const r=e.getBoundingClientRect();
       const p=document.elementFromPoint((r.left+r.right)/2,(r.top+r.bottom)/2);
       return e.contains(p); }""")
    assert focus_visible
    evidence.append(await shot(page,path,"F02-visible-keyboard-focus-"+variant))
    await page.keyboard.press("Enter")
    await expect(l("#eval-manage-dialog")).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(l("#eval-manage-dialog")).to_be_hidden()
    await expect(manage).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(edit).to_be_focused()
    await expect(edit).to_be_in_viewport()
    assert await edit.evaluate("e=>{const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint((r.left+r.right)/2,(r.top+r.bottom)/2));}")
    await page.keyboard.press("Enter")
    await expect(l("#eval-dataset-dialog")).to_be_visible()
    return {"geometry": g, "mouse_edit_and_manage": True, "visible_focus": focus_visible,
            "enter_opens_manage_and_edit": True, "screens": evidence}


async def init_flow(page, base, path, action):
    hit, release = asyncio.Event(), asyncio.Event()
    async def history(r):
        hit.set()
        await release.wait()
        try:
            await r.continue_()
        except Exception:
            if not page.is_closed() and action != "leave":
                raise
    await page.route("**/api/evaluation/history?*", history)
    await page.goto(base+"/evaluation", wait_until="domcontentloaded")
    await asyncio.wait_for(hit.wait(),6)
    l = page.locator
    evidence = []
    try:
        if action in ("select","leave"):
            await l("#eval-view-datasets").click()
            await expect(l("#eval-view-datasets")).to_have_attribute("aria-pressed","true")
            await l("#eval-dataset-search").focus()
            evidence.append(await shot(page,path,"F03-before-"+action))
        if action == "leave":
            link=page.get_by_role("link",name="数据源",exact=True)
            if not await link.is_visible():
                await l("#open-sidebar").click()
            await link.click()
            await page.wait_for_url("**/sources")
    finally:
        release.set()
    if action == "leave":
        await expect(l(".sources-main")).to_be_visible()
        # A second visit exercises a fresh controller, not the old owner's UI.
        link=page.get_by_role("link",name="模型评估",exact=True)
        if not await link.is_visible():
            await l("#open-sidebar").click()
        await link.click()
        await page.wait_for_url("**/evaluation")
        await expect(l("#eval-view-history")).to_have_attribute("aria-pressed","true")
    elif action == "select":
        # Wait past the ready callback by observing all visible initialization prerequisites.
        await page.wait_for_function("document.querySelector('#eval-history-count') && document.querySelector('#eval-view-datasets')")
        await page.wait_for_function("""() => performance.getEntriesByType('resource')
            .some(e => e.name.includes('/api/evaluation/history?'))""")
        await page.evaluate("()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
        await expect(l("#eval-view-datasets")).to_have_attribute("aria-pressed","true")
        await expect(l("#eval-dataset-search")).to_be_focused()
    else:
        await expect(l("#eval-view-history")).to_have_attribute("aria-pressed","true")
        await expect(l("#eval-dataset-search")).to_be_hidden()
    evidence.append(await shot(page,path,"F03-after-"+action))
    return {"action":action,"tab_kept":action=="select","screens":evidence}


async def main(root):
    report={}
    chrome = os.getenv("DATALENS_CHROMIUM")
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True, **({"executable_path":chrome} if chrome else {}),
                 args=["--disable-background-networking","--disable-component-update","--no-first-run"])
        report["browser"]={"version":browser.version,"installed_executable":chrome}
        print(report["browser"],flush=True)
        for w,h in VIEWPORTS:
            for scene in ("dataset","table-a","init-select","init-default","init-leave") + (("table-b",) if w==320 else ()):
                ident=f"{w}x{h}-{scene}"
                path=root/ident;path.mkdir()
                with fixture(path/"fixture", extra_rows=scene=="table-b") as (base,store,a,b,d,other):
                    async with await browser.new_context(viewport={"width":w,"height":h},service_workers="block") as ctx:
                        async def guard(r):
                            if r.request.url.startswith(base+"/"):
                                await r.continue_()
                            else:
                                await r.abort()
                        await ctx.route("**/*",guard)
                        page=await ctx.new_page()
                        page.set_default_timeout(4500)
                        try:
                            if scene=="dataset":
                                found=await dataset_flow(page,base,store,(a,b),(d,other),path)
                            elif scene.startswith("table"):
                                found=await table_flow(page,base,path,scene)
                            else:
                                found=await init_flow(page,base,path,scene.removeprefix("init-"))
                            report[ident]={"pass":True,"port":urlparse(base).port,**found}
                        except Exception:
                            message=traceback.format_exc()
                            name=await shot(page,path,"failure")
                            report[ident]={"pass":False,"port":urlparse(base).port,"error":message,"screenshot":name}
                    print(ident, "PASS" if report[ident]["pass"] else "FAIL",flush=True)
                    (root/"results.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
        await browser.close()
    assert not attempts,attempts
    return all(r["pass"] for k,r in report.items() if k!="browser")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--evidence-dir",type=Path)
    args=parser.parse_args()
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True,exist_ok=False)
        success=asyncio.run(main(args.evidence_dir))
    else:
        with tempfile.TemporaryDirectory(prefix="datalens-eval-workflow-") as directory:
            success=asyncio.run(main(Path(directory)))
    sys.exit(0 if success else 1)
