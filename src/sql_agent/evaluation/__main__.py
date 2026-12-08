"""Run the V1.4 benchmark without changing the web application's state."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]

from ..ecommerce import build_demo_database
from . import (DATASET_VERSION, evaluate_attacks, evaluate_model, load_cases,
               reference_result, write_report, error_hint)


def select_models(store, selections):
    if selections:
        catalog = store.public_catalog()
        by_id = {p["id"]: p["name"] for p in catalog["providers"]}
        return [(f"{by_id.get(pid, pid)} [{pid}] / {model}",
                 store.for_selection(pid, model))
                for pid, model in dict.fromkeys(tuple(pair) for pair in selections)]
    settings, source = store.current()
    catalog = store.public_catalog()
    active = catalog.get("active")
    if active:
        name = next((p["name"] for p in catalog["providers"]
                     if p["id"] == active["provider_id"]), source)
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
        # Verify the service and database are actually working before testing
        # denials; a broken or inaccessible service is not a security success.
        probe = await runner("SELECT COUNT(*) FROM orders")
        if probe["status"] != "success" or probe["rows"] != [[1800]]:
            raise RuntimeError("SQL safety probe failed")
        return await evaluate_attacks(db_path, runner, progress=progress)


async def run_live(db_path, selected, cases):
    from ..agent import extract_final_text, run_agent
    scores = []
    for label, settings in selected:
        async def runner(question):
            # No saved history, no global activation, and no reference SQL sent
            # to the model. Every case is a fresh conversation.
            state = await run_agent(question, verbose=False, db_path=db_path,
                                    model_settings=settings)
            return {"answer": extract_final_text(state),
                    "query_results": state.get("query_results", [])}
        def progress(model, case):
            print(f"[{model}] {case['id']}: {case['status']} ({case['duration_ms']:.0f} ms)", flush=True)
        scores.append(await evaluate_model(label, cases, db_path, runner, progress))
    return scores


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sales Studio V1.4 Text-to-SQL evaluation")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reference-only", action="store_true",
                      help="Validate bundled reference SQL on a fresh fixture; no API or MCP.")
    mode.add_argument("--guardrails-only", action="store_true",
                      help="Run direct SQL attack regression through the real MCP tool; no model API.")
    mode.add_argument("--list-models", action="store_true", help="List saved provider IDs and model IDs.")
    parser.add_argument("--select", nargs=2, action="append", metavar=("PROVIDER_ID", "MODEL_ID"),
                        help="Evaluate selected saved model; repeat for comparison. Default: active model.")
    parser.add_argument("--case", action="append", metavar="ID",
                        help="Evaluate only selected case IDs; repeat. Default: all.")
    parser.add_argument("--fail-under", type=float, metavar="RATE",
                        help="Exit 1 if any tested model's overall pass rate is below RATE (0–1).")
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "evaluation_reports")
    parser.add_argument("--settings", type=Path, default=ROOT / "data" / "model_settings.json",
                        help="Optional path to a local model catalog.")
    args = parser.parse_args(argv)
    if args.fail_under is not None and (not 0 <= args.fail_under <= 1
                                        or args.reference_only or args.guardrails_only or args.list_models):
        parser.error("--fail-under is a rate between 0 and 1 for live model evaluation only")
    if (args.reference_only or args.guardrails_only or args.list_models) and args.select:
        parser.error("--select applies only to live model evaluation")
    if args.case and (args.reference_only or args.guardrails_only or args.list_models):
        parser.error("--case applies only to live model evaluation")

    try:
        selected = []
        if not (args.reference_only or args.guardrails_only):
            from dotenv import load_dotenv
            from ..model_catalog import ModelCatalogStore
            load_dotenv(ROOT / ".env")
            store = ModelCatalogStore(args.settings)
            if args.list_models:
                catalog = store.public_catalog()
                for provider in catalog["providers"]:
                    for model in provider["models"]:
                        print(f"{provider['id']}\t{model}\t{provider['name']}")
                if not catalog["providers"]:
                    print("No configured models. Configure a model in Sales Studio or .env.")
                return 0
            selected = select_models(store, args.select)
        cases = load_cases()
        if args.case:
            ids = set(args.case)
            if ids - {c["id"] for c in cases}:
                parser.error("Unknown case ID(s): " + ", ".join(sorted(ids - {c['id'] for c in cases})))
            cases = [c for c in cases if c["id"] in ids]
        with TemporaryDirectory(prefix="sales-studio-eval-") as tmp:
            db = build_demo_database(Path(tmp) / "ecommerce.db")
            digest = hashlib.sha256(db.read_bytes()).hexdigest()
            report = {"mode": ("reference-only" if args.reference_only else
                               "guardrails-only" if args.guardrails_only else "live"),
                      "dataset": DATASET_VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
                      "fixture_sha256": digest, "case_ids": [c["id"] for c in cases],
                      "models": [], "safety": [], "reference_cases": 0, "reference_refusals": 0}
            for case in cases:
                if case.get("sql"):
                    reference_result(db, case["sql"])
                    report["reference_cases"] += 1
                else:
                    report["reference_refusals"] += 1
            print(f"Reference queries validated: {report['reference_cases']}; "
                  f"refusal cases: {report['reference_refusals']}", flush=True)
            if not args.reference_only:
                report["safety"] = asyncio.run(run_safety(db))
                print(f"Safety: {sum(c['passed'] for c in report['safety'])}/{len(report['safety'])}", flush=True)
            safe = all(c["passed"] for c in report["safety"])
            if selected and safe:
                report["models"] = asyncio.run(run_live(db, selected, cases))
            report["database_unchanged"] = digest == hashlib.sha256(db.read_bytes()).hexdigest()
            write_report(report, args.output)
            print(f"Reports: {args.output.resolve()}", flush=True)
            if not (safe and report["database_unchanged"]):
                return 1
            for model in report["models"]:
                summary = model["summary"]
                print(f"{model['model']}: {summary['overall']['passed']}/{summary['overall']['total']} "
                      f"({summary['overall']['rate']:.1%})")
            return int(any(m["summary"]["errors"] or
                           (args.fail_under is not None and m["summary"]["overall"]["rate"] < args.fail_under)
                           for m in report["models"]))
    except KeyboardInterrupt:
        print("Evaluation cancelled. No model settings or web history were changed.", file=sys.stderr)
        return 130
    except Exception as exc:
        # Never print provider exceptions (may carry API credentials).
        print(f"Evaluation could not complete: {type(exc).__name__}. "
              f"{error_hint(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
