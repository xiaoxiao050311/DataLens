"""Single-worker local web evaluation, independent from chat history and models.

Only the worker owns the temporary database. Cancellation is cooperative:
the current model call completes before the next case is skipped.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import inspect
import hashlib
import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
from uuid import uuid4

from ..ecommerce import build_demo_database
from . import DATASET_VERSION, evaluate_case, reference_result, summarize, write_report, error_hint, load_attacks

TERMINAL = frozenset(("completed", "failed", "cancelled"))
MAX_MODELS_PER_RUN = 4


class JobConflict(RuntimeError):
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
        self._worker = None
        self._saved = False
        self._restore()

    def _restore(self):
        # A missing/corrupt local report should not prevent the main app starting.
        try:
            run_id = json.loads((self.directory / "latest.json").read_text(encoding="utf-8"))["run_id"]
            if not isinstance(run_id, str) or len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
                return
            path = self.directory / run_id / "latest.json"
            if path.stat().st_size > 50_000_000:
                return
            report = json.loads(path.read_text(encoding="utf-8"))
            if report["run_id"] == run_id and report["status"] in TERMINAL:
                self._job = report
                self._saved = True
                self.snapshot()  # validate the public projection
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            self._job, self._saved = None, False

    def _read_saved_report(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise JobNotFound("评估任务不存在。")
        path = self.directory / run_id / "latest.json"
        try:
            if path.stat().st_size > 50_000_000:
                raise JobNotFound("评估报告超过读取限制。")
            report = json.loads(path.read_text(encoding="utf-8"))
        except JobNotFound:
            raise
        except (OSError, ValueError, TypeError):
            raise JobNotFound("评估报告不存在或无法读取。") from None
        if report.get("run_id") != run_id or report.get("status") not in TERMINAL:
            raise JobNotFound("评估报告不存在或尚未完成。")
        return report

    def _find(self, run_id):
        if not self._job or self._job["run_id"] != run_id:
            raise JobNotFound("评估任务不存在，请刷新页面。")
        return self._job

    @staticmethod
    def _snapshot_from_job(job, saved):
        models = []
        brief_fields = ("id", "category", "question", "status", "passed",
                        "executed", "execution_accuracy", "answer_accuracy",
                        "refusal_accuracy", "repair_within_budget", "duration_ms", "error", "error_hint")
        for model in job.get("models", []):
            results = model.get("cases", [])
            models.append({"model": model.get("model", "未知模型"),
                           "summary": model.get("summary") or summarize(results),
                           "cases": [{key: row.get(key) for key in brief_fields} for row in results]})
        completed = (len(job.get("safety", [])) if job.get("mode") == "safety"
                     else sum(len(model["cases"]) for model in models))
        return deepcopy({
            "id": job["run_id"], "mode": job["mode"], "status": job["status"],
            "phase": job.get("phase", "finished"), "created_at": job["created_at"],
            "dataset": job["dataset"], "case_ids": job.get("case_ids", []),
            "progress": {"completed": completed, "total": job.get("total", completed)},
            "current": job.get("current"), "models": models, "safety": job.get("safety", []),
            "reference_cases": job.get("reference_cases", 0),
            "reference_refusals": job.get("reference_refusals", 0),
            "database_unchanged": job.get("database_unchanged"),
            "error": job.get("error"), "report_available": saved,
        })

    def snapshot(self):
        with self.lock:
            if not self._job:
                return None
            return self._snapshot_from_job(self._job, self._saved)

    def history(self, limit=100):
        """Return bounded summaries of persisted reports, newest first."""
        if not self.directory.exists():
            return []
        items = []
        for folder in self.directory.iterdir():
            if not folder.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", folder.name):
                continue
            try:
                report = self._read_saved_report(folder.name)
                models = report.get("models", [])
                items.append({
                    "id": report["run_id"], "mode": report["mode"], "status": report["status"],
                    "created_at": report["created_at"], "dataset": report.get("dataset"),
                    "models": [{"model": model.get("model", "未知模型"),
                                "summary": model.get("summary") or summarize(model.get("cases", []))}
                               for model in models],
                    "case_count": len(report.get("case_ids", [])),
                    "completed": sum(len(model.get("cases", [])) for model in models),
                    "safety_count": len(report.get("safety", [])),
                    "database_unchanged": report.get("database_unchanged"),
                    "report_available": True,
                })
            except (JobNotFound, OSError, ValueError, TypeError, KeyError):
                continue
        items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return items[:max(1, min(int(limit), 200))]

    def load_report(self, run_id):
        """Load one historical report without replacing the active in-memory job."""
        with self.lock:
            if self._job and self._job["run_id"] == run_id:
                return self._snapshot_from_job(self._job, self._saved)
        report = self._read_saved_report(run_id)
        return self._snapshot_from_job(report, True)

    def start(self, mode, selected, cases):
        if mode not in ("live","safety"):
            raise ValueError("未知评估模式。")
        if mode == "live" and (not 1 <= len(selected) <= MAX_MODELS_PER_RUN or not cases):
            raise ValueError("请选择 1–4 个模型和至少一道题。")
        if mode == "safety" and (selected or cases):
            raise ValueError("安全回归不需要模型或测试题。")
        with self.lock:
            if self._job and self._job["status"] not in TERMINAL:
                raise JobConflict("已有评估任务在运行，请等待完成或停止。")
            self._job = {"run_id":uuid4().hex, "mode":mode, "status":"running", "phase":"preparing",
                         "created_at":datetime.now(timezone.utc).isoformat(), "dataset":DATASET_VERSION,
                         "case_ids":[c["id"] for c in cases], "total":len(load_attacks()) if mode == "safety" else len(selected)*len(cases),
                         "current":None, "models":[{"model":label,"cases":[]} for label,_ in selected],
                         "safety":[], "reference_cases":0, "reference_refusals":0,
                         "fixture_sha256":None, "database_unchanged":None, "error":None}
            self._saved = False
            self._stop = Event()
            self._worker = Thread(target=self._run, args=(selected, cases),
                                  name="sales-studio-evaluation", daemon=True)
            initial = self.snapshot()
            self._worker.start()
            return initial

    def cancel(self, run_id):
        with self.lock:
            job = self._find(run_id)
            if job["status"] not in TERMINAL and job["phase"] != "saving":
                self._stop.set()
                job["status"] = "cancelling"
            return self.snapshot()

    def shutdown(self):
        with self.lock:
            self._stop.set()

    def detail(self, run_id, model_index, case_id):
        with self.lock:
            if self._job and self._job["run_id"] == run_id:
                job = self._job
            else:
                job = self._read_saved_report(run_id)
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
                attack = event.get("attack") or {}
                self._job["current"] = {
                    "type": "safety", "case_id": attack.get("id"),
                    "question": attack.get("sql"),
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
            elif event.get("event") == "completed":
                outcome = event.get("outcome")
                if isinstance(outcome, dict):
                    self._job["safety"].append(deepcopy(outcome))
                self._job["current"] = None

    def _run(self, selected, cases):
        status, message = "completed", None
        try:
            status, message = asyncio.run(self._evaluate(selected,cases))
        except Exception as exc:
            phase = {"preparing": "准备评估数据", "safety": "SQL 安全回归",
                     "evaluating": "模型评估", "cleanup": "清理临时数据库"}.get(self._job["phase"], "评估")
            status, message = "failed", f"{phase}未能完成（{type(exc).__name__}）。{error_hint(exc)}"
        # Persist evidence before advertising download readiness. Only this
        # worker can replace the latest pointer; each run has its own files.
        with self.lock:
            self._job["phase"] = "saving"
            self._job["current"] = None
            report = deepcopy(self._job)
        report.update(status=status, phase="finished", error=message)
        for model in report["models"]:
            model["summary"] = summarize(model["cases"])
        try:
            write_report(report,self.directory / report["run_id"])
            pointer = self.directory / ".latest.tmp"
            pointer.write_text(json.dumps({"run_id":report["run_id"]}),encoding="utf-8")
            pointer.replace(self.directory / "latest.json")
            saved = True
        except (OSError, ValueError, TypeError):
            saved = False
            report.update(status="failed",error="无法保存本地评估报告，请检查目录写入权限。")
        with self.lock:
            self._job, self._saved = report, saved

    async def _evaluate(self, selected, cases):
        with TemporaryDirectory(prefix="sales-studio-web-eval-") as tmp:
            db = build_demo_database(Path(tmp) / "ecommerce.db")
            digest = hashlib.sha256(db.read_bytes()).hexdigest()
            self._update(fixture_sha256=digest)
            try:
                for case in cases:
                    if case.get("sql"):
                        reference_result(db,case["sql"])
                self._update(reference_cases=sum(bool(c.get("sql")) for c in cases),
                             reference_refusals=sum(not c.get("sql") for c in cases),phase="safety")
                if self._stop.is_set():
                    return "cancelled",None
                try:
                    parameters = inspect.signature(self.safety_runner).parameters.values()
                    supports_progress = any(
                        parameter.name == "progress" or parameter.kind == inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters
                    )
                except (TypeError, ValueError):
                    supports_progress = False
                if supports_progress:
                    safety = await self.safety_runner(db, progress=self._safety_progress)
                else:
                    safety = await self.safety_runner(db)
                self._update(safety=safety, current=None)
                if not safety or not all(c.get("passed") is True for c in safety):
                    return "failed","SQL 安全回归未通过，未发送任何模型评估请求。"
                if digest != hashlib.sha256(db.read_bytes()).hexdigest():
                    return "failed","安全回归后评估数据库发生变化，已停止。"
                if self._stop.is_set():
                    return "cancelled",None
                self._update(phase="evaluating")
                for index, (label, settings) in enumerate(selected):
                    for case in cases:
                        if self._stop.is_set():
                            return "cancelled",None
                        self._update(current={"type":"live","model_index":index,"model":label,
                                              "case_id":case["id"],"question":case["question"],
                                              "started_at":datetime.now(timezone.utc).isoformat()})
                        async def runner(question):
                            return await self.runner(question,db,settings)
                        outcome = await evaluate_case(case,db,runner)
                        with self.lock:
                            self._job["models"][index]["cases"].append(outcome)
                            self._job["current"] = None
                        if digest != hashlib.sha256(db.read_bytes()).hexdigest():
                            return "failed","评估数据库发生变化，已停止后续模型请求。"
                        if self._stop.is_set():
                            return "cancelled",None
                results = [case for model in self._job["models"] for case in model["cases"]]
                errors = [case for case in results if case["status"] == "error"]
                if results and len(errors) == len(results):
                    first = errors[0]
                    return "failed", f"所有模型评估题目均发生调用异常（{first['error']}）。{first.get('error_hint') or ''}请查看逐题详情。"
                if errors:
                    return "completed", f"评估结束，其中 {len(errors)} 道题发生调用异常。请查看逐题详情。"
                return "completed",None
            finally:
                self._update(database_unchanged=digest==hashlib.sha256(db.read_bytes()).hexdigest())
                if sys.exc_info()[0] is None:
                    self._update(phase="cleanup")
