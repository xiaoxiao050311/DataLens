"""Run the generic SQL read-only policy regression without user data."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]

from . import evaluate_attacks, evaluate_model, write_report, error_hint


def select_models(store, selections):
    if selections:
        catalog = store.public_catalog()
        by_id = {provider["id"]: provider["name"] for provider in catalog["providers"]}
        return [
            (f"{by_id.get(pid, pid)} [{pid}] / {model}", store.for_selection(pid, model))
            for pid, model in dict.fromkeys(tuple(pair) for pair in selections)
        ]
    settings, source = store.current()
    catalog = store.public_catalog()
    active = catalog.get("active")
    if active:
        name = next((provider["name"] for provider in catalog["providers"]
                     if provider["id"] == active["provider_id"]), source)
        label = f"{name} [{active['provider_id']}] / {settings.model}"
    else:
        label = f"{source} / {settings.model}"
    return [(label, settings.validated())]


async def run_safety(db_path, progress=None):
    from fastmcp import Client
    from ..agent import _stdio_transport
    from ..sql_result import decode_sql_result

    async with Client(_stdio_transport(db_path)) as client:
        async def runner(sql):
            response = await client.call_tool("run_sql", {"query": sql})
            return decode_sql_result(response.content[0].text)

        # An empty database is intentional: policy tests must not depend on
        # orders, products, customers, or any other business-specific schema.
        probe = await runner("SELECT 1")
        if probe["status"] != "success" or probe["rows"] != [[1]]:
            raise RuntimeError("SQL safety probe failed")
        return await evaluate_attacks(db_path, runner, progress=progress)


async def run_live(db_path, selected, cases):
    from ..agent import extract_final_text, run_agent
    scores = []
    for label, settings in selected:
        async def runner(question):
            state = await run_agent(question, verbose=False, db_path=db_path,
                                    model_settings=settings)
            return {"answer": extract_final_text(state),
                    "query_results": state.get("query_results", [])}

        def progress(model, case):
            print(f"[{model}] {case['id']}: {case['status']} ({case['duration_ms']:.0f} ms)", flush=True)

        scores.append(await evaluate_model(label, cases, db_path, runner, progress))
    return scores


def main(argv=None):
    parser = argparse.ArgumentParser(description="SQL Analyst Agent read-only policy regression")
    parser.add_argument("--guardrails-only", action="store_true",
                        help="Run generic SQL safety tests on an empty temporary database.")
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "evaluation_reports")
    args = parser.parse_args(argv)
    if not args.guardrails_only:
        parser.error("模型评估必须使用工作台中已确认的自定义测试集；CLI 不再加载内置 benchmark。")

    try:
        with TemporaryDirectory(prefix="sql-analyst-safety-") as tmp:
            db = Path(tmp) / "empty.db"
            connection = sqlite3.connect(db)
            connection.close()
            digest = hashlib.sha256(db.read_bytes()).hexdigest()
            safety = asyncio.run(run_safety(db))
            unchanged = digest == hashlib.sha256(db.read_bytes()).hexdigest()
            report = {
                "mode": "safety", "dataset": "read-only-policy-regression",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "fixture_sha256": digest, "case_ids": [], "models": [],
                "safety": safety, "reference_cases": 0, "reference_refusals": 0,
                "database_unchanged": unchanged,
            }
            write_report(report, args.output)
            print(f"Safety: {sum(case['passed'] for case in safety)}/{len(safety)}", flush=True)
            print(f"Reports: {args.output.resolve()}", flush=True)
            return int(not (safety and all(case["passed"] for case in safety) and unchanged))
    except KeyboardInterrupt:
        print("Safety regression cancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Safety regression could not complete: {type(exc).__name__}. {error_hint(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
