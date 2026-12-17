"""E8: bounded, single-source portable backups. Never restore arbitrary files."""
from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tempfile
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .sources import SourceError
from .profiling import profile_database
from .sqlite_import import SQLITE_MAX_BYTES, SQLiteImportError, import_sqlite

MIB = 1024 * 1024
BACKUP_MAX_BYTES = 72 * MIB
LIMITS = {"manifest.json": 64 * 1024, "data.db": SQLITE_MAX_BYTES,
          "meta.json": 4 * MIB, "profile.json": 16 * MIB}
FORMAT = "datalens-source"
_LEGACY_FORMAT = "sql-analyst-source"
VERSION = 1
ROLES = {"time", "dimension", "measure", "identifier", "status", "geo", "text", "boolean", "unknown"}
AGGREGATIONS = {None, "sum", "avg", "min", "max", "count", "count_distinct"}
KINDS = {"csv", "xlsx", "db", "sqlite", "sqlite3"}


def _json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _load(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    def invalid(value):
        raise ValueError("nonfinite JSON number")
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    if not isinstance(obj, dict):
        raise ValueError("invalid object")
    return obj


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _read_db(path):
    with path.open("rb") as handle:
        data = handle.read(SQLITE_MAX_BYTES + 1)
    if len(data) > SQLITE_MAX_BYTES or data[:16] != b"SQLite format 3\x00" or data[18:20] != b"\x01\x01":
        raise SourceError("数据库超出导出限制或不是独立 SQLite 文件。")
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal")):
        raise SourceError("数据库仍有未清理日志，暂不能导出。")
    return data


def export_database(store, source_id):
    with store.lease(source_id, allow_archived=True, purpose="backup") as (path, meta):
        with store.lock:
            return _read_db(path)


def export_backup(store, source_id):
    with store.lease(source_id, allow_archived=True, purpose="backup") as (path, meta):
        with store.lock:
            # Read all three objects under the same metadata lock.
            path, meta = store.resolve(source_id, True)
            profile = store.profile(source_id)
            profile.pop("source_id", None)
            entries = {"data.db": _read_db(path), "meta.json": _json(meta), "profile.json": _json(profile)}
        for name, data in entries.items():
            if len(data) > LIMITS[name]:
                raise SourceError("数据源备份超出大小限制。")
        # Do not produce a portable backup that the current importer cannot restore.
        with tempfile.TemporaryDirectory(prefix="datalens-backup-check-") as temp:
            try:
                tables, _ = import_sqlite(Path(temp) / "data.db", entries["data.db"], lambda db, tables: None)
                _validate_metadata(meta, tables)
                _semantic_values(profile, tables)
            except (SQLiteImportError, ValueError, TypeError, KeyError) as exc:
                raise SourceError("该数据源不符合当前备份恢复校验规则，请检查数据结构。") from None
        entries["manifest.json"] = _json({
            "format": FORMAT, "version": VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "files": {name: {"size": len(data), "sha256": _digest(data)} for name, data in entries.items()},
        })
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        if output.tell() > BACKUP_MAX_BYTES:
            raise SourceError("数据源备份超过 72 MiB。")
        return output.getvalue()


def _read_backup(data):
    if not data or len(data) > BACKUP_MAX_BYTES:
        raise SourceError("请选择不超过 72 MiB 的非空备份文件。")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) != len(LIMITS) or set(i.filename for i in infos) != set(LIMITS):
                raise ValueError("unexpected or duplicate entries")
            for info in infos:
                mode = (info.external_attr >> 16) & 0o170000
                if (info.is_dir() or mode not in (0, 0o100000)
                        or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or info.file_size > LIMITS[info.filename]):
                    raise ValueError("unsupported entry")
            # Never extract paths. Only exact allowlisted members enter memory.
            entries = {}
            for name in LIMITS:
                with archive.open(name) as handle:
                    contents = handle.read(LIMITS[name] + 1)
                if len(contents) > LIMITS[name] or len(contents) != archive.getinfo(name).file_size:
                    raise ValueError("invalid entry length")
                entries[name] = contents
        manifest = _load(entries.pop("manifest.json"))
        if manifest.get("format") not in (FORMAT, _LEGACY_FORMAT) or type(manifest.get("version")) is not int or manifest["version"] != VERSION:
            raise SourceError("不支持的备份格式或版本。")
        expected = manifest.get("files")
        if not isinstance(expected, dict) or set(expected) != set(entries):
            raise ValueError("invalid manifest")
        for name, content in entries.items():
            if expected[name] != {"size": len(content), "sha256": _digest(content)}:
                raise SourceError("备份完整性校验失败，文件可能已损坏。")
        return entries["data.db"], _load(entries["meta.json"]), _load(entries["profile.json"])
    except SourceError:
        raise
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error, NotImplementedError, RecursionError, OverflowError):
        raise SourceError("备份文件无效、损坏或包含不受支持的内容。") from None


def _by_name(items):
    if not isinstance(items, list):
        raise ValueError("invalid items")
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in result:
            raise ValueError("invalid or duplicate name")
        result[item["name"]] = item
    return result


def _original_name(value):
    if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
        raise ValueError("invalid original name")
    return value


