"""Single-worker evaluation against an explicitly selected user data source.

The worker copies the immutable imported SQLite source into a private temporary
snapshot. SQL safety regression runs separately against an empty temporary DB.
All models in one run share the same snapshot; no demo fixture is created.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import inspect
import json
import logging
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread, current_thread
from uuid import uuid4

from . import summarize, write_report, error_hint, load_attacks, evaluate_case
from .datasets import resolve_scoring_version, validate_case_scoring_config
from ..execution import GenerationStopped

logger = logging.getLogger(__name__)

TERMINAL = frozenset(("completed", "failed", "cancelled"))
LEGACY_DEMO_DATASETS = frozenset({"ecommerce-v1.4"})
SHUTDOWN_TIMEOUT_SECONDS = 30.0
_UNSET_TIMEOUT = object()


def _summarize_scoring_versions(cases: list[dict]) -> tuple[int | str | None, dict]:
    counts = {"v1": 0, "v2": 0, "unscored": 0}
    for case in cases:
        if case.get("expected_result") is None:
            counts["unscored"] += 1
        else:
            version = resolve_scoring_version(case)
            counts[f"v{version}"] += 1
    if counts["v1"] and counts["v2"]:
        return "mixed", counts
    if counts["v2"]:
        return 2, counts
    if counts["v1"]:
        return 1, counts
    return None, counts


def _extract_saved_summary(model: dict) -> tuple[dict, bool]:
    raw = model.get("summary")
    if isinstance(raw, dict) and len(raw) > 0:
        return raw, False
    return {}, True


class JobConflict(RuntimeError):
    pass


class JobStartError(RuntimeError):
    pass


class JobNotFound(LookupError):
    pass


class EvaluationJobs:
    """One active job, a bounded summary API and per-case evidence on demand."""

    def __init__(self, directory: Path, runner, safety_runner):
        self.directory = Path(directory)
        self.runner = runner
        self.safety_runner = safety_runner
        self.lock = RLock()
        self._job = None
        self._stop = Event()
        self._closing = Event()
        self._worker = None
        self._saved = False
        self._restore()

    def _restore(self):
        # The pointer is a hint, not a commit marker: a crash after the
        # report directory rename but before the pointer rename can leave it stale.
        report = None
        try:
            run_id = json.loads((self.directory / "latest.json").read_text(encoding="utf-8"))["run_id"]
            candidate = self._read_saved_report(run_id)
            self._snapshot_from_job(candidate, True)
            if isinstance(candidate["created_at"], str):
                report = candidate
        except (JobNotFound, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            pass
        with suppress(OSError):
            for folder in self.directory.iterdir():
                if not re.fullmatch(r"[a-f0-9]{32}", folder.name) or (report and folder.name == report["run_id"]):
                    continue
                try:
                    candidate = self._read_saved_report(folder.name)
                    created_at = candidate["created_at"]
                    if not isinstance(created_at, str) or (report and created_at <= report["created_at"]):
                        continue
                    self._snapshot_from_job(candidate, True)
                except (JobNotFound, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
                    continue
                report = candidate
        self._job, self._saved = report, report is not None

    def _read_saved_report(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise JobNotFound("评估任务不存在。")
        folder = self.directory / run_id
        path = folder / "latest.json"
        md_path = folder / "latest.md"
        if folder.is_symlink() or path.is_symlink() or md_path.is_symlink():
            raise JobNotFound("评估报告路径无效。")
        try:
            if not md_path.is_file():
                raise JobNotFound("评估报告不完整或不存在。")
            if path.stat().st_size > 50_000_000:
                raise JobNotFound("评估报告超过读取限制。")
            report = json.loads(path.read_text(encoding="utf-8"))
        except JobNotFound:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise JobNotFound("评估报告不存在或无法读取。") from None
        if not isinstance(report, dict) or report.get("run_id") != run_id or report.get("status") not in TERMINAL:
            raise JobNotFound("评估报告不存在或尚未完成。")
        if not report.get("dataset_id") and report.get("dataset") in LEGACY_DEMO_DATASETS:
            raise JobNotFound("旧版内置样例评估报告已停用，不再显示在评估历史中。")
        return report

    def _find(self, run_id):
        if not self._job or self._job["run_id"] != run_id:
            raise JobNotFound("评估任务不存在，请刷新页面。")
        return self._job

    @staticmethod
    def _snapshot_from_job(job, saved):
        models = []
        brief_fields = ("id", "category", "question", "status", "passed", "scored",
                        "scoring_version", "executed", "execution_status", "execution_accuracy",
                        "answer_accuracy", "refusal_accuracy", "repair_within_budget",
                        "duration_ms", "error", "error_hint")
        is_live_running = (not saved) and (job.get("status") not in TERMINAL)
        for model in job.get("models", []):
            results = model.get("cases", [])
            if is_live_running:
                raw = model.get("summary")
                summary = raw if (isinstance(raw, dict) and len(raw) > 0) else summarize(results)
                summary_missing = False
            else:
                summary, summary_missing = _extract_saved_summary(model)
            entry = {
                "model": model.get("model", "未知模型"),
                "summary": summary,
                "cases": [{key: row.get(key) for key in brief_fields} for row in results],
            }
            if summary_missing:
                entry["summary_missing"] = True
            models.append(entry)
        completed = (len(job.get("safety", [])) if job.get("mode") == "safety"
                     else sum(len(model["cases"]) for model in models))
        return deepcopy({
            "id": job["run_id"], "mode": job["mode"], "status": job["status"],
            "phase": job.get("phase", "finished"), "created_at": job["created_at"],
            "dataset": job.get("dataset"), "dataset_id": job.get("dataset_id"),
            "source_id": job.get("source_id"), "source_name": job.get("source_name"),
            "source_fingerprint": job.get("source_fingerprint"), "schema_fingerprint": job.get("schema_fingerprint"),
            "dataset_updated_at": job.get("dataset_updated_at"), "case_questions": job.get("case_questions", {}),
            "case_ids": job.get("case_ids", []),
            "progress": {"completed": completed, "total": job.get("total", completed)},
            "safety_progress": {
                "completed": len(job.get("safety", [])),
                "total": job.get("safety_total"),
            },
            "current": job.get("current"), "models": models, "safety": job.get("safety", []),
            "metrics_version": job.get("metrics_version", 1),
            "scoring_version": job.get("scoring_version"),
            "scoring_versions": job.get("scoring_versions"),
            "result_note": job.get("result_note"), "safety_total": job.get("safety_total"),
            "reference_cases": job.get("reference_cases", 0),
            "reference_refusals": 0,
            "database_unchanged": job.get("database_unchanged"),
            "error": job.get("error"), "report_available": saved,
        })

    def snapshot(self):
        with self.lock:
            if not self._job:
                return None
            return self._snapshot_from_job(self._job, self._saved)

    def is_active(self) -> bool:
        with self.lock:
            return bool(self._job and self._job.get("status") not in TERMINAL)

    def source_dependencies(self, source_id):
        """Count durable reports whose immutable snapshot names this source."""
        run_ids = []
        if not self.directory.exists():
            return {"count": 0, "run_ids": run_ids}
        for folder in self.directory.iterdir():
            if not folder.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", folder.name):
                continue
            try:
                with self.lock:
                    report = self._read_saved_report(folder.name)
                if report.get("source_id") == source_id:
                    run_ids.append(folder.name)
            except (JobNotFound, OSError, ValueError, TypeError, KeyError):
                continue
        return {"count": len(run_ids), "run_ids": run_ids}

    def history(self, limit=100):
        if not self.directory.exists():
            return []
        items = []
        for folder in self.directory.iterdir():
            if not folder.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", folder.name):
                continue
            try:
                with self.lock:
                    report = self._read_saved_report(folder.name)
                models = report.get("models", [])
                history_models = []
                for model in models:
                    summary, summary_missing = _extract_saved_summary(model)
                    entry = {
                        "model": model.get("model", "未知模型"),
                        "summary": deepcopy(summary),
                    }
                    if summary_missing:
                        entry["summary_missing"] = True
                    history_models.append(entry)
                items.append({
                    "id": report["run_id"], "mode": report["mode"], "status": report["status"],
                    "created_at": report["created_at"], "dataset": report.get("dataset"),
                    "dataset_id": report.get("dataset_id"), "source_id": report.get("source_id"),
                    "source_name": report.get("source_name"),
                    "models": history_models,
                    "case_count": len(report.get("case_ids", [])),
                    "total": report.get("total", len(models) * len(report.get("case_ids", []))),
                    "completed": sum(len(model.get("cases", [])) for model in models),
                    "safety_count": len(report.get("safety", [])),
                    "safety_passed": sum(case.get("passed") is True for case in report.get("safety", [])),
                    "safety_total": report.get("safety_total"),
                    "metrics_version": report.get("metrics_version", 1),
                    "scoring_version": report.get("scoring_version"),
                    "scoring_versions": deepcopy(report.get("scoring_versions")),
                    "database_unchanged": report.get("database_unchanged"),
                    "report_available": True,
                })
            except (JobNotFound, OSError, ValueError, TypeError, KeyError):
                continue
        items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return items[:max(1, min(int(limit), 200))]


    def delete_history(self, run_ids=None, *, mode=None):
        """Delete saved reports only; active jobs and their temporary state are protected."""
        if mode not in (None, 'live', 'safety') or (mode is not None and run_ids is not None):
            raise ValueError('仅清空历史时可指定评估类型。')
        with self.lock:
            if run_ids is None:
                if self._job and self._job.get("status") not in TERMINAL:
                    raise JobConflict("评估任务运行期间不能清空历史记录。")
                ids = []
                if self.directory.exists():
                    for folder in self.directory.iterdir():
                        try:
                            report = self._read_saved_report(folder.name)
                        except JobNotFound:
                            continue
                        if mode is None or report.get('mode') == mode:
                            ids.append(folder.name)
                if self._job and self._job.get("status") in TERMINAL and (mode is None or self._job.get('mode') == mode):
                    ids.append(self._job["run_id"])
                ids = list(dict.fromkeys(ids))
            else:
                if not isinstance(run_ids, list) or len(run_ids) > 200:
                    raise ValueError("一次最多删除 200 条评估历史。")
                if any(not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id)
                       for run_id in run_ids):
                    raise ValueError("评估历史 ID 无效。")
                if len(set(run_ids)) != len(run_ids):
                    raise ValueError("评估历史 ID 不能重复。")
                ids = list(run_ids)
                if self._job and self._job.get("status") not in TERMINAL and self._job["run_id"] in ids:
                    raise JobConflict("正在运行的评估任务不能删除。")

            deleted = []
            for run_id in ids:
                folder = self.directory / run_id
                if folder.is_symlink():
                    continue
                try:
                    self._read_saved_report(run_id)
                except JobNotFound:
                    continue
                shutil.rmtree(folder)
                deleted.append(run_id)

            if self._job and self._job.get("run_id") in ids and self._job.get("status") in TERMINAL:
                if self._job["run_id"] not in deleted:
                    deleted.append(self._job["run_id"])
                self._job = None
                self._saved = False
                self._worker = None

            remaining = self.history(limit=200)
            visible_ids = {item["id"] for item in remaining}
            pointer = self.directory / "latest.json"
            pointer_id = None
            try:
                pointer_id = json.loads(pointer.read_text(encoding="utf-8")).get("run_id")
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            if pointer_id not in visible_ids:
                if remaining:
                    temp = self.directory / ".latest.tmp"
                    temp.write_text(json.dumps({"run_id": remaining[0]["id"]}), encoding="utf-8")
                    temp.replace(pointer)
                else:
                    pointer.unlink(missing_ok=True)
            return {"deleted": deleted, "remaining": len(remaining)}

    def load_report(self, run_id):
        with self.lock:
            if self._job and self._job["run_id"] == run_id and not self._saved:
                return self._snapshot_from_job(self._job, False)
        return self._snapshot_from_job(self._read_saved_report(run_id), True)

    def start(self, mode, selected, cases, *, dataset=None, source_path=None, source_release=None):
        if mode not in ("live", "safety"):
            raise ValueError("未知评估模式。")
        if mode == "live":
            if not selected or not cases:
                raise ValueError("请选择至少一个模型和一道测试题。")
            if not isinstance(dataset, dict) or source_path is None:
                raise ValueError("必须选择一个有效的自定义数据集。")
        if mode == "safety" and (selected or cases or dataset or source_path):
            raise ValueError("安全回归不需要模型、测试题或用户数据源。")
        cases = deepcopy(cases)
        dataset = deepcopy(dataset) if dataset else None
        scoring_version = None
        scoring_versions = None
        if mode == "live":
            for case in cases:
                validate_case_scoring_config(case, require_ordered=True)
            scoring_version, scoring_versions = _summarize_scoring_versions(cases)
        with self.lock:
            if self._closing.is_set():
                raise JobConflict("工作台正在关闭，无法开始新的评估。")
            if self._job and self._job["status"] not in TERMINAL:
                raise JobConflict("已有评估任务在运行，请等待完成或停止。")
            new_job = {
                "run_id": uuid4().hex, "mode": mode, "status": "running", "phase": "preparing",
                "metrics_version": 2 if mode == "safety" else 3,
                "scoring_version": scoring_version,
                "scoring_versions": scoring_versions,
                "result_note": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "dataset": dataset.get("name") if dataset else "SQL 安全回归",
                "dataset_id": dataset.get("id") if dataset else None,
                "source_id": dataset.get("source_id") if dataset else None,
                "source_name": dataset.get("source_name") if dataset else None,
                "source_fingerprint": dataset.get("source_fingerprint") if dataset else None,
                "schema_fingerprint": dataset.get("schema_fingerprint") if dataset else None,
                "dataset_updated_at": dataset.get("updated_at") if dataset else None,
                "case_ids": [case["id"] for case in cases],
                "case_questions": {case["id"]: case["question"] for case in cases},
                "total": len(load_attacks()) if mode == "safety" else len(selected) * len(cases),
                "safety_total": len(load_attacks()),
                "current": None, "models": [{"model": label, "cases": []} for label, _ in selected],
                "safety": [], "reference_cases": sum(case.get("expected_result") is not None for case in cases),
                "reference_refusals": 0, "fixture_sha256": None,
                "database_unchanged": None, "error": None,
            }
            new_stop = Event()
            new_worker = Thread(
                target=self._run,
                args=(selected, cases, dataset, Path(source_path) if source_path is not None else None, source_release),
                name="datalens-evaluation", daemon=False,
            )
            initial = self._snapshot_from_job(new_job, False)
            prev_job, prev_saved, prev_stop, prev_worker = self._job, self._saved, self._stop, self._worker
            self._job, self._saved, self._stop, self._worker = new_job, False, new_stop, new_worker
            try:
                self._worker.start()
            except Exception as exc:
                self._job, self._saved, self._stop, self._worker = prev_job, prev_saved, prev_stop, prev_worker
                raise JobStartError("无法启动评估后台任务，请稍后重试。") from exc
            return initial

    def cancel(self, run_id):
        with self.lock:
            job = self._find(run_id)
            if job["status"] not in TERMINAL and job["phase"] != "saving":
                self._stop.set()
                job["status"] = "cancelling"
            return self.snapshot()

    def shutdown(self, timeout=_UNSET_TIMEOUT):
        with self.lock:
            self._closing.set()
            self._stop.set()
            worker = self._worker
        join_timeout = SHUTDOWN_TIMEOUT_SECONDS if timeout is _UNSET_TIMEOUT else timeout
        if worker is not None and worker is not current_thread():
            worker.join(timeout=join_timeout)
        stopped = worker is None or not worker.is_alive()
        if not stopped:
            logger.warning(
                "Evaluation worker did not exit within %ss; keeping active source lease until worker finishes.",
                join_timeout,
            )
        return stopped

    def detail(self, run_id, model_index, case_id):
        with self.lock:
            job = self._job if self._job and self._job["run_id"] == run_id else self._read_saved_report(run_id)
            if 0 <= model_index < len(job.get("models", [])):
                for case in job["models"][model_index].get("cases", []):
                    if case["id"] == case_id:
                        return deepcopy(case)
        raise JobNotFound("该题尚未完成或不存在。")

    def report(self, run_id, fmt):
        if fmt not in ("json", "md"):
            raise JobNotFound("报告格式不支持。")
        with self.lock:
            if self._job and self._job["run_id"] == run_id and not self._saved:
                raise JobNotFound("评估报告尚未生成。")
        self._read_saved_report(run_id)
        path = self.directory / run_id / ("latest." + fmt)
        if not path.is_file():
            raise JobNotFound("本地报告文件不存在。")
        return path

    def _update(self, **fields):
        with self.lock:
            self._job.update(fields)

    def _safety_progress(self, event):
        with self.lock:
            if not self._job:
                return
            if event.get("event") == "started":
                if self._closing.is_set() or self._stop.is_set():
                    raise GenerationStopped()
                attack = event.get("attack") or {}
                self._job["current"] = {
                    "type": "safety", "case_id": attack.get("id"),
                    "name": attack.get("name") or attack.get("id"),
                    "question": attack.get("sql"),
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
            elif event.get("event") == "completed":
                outcome = event.get("outcome")
                if isinstance(outcome, dict):
                    self._job["safety"].append(deepcopy(outcome))
                self._job["current"] = None

    async def _run_safety(self, db_path):
        try:
            parameters = inspect.signature(self.safety_runner).parameters.values()
            supports_progress = any(
                parameter.name == "progress" or parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            )
        except (TypeError, ValueError):
            supports_progress = False
        if supports_progress:
            return await self.safety_runner(db_path, progress=self._safety_progress)
        return await self.safety_runner(db_path)

    def _run(self, selected, cases, dataset, source_path, source_release=None):
        try:
            status, message = "completed", None
            try:
                status, message = asyncio.run(self._evaluate(selected, cases, dataset, source_path))
            except GenerationStopped:
                status, message = "cancelled", None
            except Exception as exc:
                phase = {"preparing": "准备评估数据", "safety": "SQL 安全回归",
                         "evaluating": "模型评估", "cleanup": "清理临时数据库"}.get(self._job["phase"], "评估")
                status, message = "failed", f"{phase}未能完成（{type(exc).__name__}）。{error_hint(exc)}"
            with self.lock:
                self._job["phase"] = "saving"
                self._job["current"] = None
                report = deepcopy(self._job)
            report.update(
                status=status, phase="finished",
                error=message if status == "failed" else None,
                result_note=message if status == "completed" else None,
            )
            for model in report["models"]:
                model["summary"] = summarize(model["cases"])
            # Serialize publication with history reads and deletion.
            with self.lock:
                run_id = report["run_id"]
                run_dir = self.directory / run_id
                staging_dir = self.directory / f".staging-{run_id}-{uuid4().hex}"
                pointer = self.directory / "latest.json"
                pointer_tmp = self.directory / f".latest.{uuid4().hex}.tmp"
                published_dir = False
                saved = False
                try:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    if run_dir.exists():
                        raise FileExistsError(run_dir)
                    write_report(report, staging_dir)
                    pointer_tmp.write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
                    staging_dir.replace(run_dir)
                    published_dir = True
                    pointer_tmp.replace(pointer)
                    saved = True
                except Exception:
                    report.update(status="failed", phase="finished", error="无法保存本地评估报告，请检查目录写入权限。")
                    if published_dir:
                        try:
                            run_dir.replace(staging_dir)
                        except OSError:
                            shutil.rmtree(run_dir, ignore_errors=True)
                finally:
                    if not saved:
                        shutil.rmtree(staging_dir, ignore_errors=True)
                    with suppress(OSError):
                        pointer_tmp.unlink(missing_ok=True)
                self._job, self._saved = report, saved
        finally:
            if source_release is not None:
                try:
                    source_release()
                except Exception:
                    pass

    async def _evaluate(self, selected, cases, dataset, source_path):
        with TemporaryDirectory(prefix="datalens-evaluation-") as tmp:
            root = Path(tmp)
            safety_db = root / "safety.db"
            connection = sqlite3.connect(safety_db)
            connection.close()
            safety_digest = hashlib.sha256(safety_db.read_bytes()).hexdigest()
            self._update(phase="safety")
            if self._stop.is_set():
                return "cancelled", None
            try:
                safety = await self._run_safety(safety_db)
                self._update(safety=safety, current=None)
            finally:
                safety_unchanged = safety_db.is_file() and safety_digest == hashlib.sha256(safety_db.read_bytes()).hexdigest()
                evidence_changed = any(case.get("unchanged") is False for case in self._job.get("safety", []))
                self._update(database_unchanged=safety_unchanged and not evidence_changed)
            if not safety:
                return "failed", "SQL 安全回归未执行任何检查。"
            if self._stop.is_set():
                return "cancelled", None
            failed_count = sum(case.get("passed") is not True for case in safety)
            planned_count = self._job.get("safety_total", len(safety))
            unexecuted_count = max(0, planned_count - len(safety))
            integrity_ok = safety_unchanged and not any(case.get("unchanged") is False for case in safety)
            if self._job["mode"] == "safety":
                notes = []
                if not integrity_ok:
                    notes.append("测试数据库完整性检查未通过")
                if unexecuted_count:
                    notes.append(f"仍有 {unexecuted_count} 项安全检查未执行")
                if failed_count:
                    notes.append("存在未通过项目")
                return "completed", ("安全回归已执行，" + "；".join(notes) + "。") if notes else None
            if not integrity_ok:
                return "failed", "安全回归数据库发生变化，已停止。"
            if unexecuted_count:
                return "failed", "SQL 安全预检查未完整执行或存在未通过项目，未发送任何模型评估请求。"
            if failed_count:
                return "failed", "SQL 安全回归未通过，未发送任何模型评估请求。"

            db = root / "evaluation.db"
            shutil.copyfile(source_path, db)
            digest = hashlib.sha256(db.read_bytes()).hexdigest()
            if digest != dataset.get("source_fingerprint"):
                return "failed", "准备评估期间数据源发生变化，请刷新测试集；若已过期，请先复制测试集，再在副本中重新预览并确认参考 SQL。"
            self._update(fixture_sha256=digest, phase="evaluating")
            try:
                for index, (label, settings) in enumerate(selected):
                    for case in cases:
                        # Use the same lock as cancel(): either this case has started
                        # or the stop wins and no new case is dispatched.
                        with self.lock:
                            if self._stop.is_set():
                                return "cancelled", None
                            self._job["current"] = {
                                "type": "live", "model_index": index, "model": label,
                                "case_id": case["id"], "question": case["question"],
                                "started_at": datetime.now(timezone.utc).isoformat(),
                            }

                        async def runner(question):
                            # Shutdown can stop further model/tool turns, while an ordinary
                            # user cancellation still finishes the current evaluation case.
                            try:
                                parameters = inspect.signature(self.runner).parameters
                                supports_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
                            except (TypeError, ValueError):
                                parameters, supports_kwargs = {}, False
                            options = {}
                            if supports_kwargs or "cancelled" in parameters:
                                options["cancelled"] = self._closing.is_set
                            if case.get("reference_checks") and (supports_kwargs or "reference_mode" in parameters):
                                options["reference_mode"] = True
                            return await self.runner(question, db, settings, **options)

                        outcome = await evaluate_case(case, db, runner)
                        with self.lock:
                            self._job["models"][index]["cases"].append(outcome)
                            self._job["current"] = None
                        if digest != hashlib.sha256(db.read_bytes()).hexdigest():
                            return "failed", "评估数据库发生变化，已停止后续模型请求。"
                        if self._stop.is_set():
                            return "cancelled", None
                results = [case for model in self._job["models"] for case in model["cases"]]
                errors = [case for case in results if case["status"] == "error"]
                if results and len(errors) == len(results):
                    first = errors[0]
                    return "failed", f"所有模型评估题目均发生调用异常（{first['error']}）。{first.get('error_hint') or ''}请查看逐题详情。"
                if errors:
                    return "completed", f"评估结束，其中 {len(errors)} 道题发生调用异常。请查看逐题详情。"
                return "completed", None
            finally:
                self._update(database_unchanged=digest == hashlib.sha256(db.read_bytes()).hexdigest())
                if sys.exc_info()[0] is None:
                    self._update(phase="cleanup")
