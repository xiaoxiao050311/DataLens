"""User-owned evaluation datasets and explicitly confirmed reference results.

A dataset is bound to one imported source. Reference SQL is parsed through the
same read-only allowlist as the Agent and executed with a SQLite authorizer on
a read-only connection. A preview is not a scoring baseline until the user
confirms the exact server-side result.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from ..guardrails import MAX_SQL_CHARS, SQLGuardError, check_read_only, make_read_only_authorizer
from ..sources import SourceDeleted, SourceError, SourceNotFound

MAX_DATASETS = 100
MAX_CASES = 100
MAX_NAME = 80
MAX_DESCRIPTION = 500
MAX_QUESTION = 2000
MAX_CATEGORY = 60
MAX_ROWS = 100
MAX_COLUMNS = 5
MAX_PREVIEW_COLUMNS = 20
MAX_RESULT_BYTES = 256 * 1024
PREVIEW_TTL_SECONDS = 15 * 60
_ID = re.compile(r"^[a-f0-9]{32}$")
_ANSWER_FORMATS = frozenset({"none", "scalar", "table"})


class EvaluationDatasetError(ValueError):
    """Invalid dataset, reference SQL, or evaluation case."""


class DatasetNotFound(LookupError):
    """Dataset or case does not exist."""


class DatasetStale(EvaluationDatasetError):
    """The source changed after its reference results were confirmed."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def database_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def schema_fingerprint(path: Path) -> str:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def execute_reference_sql(path: Path, sql: str) -> dict:
    """Execute one bounded SELECT with parser, authorizer, and OS read-only mode."""
    try:
        safe_sql = check_read_only(sql)
    except SQLGuardError as exc:
        message = str(exc).lower()
        if "function" in message and "not permitted" in message:
            raise EvaluationDatasetError("参考 SQL 使用了不允许的函数。") from None
        raise EvaluationDatasetError("参考 SQL 未通过只读安全检查，只允许执行单条 SELECT。") from None

    uri = Path(path).resolve().as_uri() + "?mode=ro"
    deadline = time.perf_counter() + 8
    db = sqlite3.connect(uri, uri=True, timeout=1)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if hasattr(db, "setlimit"):  # Python 3.11+; the read-only authorizer remains active on 3.10.
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 512 * 1024)
            db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_CHARS * 4)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 200)
        db.set_authorizer(make_read_only_authorizer())
        db.set_progress_handler(lambda: int(time.perf_counter() >= deadline), 1000)
        cursor = db.execute(safe_sql)
        if cursor.description is None:
            raise EvaluationDatasetError("参考 SQL 没有返回结果集，请使用 SELECT 查询。")
        columns = [str(item[0]) for item in cursor.description]
        rows = cursor.fetchmany(MAX_ROWS + 1)
        if not 1 <= len(columns) <= MAX_PREVIEW_COLUMNS:
            raise EvaluationDatasetError("预览结果最多支持 20 列。")
        if len(rows) > MAX_ROWS:
            raise EvaluationDatasetError("参考结果超过 100 行，请在 SQL 中增加筛选或聚合。")
        normalized = []
        for row in rows:
            values = []
            for value in row:
                if isinstance(value, bytes):
                    raise EvaluationDatasetError("参考结果包含二进制字段，暂不支持将其作为评分基准。")
                if isinstance(value, float) and not math.isfinite(value):
                    raise EvaluationDatasetError("参考结果包含非有限数值，无法建立可靠基准。")
                values.append(value)
            normalized.append(values)
        result = {"status": "success", "columns": columns, "rows": normalized, "truncated": False}
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_RESULT_BYTES:
            raise EvaluationDatasetError("参考结果超过保存限制，请减少查询结果。")
        return result
    except EvaluationDatasetError:
        raise
    except sqlite3.Error as exc:
        message = str(exc)
        if "not authorized" in message.lower() or "authorization denied" in message.lower():
            raise EvaluationDatasetError("参考 SQL 被只读安全策略拒绝。") from None
        if "interrupted" in message.lower():
            raise EvaluationDatasetError("参考 SQL 超过 8 秒执行限制，请缩小查询范围。") from None
        raise EvaluationDatasetError("参考 SQL 执行失败，请检查表名、字段名和查询语法。") from None
    finally:
        db.close()


