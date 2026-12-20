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

from ..data_paths import DataDirectoryError, resolve_data_dir
from ..platform_support import require_native_windows
from . import evaluate_attacks, write_report, error_hint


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


def resolve_report_directory(output: Path | None, *, prepare: bool = False) -> Path:
    require_native_windows()
    if output is not None:
        return output
    return resolve_data_dir(prepare=prepare) / "evaluation_reports"


def main(argv=None):
    require_native_windows()
    parser = argparse.ArgumentParser(description="DataLens read-only policy regression")
    parser.add_argument("--guardrails-only", action="store_true",
                        help="Run generic SQL safety tests on an empty temporary database.")
    parser.add_argument("--output", type=Path,
                        help="Directory for reports (default: evaluation_reports under the workbench data directory).")
    args = parser.parse_args(argv)
    if not args.guardrails_only:
        parser.error("模型评估请在工作台中使用已确认的自定义测试集；CLI 仅支持 SQL 安全回归。")
    try:
        args.output = resolve_report_directory(args.output, prepare=True)
    except DataDirectoryError as exc:
        parser.error(str(exc))

    try:
        with TemporaryDirectory(prefix="datalens-safety-") as tmp:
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