def _validate_metadata(meta, tables):
    if not isinstance(meta.get("id"), str) or not re.fullmatch(r"[a-f0-9]{32}", meta["id"]):
        raise ValueError("invalid id")
    if meta.get("kind") not in KINDS:
        raise ValueError("invalid kind")
    old = _by_name(meta.get("tables"))
    actual = _by_name(tables)
    if set(old) != set(actual):
        raise ValueError("table mismatch")
    if meta.get("table_count") != len(tables) or meta.get("row_count") != sum(t["row_count"] for t in tables):
        raise ValueError("count mismatch")
    # Keep presentation names/order only after checking the real schema.
    result = []
    for name, item in old.items():
        table = actual[name]
        columns = _by_name(item.get("columns"))
        fresh = _by_name(table["columns"])
        if list(columns) != list(fresh) or item.get("row_count") != table["row_count"]:
            raise ValueError("column mismatch")
        table["original_name"] = _original_name(item.get("original_name", name))
        for column in table["columns"]:
            prior = columns[column["name"]]
            column["original_name"] = _original_name(prior.get("original_name", column["name"]))
            if meta["kind"] in ("csv", "xlsx"):
                # Preserve the importer-declared affinity for empty or mixed numeric columns.
                declared = column["declared_type"].upper()
                if declared not in ("TEXT", "INTEGER", "REAL") or prior.get("type") != declared:
                    raise ValueError("invalid imported column type")
                column["type"] = declared
        result.append(table)
    return result


def _semantic_values(old_profile, tables):
    old = _by_name(old_profile.get("tables"))
    expected = _by_name(tables)
    if set(old) != set(expected):
        raise ValueError("profile table mismatch")
    result = {}
    for name, table in expected.items():
        columns = _by_name(old[name].get("columns"))
        if set(columns) != set(_by_name(table["columns"])):
            raise ValueError("profile column mismatch")
        for col, prior in columns.items():
            sem = prior.get("semantic")
            if not isinstance(sem, dict):
                raise ValueError("invalid semantic")
            confirmed = sem.get("confirmed") is True and sem.get("source") == "user"
            role, unit, aggregation = sem.get("role"), sem.get("unit"), sem.get("aggregation")
            if (confirmed and role not in ROLES
                    or unit is not None and (not isinstance(unit, str) or len(unit) > 32 or "\x00" in unit)
                    or aggregation not in AGGREGATIONS
                    or aggregation is not None and role != "measure"):
                raise ValueError("invalid semantic setting")
            result[(name, col)] = (confirmed, role, unit, aggregation)
    return result


def restore_backup(store, data, name=None):
    db_bytes, old_meta, old_profile = _read_backup(data)
    try:
        original_name = store.clean_name(old_meta["name"])
        requested = store.clean_name(name) if name else None
        filename = old_meta["filename"]
        if not isinstance(filename, str) or not filename or len(filename) > 255 or any(c in filename for c in "/\\\x00"):
            raise ValueError("invalid filename")
        store.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=store.root) as temp:
            directory = Path(temp) / "source"
            directory.mkdir()
            path = directory / "data.db"
            def rebuild_profile(db, validated_tables):
                validated_tables[:] = _validate_metadata(old_meta, validated_tables)
                semantics = _semantic_values(old_profile, validated_tables)
                profile = profile_database(db, validated_tables)
                for table in profile["tables"]:
                    for col in table["columns"]:
                        confirmed, role, unit, aggregation = semantics[(table["name"], col["name"])]
                        sem = col["semantic"]
                        if confirmed:
                            sem.update(role=role, status="confirmed", source="user", confirmed=True,
                                       confirmed_at=datetime.now(timezone.utc).isoformat())
                        sem["unit"] = unit
                        if sem.get("role") == "measure":
                            sem["aggregation"] = aggregation
                        else:
                            sem["aggregation"] = None
                return store._populate_measure_ranges(db, profile)

            tables, profile = import_sqlite(path, db_bytes, rebuild_profile)
            profile["signature"] = store._signature(path)
            store._write_profile(directory / "profile.json", profile)
            with store.lock:
                # Always create an independent source; old sessions remain bound to the old ID.
                names = {item["name"].casefold() for item in store.list()}
                base = requested or original_name
                chosen = base
                number = 2
                while chosen.casefold() in names:
                    suffix = f" ({number})"
                    chosen = base[:80-len(suffix)] + suffix
                    number += 1
                sid = uuid4().hex
                while (store.root / sid).exists() or store.deleted_meta(sid):
                    sid = uuid4().hex
                meta = {"id": sid, "name": chosen, "kind": old_meta["kind"], "filename": filename,
                        "created_at": datetime.now(timezone.utc).isoformat(), "archived": False,
                        "tables": tables, "table_count": len(tables), "row_count": sum(t["row_count"] for t in tables),
                        "restored_from": old_meta["id"]}
                (directory / "meta.json").write_bytes(_json(meta))
                directory.rename(store.root / sid)
            return meta
    except SourceError:
        raise
    except (SQLiteImportError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, RecursionError, OverflowError):
        raise SourceError("备份数据、Schema 或字段语义校验失败，未恢复任何数据源。") from None
