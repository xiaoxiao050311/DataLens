"""Opt-in DataLens reference-answer acceptance runner, with synthetic data only.

The fixture/oracle preflight never calls a model. Live mode uses an explicitly
selected local model catalog or a selected local service with a synthetic fixture.
Each recorded sample gets one generation request, no manual preview request and no
test-runner retry. Do not use a production dataset to run this file.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from itertools import product
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from uuid import uuid4

HERE = Path(__file__).resolve().parent
DATA = json.loads((HERE / "reference_complex_acceptance_cases.json").read_text(encoding="utf-8"))


def fixture(root, contrast=False):
    path = root / ("reference_acceptance_contrast.db" if contrast else "reference_acceptance_synthetic.db")
    if not path.exists():
        with closing(sqlite3.connect(path)) as db:
            db.executescript(DATA["fixture_sql"])
            if contrast:
                db.executescript(DATA["contrast_sql"])
            db.commit()
    return path


def oracle(path, case):
    with closing(sqlite3.connect(path)) as db:
        return [tuple(map(tuple, db.execute(sql).fetchall())) for sql in case["oracle_sql"]]


def candidates(saved):
    parts = saved.get("reference_checks") or saved.get("checks") or []
    if not parts and saved.get("expected_result"):
        parts = [{"expected_result": saved["expected_result"]}]
    return [
        (part.get("label"), tuple(map(tuple, part["expected_result"]["rows"])))
        for part in parts
        if part.get("expected_result") and "rows" in part["expected_result"]
    ]


def matching_projections(expected, actual, *, ordered=False):
    """Yield compatible exact-width column mappings.

    These are an automated screening signal, not proof of metric identity.
    """
    if len(expected) != len(actual):
        return
    if not expected:
        # An empty row list cannot independently prove column identity.
        return
    width = len(expected[0])
    cols = len(actual[0])
    if cols != width or width > 5:
        return
    target = tuple(expected) if ordered else Counter(expected)
    left = [Counter(row[i] for row in expected) for i in range(width)]
    right = [Counter(row[j] for row in actual) for j in range(cols)]
    matching = [[j for j in range(cols) if right[j] == group] for group in left]
    for indexes in product(*matching):
        if len(set(indexes)) != width:
            continue
        projected = tuple(tuple(row[index] for index in indexes) for row in actual)
        if (projected if ordered else Counter(projected)) == target:
            yield indexes


def equal_partition(expected, actual, *, ordered=False):
    return next(matching_projections(expected, actual, ordered=ordered), None) is not None


def same_across_fixtures(expected, actual, contrast_expected, contrast_actual, *, ordered=False):
    """A metric cannot move to a different result column in the contrast data."""
    base = set(matching_projections(expected, actual, ordered=ordered))
    return bool(base.intersection(matching_projections(contrast_expected, contrast_actual, ordered=ordered)))


def differential_partitions(expected, actual, contrast_expected, contrast_actual, *, ordered=False):
    """Screen exact partitions on both fixtures without spending one part twice."""
    contrast = dict(contrast_actual)
    if not (len(expected) == len(contrast_expected) == len(actual) == len(contrast_actual) == len(contrast)):
        return False
    if len({label for label, _ in actual}) != len(actual):
        return False
    used = {}

    def assign(index, seen):
        for label, rows in actual:
            if (label in seen or label not in contrast or not same_across_fixtures(
                expected[index], rows, contrast_expected[index], contrast[label], ordered=ordered,
            )):
                continue
            seen.add(label)
            if label not in used or assign(used[label], seen):
                used[label] = index
                return True
        return False

    return all(assign(i, set()) for i in range(len(expected)))


def sample(client, base, case, path, contrast, round_id, selection):
    draft = uuid4().hex
    started = time.monotonic()
    response = client.post(base + "/cases/suggest-sql", json={
        "question": case["question"], "draft_id": draft, "checks": [], "answer_format": "table",
        "model_provider_id": selection["provider_id"], "model_id": selection["model"],
        **({"ordered": case["ordered"]} if "ordered" in case else {}),
    })
    record = {"id": case["id"], "round": round_id, "http": response.status_code,
              "elapsed_seconds": round(time.monotonic() - started, 2)}
    if response.status_code != 200:
        payload = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        detail = payload.get("detail")
        if failure := payload.get("reference_failure"):
            record["failure_code"] = failure.get("code")
        if response.status_code == 400 and isinstance(detail, str) and "http" not in detail.lower():
            record["local_validation_reason"] = detail[:180]
        return {**record, "status": "generation_failed"}
    result = response.json()
    if result.get("model") != selection["model"]:
        return {**record, "status": "model_mismatch"}
    preview = result.get("preview") or {}
    issued = preview.get("preview_id")
    record["checks"] = [{"id": p.get("id"), "label": p.get("label"), "sql": p.get("sql")}
                        for p in result.get("checks", [])]
    record["coverage_unverified"] = result.get("coverage_unverified")
    record["preview_ready"] = preview.get("ready") is True
    record["reference_review"] = preview.get("reference_review")
    if failure := result.get("reference_failure"):
        record["failure_code"] = failure.get("code")
    if not issued or not record["preview_ready"] or record["coverage_unverified"]:
        record["preview_reason"] = str(preview.get("reason") or "")[:200]
        record["preview_statuses"] = [p.get("status") for p in preview.get("checks", [])]
        return {**record, "status": "not_ready"}
    got = candidates(preview)
    expected = oracle(path, case)
    ordered = case.get("ordered", False)
    actual_ordered = (preview.get("effective_config") or {}).get("ordered", False)
    record.update(expected=expected, actual=got, ordered=ordered,
                  actual_columns=[part["expected_result"]["columns"] for part in preview.get("checks") or []
                                  if part.get("expected_result")],
                  oracle_sql=case["oracle_sql"])
    if actual_ordered != ordered:
        return {**record, "status": "manual_oracle_review", "reason": "order_contract_mismatch"}
    record["oracle_shape_values"] = [
        any(expected_rows and equal_partition(expected_rows, rows, ordered=ordered) for _, rows in got)
        for expected_rows in expected
    ]
    from datalens.evaluation import reference_result

    contrast_actual = []
    for part in preview.get("checks") or [{"label": None, "sql": preview.get("reference_sql")}]:
        if not part.get("sql"):
            continue
        try:
            alternate = reference_result(contrast, part["sql"])
            if alternate.get("status") == "success" and not alternate.get("truncated"):
                contrast_actual.append((part.get("label"), tuple(map(tuple, alternate["rows"]))))
        except (ValueError, sqlite3.Error):
            pass
    record["contrast_actual"] = contrast_actual
    record["contrast_expected"] = oracle(contrast, case)
    # Require each oracle fragment to be matched by the same result partition on
    # both fixture variants, never by unrelated equal values in different queries.
    record["differential_values"] = differential_partitions(
        expected, got, record["contrast_expected"], contrast_actual, ordered=ordered,
    )
    if not record["differential_values"]:
        return {**record, "status": "manual_oracle_review"}
    # Values alone do not establish business identity. Never submit a human
    # review for unattended screening, even if the values match both fixtures.
    if (preview.get("reference_review") or {}).get("semantic_status") != "verified":
        return {**record, "status": "manual_business_review_required"}
    confirmation = client.post(base + "/cases/confirm", json={
        "preview_id": issued, "confirmed": True, "answer_format": "table", "draft_id": draft,
    })
    record["confirm_http"] = confirmation.status_code
    if confirmation.status_code not in (200, 201):
        return {**record, "status": "confirm_failed"}
    saved = confirmation.json()["case"]
    reopened = client.get(base).json()["dataset"]
    match = next((item for item in reopened["cases"] if item["id"] == saved["id"]), None)
    if match is None or match.get("question") != case["question"] or match.get("needs_confirmation"):
        return {**record, "status": "reopen_failed"}
    return {**record, "status": "oracle_screen_pass"}


def normalized_usage(usage):
    def read(key):
        value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        return value if type(value) is int and value >= 0 else None

    input_tokens, output_tokens = read("input_tokens"), read("output_tokens")
    return {
        "input_tokens": input_tokens if input_tokens is not None else read("prompt_tokens"),
        "output_tokens": output_tokens if output_tokens is not None else read("completion_tokens"),
        "cache_read_input_tokens": read("cache_read_input_tokens"),
        "cache_creation_input_tokens": read("cache_creation_input_tokens"),
    }


def run(client, source_id, path, contrast, args, usage_events=None):
    catalog = client.get("/api/model-catalog").raise_for_status().json()
    selection = {"provider_id": args.provider_id, "model": args.model}
    if not any(provider.get("id") == args.provider_id and args.model in provider.get("models", [])
               for provider in catalog.get("providers", [])):
        raise RuntimeError("The explicitly selected provider/model is unavailable; no model request made")
    run_name = "DataLens acceptance synthetic " + uuid4().hex[:10]
    r = client.post("/api/evaluation/datasets", json={"source_id": source_id, "name": run_name})
    if r.status_code not in (200, 201):
        raise RuntimeError(f"create synthetic test set HTTP {r.status_code}")
    base = "/api/evaluation/datasets/" + r.json()["dataset"]["id"]
    dataset = client.get(base).json()["dataset"]
    if dataset.get("reference_one_click") is not True:
        raise RuntimeError("one-click reference backend has not loaded; no model request made")
    ids = {item.strip() for item in args.ids.split(",") if item.strip()}
    cases = [c for c in DATA["cases"] if not ids or c["id"] in ids]
    if not cases or ids - {c["id"] for c in cases}:
        raise RuntimeError("unknown or empty test selection")
    status_counts = Counter()
    with args.output.open("x", encoding="utf-8") as report:
        run_info = {"kind": "run", **selection, "selected_case_ids": [c["id"] for c in cases],
                    "rounds_per_model": args.rounds, "distinct_models": 1,
                    "usage_source": "provider_response" if usage_events is not None else "requires_provider_export"}
        report.write(json.dumps(run_info, ensure_ascii=False) + "\n")
        for case in cases:
            for round_id in range(1, args.rounds + 1):
                before = len(usage_events) if usage_events is not None else 0
                try:
                    row = sample(client, base, case, path, contrast, round_id, selection)
                except Exception as exc:
                    row = {"id": case["id"], "round": round_id, "status": "runner_error", "kind": type(exc).__name__}
                row["kind"] = "case"
                row["usage"] = usage_events[before:] if usage_events is not None else None
                status_counts[row["status"]] += 1
                report.write(json.dumps(row, ensure_ascii=False) + "\n")
                report.flush()
                print(case["id"], round_id, row["status"], flush=True)
                if (row.get("http") in {401, 403, 429, 502, 504}
                        or row.get("failure_code") in {"model_connection", "timeout"}
                        or row["status"] in {"runner_error", "model_mismatch"}):
                    report.write(json.dumps({"kind": "stop", "after": case["id"], "counts": status_counts},
                                            ensure_ascii=False) + "\n")
                    print(dict(status_counts), flush=True)
                    return 1
    print(dict(status_counts), flush=True)
    return 0 if set(status_counts) == {"oracle_screen_pass"} else 1


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight", action="store_true")
    modes.add_argument("--isolated-model-catalog", type=Path)
    modes.add_argument("--local-url")
    parser.add_argument("--synthetic-source-id")
    parser.add_argument("--reference-intent", action="store_true", help="use the experimental structured compiler in isolation")
    parser.add_argument("--rounds", type=int, default=1, choices=range(1, 4))
    parser.add_argument("--provider-id")
    parser.add_argument("--model")
    parser.add_argument("--ids", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.preflight and args.output is None:
        parser.error("live test requires --output")
    if not args.preflight and not (args.provider_id and args.model):
        parser.error("live test requires an explicitly selected --provider-id and --model")
    if args.local_url and args.reference_intent:
        parser.error("the intent flag is for explicitly isolated execution only")
    if args.local_url and not args.synthetic_source_id:
        parser.error("local mode requires an explicitly installed synthetic --synthetic-source-id")
    with tempfile.TemporaryDirectory(prefix="datalens-complex-acceptance-") as temp:
        root = Path(temp)
        path = fixture(root)
        contrast = fixture(root, contrast=True)
        if args.preflight:
            assert same_across_fixtures(((6, 1),), ((1, 6),), ((8, 3),), ((3, 8),))
            assert not same_across_fixtures(((6, 1),), ((1, 6),), ((8, 3),), ((8, 3),))
            assert not equal_partition(((6,),), ((0, 6),))
            for case in DATA["cases"]:
                rows = oracle(path, case)
                assert all(rows) and all(oracle(contrast, case)), case["id"]
                print(case["id"], [len(group) for group in rows])
            assert len(DATA["cases"]) == 30
            return 0
        sys.path.insert(0, str(HERE.parent / "src"))
        if args.local_url:
            from urllib.parse import urlsplit
            import httpx
            address = urlsplit(args.local_url)
            if address.scheme != "http" or address.hostname != "127.0.0.1" or address.username or address.path not in ("", "/"):
                parser.error("local service must be direct loopback HTTP")
            with httpx.Client(base_url=args.local_url, timeout=360.0, trust_env=False) as client:
                return run(client, args.synthetic_source_id, path, contrast, args)
        if not args.isolated_model_catalog.is_file():
            parser.error("existing explicit model catalog required")
        from fastapi.testclient import TestClient
        from datalens.sources import SourceStore
        from unittest.mock import patch
        from datalens import web
        from datalens.evaluation.reference_generation import reference_model
        source = SourceStore(root / "sources").import_file(path.name, path.read_bytes(), name="Reference acceptance synthetic")
        options = {"enable_reference_intent": True} if args.reference_intent else {}
        usage_events = []

        async def measured(stage, payload, settings):
            entry = {"stage": stage, "tokens": None}
            usage_events.append(entry)

            def observe(usage):
                entry["tokens"] = normalized_usage(usage) if usage is not None else None

            return await reference_model(stage, payload, settings, usage_observer=observe)

        with patch.object(web, "default_reference_model", measured):
            app = web.create_app(root / "history.db", settings_path=args.isolated_model_catalog.resolve(), **options)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            return run(client, source["id"], path, contrast, args, usage_events)


if __name__ == "__main__":
    raise SystemExit(main())
