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
    parts = saved.get("reference_checks") or []
    if not parts and saved.get("expected_result"):
        parts = [{"expected_result": saved["expected_result"]}]
    return [
        (part.get("label"), tuple(map(tuple, part["expected_result"]["rows"])))
        for part in parts
        if part.get("expected_result") and "rows" in part["expected_result"]
    ]


def matching_projections(expected, actual):
    """Yield compatible projections of one unordered row multiset.

    These are an automated screening signal, not proof of metric identity.
    """
    if len(expected) != len(actual):
        return
    if not expected:
        yield ()
        return
    width = len(expected[0])
    cols = len(actual[0])
    if cols < width or cols > 24 or width > 5:
        return
    target = Counter(expected)
    left = [Counter(row[i] for row in expected) for i in range(width)]
    right = [Counter(row[j] for row in actual) for j in range(cols)]
    matching = [[j for j in range(cols) if right[j] == group] for group in left]
    for indexes in product(*matching):
        if len(set(indexes)) == width and Counter(
            tuple(row[index] for index in indexes) for row in actual
        ) == target:
            yield indexes


def equal_partition(expected, actual):
    return next(matching_projections(expected, actual), None) is not None


def same_across_fixtures(expected, actual, contrast_expected, contrast_actual):
    """A metric cannot move to a different result column in the contrast data."""
    base = set(matching_projections(expected, actual))
    return bool(base.intersection(matching_projections(contrast_expected, contrast_actual)))


def sample(client, base, case, path, contrast, round_id):
    draft = uuid4().hex
    started = time.monotonic()
    response = client.post(base + "/cases/suggest-sql", json={
        "question": case["question"], "draft_id": draft, "checks": [], "answer_format": "table",
    })
    record = {"id": case["id"], "round": round_id, "http": response.status_code,
              "elapsed_seconds": round(time.monotonic() - started, 2)}
    if response.status_code != 200:
        detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else None
        if response.status_code == 400 and isinstance(detail, str) and "http" not in detail.lower():
            record["local_validation_reason"] = detail[:180]
        return {**record, "status": "generation_failed"}
    result = response.json()
    preview = result.get("preview") or {}
    issued = preview.get("preview_id")
    record["checks"] = [{"id": p.get("id"), "label": p.get("label"), "sql": p.get("sql")}
                        for p in result.get("checks", [])]
    record["coverage_unverified"] = result.get("coverage_unverified")
    record["preview_ready"] = preview.get("ready") is True
    if not issued or not record["preview_ready"] or record["coverage_unverified"]:
        record["preview_reason"] = str(preview.get("reason") or "")[:200]
        record["preview_statuses"] = [p.get("status") for p in preview.get("checks", [])]
        return {**record, "status": "not_ready"}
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
    got = candidates(match)
    expected = oracle(path, case)
    record.update(expected=expected, actual=got)
    record["oracle_shape_values"] = [
        any(expected_rows and equal_partition(expected_rows, rows) for _, rows in got)
        for expected_rows in expected
    ]
    from datalens.evaluation import reference_result

    contrast_actual = []
    for part in match.get("reference_checks") or [{"label": None, "sql": match.get("reference_sql")}]:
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
    record["differential_values"] = [
        any(label == second_label and expected_rows
            and same_across_fixtures(expected_rows, rows, second_expected, second_rows)
            for label, rows in got for second_label, second_rows in contrast_actual)
        for expected_rows, second_expected in zip(expected, record["contrast_expected"])
    ]
    return {**record, "status": ("oracle_screen_pass" if all(record["differential_values"]) else "manual_oracle_review")}


def run(client, source_id, path, contrast, args):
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
        for case in cases:
            for round_id in range(1, args.rounds + 1):
                try:
                    row = sample(client, base, case, path, contrast, round_id)
                except Exception as exc:
                    row = {"id": case["id"], "round": round_id, "status": "runner_error", "kind": type(exc).__name__}
                status_counts[row["status"]] += 1
                report.write(json.dumps(row, ensure_ascii=False) + "\n")
                report.flush()
                print(case["id"], round_id, row["status"], flush=True)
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
    parser.add_argument("--rounds", type=int, default=3, choices=range(1, 4))
    parser.add_argument("--ids", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.preflight and args.output is None:
        parser.error("live test requires --output")
    if args.local_url and args.reference_intent:
        parser.error("the intent flag is for explicitly isolated execution only")
    if args.local_url and not args.synthetic_source_id:
        parser.error("local mode requires an explicitly installed synthetic --synthetic-source-id")
    with tempfile.TemporaryDirectory(prefix="datalens-complex-acceptance-") as temp:
        root = Path(temp)
        path = fixture(root)
        contrast = fixture(root, contrast=True)
        if args.preflight:
            assert same_across_fixtures(((6,),), ((0, 6),), ((8,),), ((0, 8),))
            assert not same_across_fixtures(((6,),), ((0, 6),), ((8,),), ((8, 0),))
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
        from datalens.web import create_app
        source = SourceStore(root / "sources").import_file(path.name, path.read_bytes(), name="Reference acceptance synthetic")
        options = {"enable_reference_intent": True} if args.reference_intent else {}
        app = create_app(root / "history.db", settings_path=args.isolated_model_catalog.resolve(), **options)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            return run(client, source["id"], path, contrast, args)


if __name__ == "__main__":
    raise SystemExit(main())