class EvaluationDatasetStore:
    """Atomic JSON persistence for user-authored test sets and confirmed baselines."""

    def __init__(self, root: Path, sources):
        self.root = Path(root)
        self.sources = sources
        self.lock = RLock()
        self._previews: dict[str, dict] = {}

    def _path(self, dataset_id: str) -> Path:
        if not isinstance(dataset_id, str) or not _ID.fullmatch(dataset_id):
            raise DatasetNotFound("自定义测试集不存在。")
        return self.root / f"{dataset_id}.json"

    def _read(self, dataset_id: str) -> dict:
        path = self._path(dataset_id)
        try:
            if path.stat().st_size > 5 * 1024 * 1024:
                raise EvaluationDatasetError("测试集文件超过读取限制。")
            data = json.loads(path.read_text(encoding="utf-8"))
        except EvaluationDatasetError:
            raise
        except (OSError, ValueError, TypeError):
            raise DatasetNotFound("自定义测试集不存在或无法读取。") from None
        if (
            not isinstance(data, dict)
            or data.get("id") != dataset_id
            or not isinstance(data.get("source_id"), str)
            or not _ID.fullmatch(data.get("source_id", ""))
            or not isinstance(data.get("name"), str)
            or not isinstance(data.get("cases"), list)
            or len(data["cases"]) > MAX_CASES
            or not isinstance(data.get("source_fingerprint"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", data["source_fingerprint"])
            or not isinstance(data.get("schema_fingerprint"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", data["schema_fingerprint"])
            or any(
                not isinstance(case, dict)
                or not isinstance(case.get("id"), str)
                or not _ID.fullmatch(case.get("id", ""))
                or not isinstance(case.get("question"), str)
                for case in data["cases"]
            )
        ):
            raise EvaluationDatasetError("测试集文件结构无效。")
        return data

    def _write(self, dataset: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(dataset["id"])
        temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
        try:
            payload = json.dumps(dataset, ensure_ascii=False, indent=2, allow_nan=False)
            if len(payload.encode("utf-8")) > 5 * 1024 * 1024:
                raise EvaluationDatasetError("测试集超过 5 MiB 保存限制。")
            temp.write_text(payload, encoding="utf-8")
            temp.replace(path)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _resolve_current(self, dataset: dict):
        try:
            path, meta = self.sources.resolve(dataset["source_id"], allow_archived=True)
        except (SourceError, SourceNotFound):
            raise EvaluationDatasetError("绑定的数据源已不存在，不能继续使用该测试集。") from None
        if meta.get("archived"):
            raise EvaluationDatasetError("绑定的数据源已归档，不能创建或运行评估。")
        try:
            file_digest = database_fingerprint(path)
            schema_digest = schema_fingerprint(path)
        except (OSError, sqlite3.Error):
            raise EvaluationDatasetError("绑定的数据源不可读或已损坏。") from None
        if (file_digest != dataset.get("source_fingerprint")
                or schema_digest != dataset.get("schema_fingerprint")):
            raise DatasetStale("数据源内容或结构已变化，原参考结果已过期。请先复制测试集，再在副本中重新预览并确认参考 SQL。")
        return path, meta, file_digest, schema_digest

    def _decorate(self, dataset: dict) -> dict:
        result = deepcopy(dataset)
        cases = result.get("cases", [])
        result["case_count"] = len(cases)
        result["needs_confirmation_count"] = sum(
            bool(case.get("needs_confirmation")
                 or (case.get("reference_sql") and case.get("expected_result") is None))
            for case in cases
        )
        result["confirmed_count"] = sum(
            not case.get("needs_confirmation") and bool(case.get("reference_sql"))
            and case.get("expected_result") is not None
            for case in cases
        )
        result["exploration_count"] = sum(
            not case.get("needs_confirmation") and not case.get("reference_sql")
            and case.get("expected_result") is None
            for case in cases
        )
        result["stale"] = False
        result["source_archived"] = False
        result["source_deleted"] = False
        result["source_available"] = True
        try:
            with self.sources.lease(result["source_id"], allow_archived=True, purpose="dataset_read") as (path, meta):
                result["source_archived"] = bool(meta.get("archived"))
                result["source_name"] = meta.get("name", result.get("source_name"))
                if not result["source_archived"]:
                    result["stale"] = (
                        database_fingerprint(path) != result.get("source_fingerprint")
                        or schema_fingerprint(path) != result.get("schema_fingerprint")
                    )
        except SourceDeleted as exc:
            result["source_deleted"] = True
            result["source_name"] = exc.meta.get("name") or result.get("source_name")
            result["source_available"] = False
            result["stale"] = True
        except (SourceError, SourceNotFound, OSError, sqlite3.Error):
            result["source_available"] = False
            result["stale"] = True
        return result

    def list(self) -> list[dict]:
        with self.lock:
            if not self.root.exists():
                return []
            items = []
            for path in self.root.glob("*.json"):
                if not _ID.fullmatch(path.stem):
                    continue
                try:
                    dataset = self._read(path.stem)
                    item = self._decorate(dataset)
                    item.pop("cases", None)
                    items.append(item)
                except (DatasetNotFound, EvaluationDatasetError, OSError, ValueError, TypeError, KeyError):
                    continue
            items.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            return items[:MAX_DATASETS]

    def get(self, dataset_id: str) -> dict:
        with self.lock:
            return self._decorate(self._read(dataset_id))

    @staticmethod
    def _clean_text(value, label, maximum, *, required=False):
        if not isinstance(value, str):
            raise EvaluationDatasetError(f"{label}格式不正确。")
        value = value.strip()
        if required and not value:
            raise EvaluationDatasetError(f"请填写{label}。")
        if len(value) > maximum:
            raise EvaluationDatasetError(f"{label}不能超过 {maximum} 个字符。")
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise EvaluationDatasetError(f"{label}包含无效字符。")
        return value

    def create(self, source_id: str, name: str, description: str = "") -> dict:
        name = self._clean_text(name, "测试集名称", MAX_NAME, required=True)
        description = self._clean_text(description, "测试集说明", MAX_DESCRIPTION)
        with self.lock:
            if len(self.list()) >= MAX_DATASETS:
                raise EvaluationDatasetError("最多保存 100 个自定义测试集。")
            try:
                with self.sources.lease(source_id, purpose="dataset") as (path, meta):
                    dataset = {
                        "id": uuid4().hex, "name": name, "description": description,
                        "source_id": source_id, "source_name": meta.get("name", "用户数据源"),
                        "source_fingerprint": database_fingerprint(path),
                        "schema_fingerprint": schema_fingerprint(path),
                        "cases": [], "created_at": _now(), "updated_at": _now(),
                    }
                    self._write(dataset)
                    return self._decorate(dataset)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再创建测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("请选择一个有效且未归档的数据源。") from None

    def source_dependencies(self, source_id: str) -> dict:
        """Count persisted test sets that remain as historical records after source deletion."""
        names = []
        if not self.root.exists():
            return {"count": 0, "names": names}
        for path in self.root.glob("*.json"):
            if not _ID.fullmatch(path.stem):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") == path.stem and data.get("source_id") == source_id:
                    names.append(data.get("name") or "未命名测试集")
            except (OSError, ValueError, TypeError):
                continue
        return {"count": len(names), "names": names}

    def invalidate_source_previews(self, source_id: str) -> None:
        with self.lock:
            self._previews = {
                key: value for key, value in self._previews.items()
                if value.get("source_id") != source_id
            }


    def duplicate(self, dataset_id: str, name: str | None = None) -> dict:
        """Copy a set onto the current source version; stale baselines require re-confirmation."""
        with self.lock:
            original = self._read(dataset_id)
            if len(self.list()) >= MAX_DATASETS:
                raise EvaluationDatasetError("最多保存 100 个自定义测试集。")
            try:
                with self.sources.lease(original["source_id"], purpose="dataset") as (path, meta):
                    current_file = database_fingerprint(path)
                    current_schema = schema_fingerprint(path)
                    stale = (
                        current_file != original.get("source_fingerprint")
                        or current_schema != original.get("schema_fingerprint")
                    )
                    cloned_name = name
                    if cloned_name is None:
                        cloned_name = (original["name"][:75] + " 副本").strip()
                    cloned_name = self._clean_text(cloned_name, "测试集名称", MAX_NAME, required=True)
                    cloned = {
                        "id": uuid4().hex, "name": cloned_name,
                        "description": original.get("description", ""),
                        "source_id": original["source_id"],
                        "source_name": meta.get("name", original.get("source_name")),
                        "source_fingerprint": current_file,
                        "schema_fingerprint": current_schema,
                        "cases": [], "created_at": _now(), "updated_at": _now(),
                    }
                    for old_case in original.get("cases", []):
                        case = deepcopy(old_case)
                        case["id"] = uuid4().hex
                        if stale and case.get("reference_sql"):
                            case["expected_result"] = None
                            case["confirmed_at"] = None
                            case["needs_confirmation"] = True
                        else:
                            case["needs_confirmation"] = False
                        cloned["cases"].append(case)
                    self._write(cloned)
                    return self._decorate(cloned)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能复制这个测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("原测试集绑定的数据源不可用或已归档。") from None

    def update(self, dataset_id: str, *, name=None, description=None) -> dict:
        with self.lock:
            dataset = self._read(dataset_id)
            if name is not None:
                dataset["name"] = self._clean_text(name, "测试集名称", MAX_NAME, required=True)
            if description is not None:
                dataset["description"] = self._clean_text(description, "测试集说明", MAX_DESCRIPTION)
            if name is None and description is None:
                raise EvaluationDatasetError("没有提供需要修改的内容。")
            dataset["updated_at"] = _now()
            self._write(dataset)
            return self._decorate(dataset)

    def delete(self, dataset_id: str) -> bool:
        with self.lock:
            path = self._path(dataset_id)
            if not path.is_file():
                raise DatasetNotFound("自定义测试集不存在。")
            path.unlink()
            self._previews = {key: value for key, value in self._previews.items()
                              if value.get("dataset_id") != dataset_id}
            return True

    def preview(self, dataset_id: str, question: str, reference_sql: str) -> dict:
        question = self._clean_text(question, "测试问题", MAX_QUESTION, required=True)
        if not isinstance(reference_sql, str) or not reference_sql.strip() or len(reference_sql) > MAX_SQL_CHARS:
            raise EvaluationDatasetError("请填写不超过 16,384 个字符的参考 SQL。")
        with self.lock:
            dataset = self._read(dataset_id)
            try:
                with self.sources.lease(dataset["source_id"], purpose="reference_sql"):
                    path, meta, file_digest, schema_digest = self._resolve_current(dataset)
                    result = execute_reference_sql(path, reference_sql)
                    self._resolve_current(dataset)
                    preview_id = uuid4().hex
                    self._previews[preview_id] = {
                        "dataset_id": dataset_id, "source_id": dataset["source_id"],
                        "source_fingerprint": file_digest, "schema_fingerprint": schema_digest,
                        "question": question, "reference_sql": reference_sql.strip(),
                        "expected_result": result, "created_at": time.time(),
                    }
                    self._expire_previews()
                    return {
                        "preview_id": preview_id, "question": question,
                        "reference_sql": reference_sql.strip(), "expected_result": result,
                        "source_name": meta.get("name", dataset.get("source_name")),
                        "source_fingerprint": file_digest, "schema_fingerprint": schema_digest,
                        "requires_confirmation": True,
                    }
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再预览参考 SQL。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None

    def _expire_previews(self):
        now = time.time()
        self._previews = {
            key: value for key, value in self._previews.items()
            if now - value["created_at"] <= PREVIEW_TTL_SECONDS
        }

    def confirm_case(self, dataset_id: str, preview_id: str, *, confirmed: bool,
                     category: str = "自定义", answer_format: str = "none",
                     ordered: bool = False, tolerance: float = 1e-6,
                     case_id: str | None = None) -> dict:
        if confirmed is not True:
            raise EvaluationDatasetError("请先核对参考 SQL 和实际查询结果，再明确确认。")
        category = self._clean_text(category, "题目分类", MAX_CATEGORY, required=True)
        if answer_format not in _ANSWER_FORMATS:
            raise EvaluationDatasetError("回答评分格式不受支持。")
        if answer_format != "none" and type(answer_format) is not str:
            raise EvaluationDatasetError("回答评分格式不正确。")
        if type(ordered) is not bool:
            raise EvaluationDatasetError("结果顺序配置不正确。")
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not math.isfinite(tolerance) or not 0 <= tolerance <= 1:
            raise EvaluationDatasetError("数值容差必须在 0 到 1 之间。")
        with self.lock:
            self._expire_previews()
            dataset = self._read(dataset_id)
            try:
                with self.sources.lease(dataset["source_id"], purpose="dataset"):
                    self._resolve_current(dataset)
                    preview = self._previews.get(preview_id)
                    if not preview or preview.get("dataset_id") != dataset_id:
                        raise EvaluationDatasetError("参考结果预览已过期，请重新执行预览。")
                    if (preview["source_id"] != dataset["source_id"]
                            or preview["source_fingerprint"] != dataset["source_fingerprint"]
                            or preview["schema_fingerprint"] != dataset["schema_fingerprint"]):
                        raise DatasetStale("本次预览与当前测试集版本不一致，请重新执行预览。")
                    expected_result = preview["expected_result"]
                    if not 1 <= len(expected_result["columns"]) <= MAX_COLUMNS:
                        raise EvaluationDatasetError("评分基准必须包含 1–5 列。")
                    if answer_format == "scalar" and (
                        len(expected_result["columns"]) != 1 or len(expected_result["rows"]) != 1
                    ):
                        raise EvaluationDatasetError("标量回答评分要求参考结果恰好为 1 行、1 列。")
                    if case_id is None:
                        if len(dataset["cases"]) >= MAX_CASES:
                            raise EvaluationDatasetError("每个测试集最多包含 100 道测试题。")
                        case = {"id": uuid4().hex}
                        dataset["cases"].append(case)
                    else:
                        if not _ID.fullmatch(case_id):
                            raise DatasetNotFound("测试题不存在。")
                        case = next((item for item in dataset["cases"] if item["id"] == case_id), None)
                        if case is None:
                            raise DatasetNotFound("测试题不存在。")
                    case.update({
                        "question": preview["question"], "category": category,
                        "reference_sql": preview["reference_sql"],
                        "expected_result": expected_result,
                        "answer_format": answer_format, "ordered": ordered,
                        "tolerance": float(tolerance), "confirmed_at": _now(),
                        "needs_confirmation": False,
                    })
                    dataset["updated_at"] = _now()
                    self._write(dataset)
                    self._previews.pop(preview_id, None)
                    return deepcopy(case)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再确认参考结果。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None

    def add_unscored_case(self, dataset_id: str, question: str, category: str = "自由探索") -> dict:
        question = self._clean_text(question, "测试问题", MAX_QUESTION, required=True)
        category = self._clean_text(category, "题目分类", MAX_CATEGORY, required=True)
        with self.lock:
            dataset = self._read(dataset_id)
            try:
                with self.sources.lease(dataset["source_id"], purpose="dataset"):
                    self._resolve_current(dataset)
                    if len(dataset["cases"]) >= MAX_CASES:
                        raise EvaluationDatasetError("每个测试集最多包含 100 道测试题。")
                    case = {
                        "id": uuid4().hex, "question": question, "category": category,
                        "reference_sql": None, "expected_result": None,
                        "answer_format": "none", "ordered": False, "tolerance": 1e-6,
                        "confirmed_at": None, "needs_confirmation": False,
                    }
                    dataset["cases"].append(case)
                    dataset["updated_at"] = _now()
                    self._write(dataset)
                    return deepcopy(case)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再添加测试题。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None

    def update_case(self, dataset_id: str, case_id: str, updates: dict) -> dict:
        allowed = {"question", "category", "answer_format", "ordered", "tolerance"}
        if not updates or set(updates) - allowed:
            raise EvaluationDatasetError("只允许修改问题、分类和评分选项；修改参考 SQL 必须重新预览并确认。")
        with self.lock:
            dataset = self._read(dataset_id)
            if self.sources.deleted_meta(dataset["source_id"]):
                raise EvaluationDatasetError("原数据源已永久删除，不能修改历史测试题。")
            case = next((item for item in dataset["cases"] if item["id"] == case_id), None)
            if case is None:
                raise DatasetNotFound("测试题不存在。")
            if "question" in updates:
                question = self._clean_text(updates["question"], "测试问题", MAX_QUESTION, required=True)
                if case.get("reference_sql") and question != case["question"]:
                    raise EvaluationDatasetError("修改已确认基准的问题必须重新预览并确认参考 SQL。")
                case["question"] = question
            if "category" in updates:
                case["category"] = self._clean_text(updates["category"], "题目分类", MAX_CATEGORY, required=True)
            if "answer_format" in updates:
                value = updates["answer_format"]
                if value not in _ANSWER_FORMATS or (case.get("expected_result") is None and value != "none"):
                    raise EvaluationDatasetError("当前测试题不支持该回答评分格式。")
                expected = case.get("expected_result")
                if value == "scalar" and (len(expected["columns"]) != 1 or len(expected["rows"]) != 1):
                    raise EvaluationDatasetError("标量回答评分要求参考结果恰好为 1 行、1 列。")
                case["answer_format"] = value
            if "ordered" in updates:
                if type(updates["ordered"]) is not bool:
                    raise EvaluationDatasetError("结果顺序配置不正确。")
                case["ordered"] = updates["ordered"]
            if "tolerance" in updates:
                value = updates["tolerance"]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
                    raise EvaluationDatasetError("数值容差必须在 0 到 1 之间。")
                case["tolerance"] = float(value)
            dataset["updated_at"] = _now()
            self._write(dataset)
            return deepcopy(case)

    def delete_case(self, dataset_id: str, case_id: str) -> bool:
        with self.lock:
            dataset = self._read(dataset_id)
            remaining = [item for item in dataset["cases"] if item["id"] != case_id]
            if len(remaining) == len(dataset["cases"]):
                raise DatasetNotFound("测试题不存在。")
            dataset["cases"] = remaining
            dataset["updated_at"] = _now()
            self._write(dataset)
            return True

    def prepare_run(self, dataset_id: str, case_ids: list[str]):
        if not case_ids or len(case_ids) > MAX_CASES or len(set(case_ids)) != len(case_ids):
            raise EvaluationDatasetError("请选择 1–100 道不重复的测试题。")
        with self.lock:
            dataset = self._read(dataset_id)
            try:
                with self.sources.lease(dataset["source_id"], purpose="evaluation_setup"):
                    source_path, meta, file_digest, schema_digest = self._resolve_current(dataset)
                    by_id = {case["id"]: case for case in dataset["cases"]}
                    if any(case_id not in by_id for case_id in case_ids):
                        raise EvaluationDatasetError("测试题已变化，请刷新测试集后重试。")
                    selected = [deepcopy(by_id[case_id]) for case_id in case_ids]
                    pending = [
                        case for case in selected
                        if case.get("needs_confirmation")
                        or (case.get("reference_sql") and case.get("expected_result") is None)
                    ]
                    if pending:
                        raise EvaluationDatasetError(
                            "所选测试题包含尚未重新确认的参考结果，请先预览并确认参考 SQL。"
                        )
                    snapshot = deepcopy(dataset)
                    snapshot["source_name"] = meta.get("name", dataset.get("source_name"))
                    snapshot["source_fingerprint"] = file_digest
                    snapshot["schema_fingerprint"] = schema_digest
                    return snapshot, source_path, selected
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能运行这个测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None
