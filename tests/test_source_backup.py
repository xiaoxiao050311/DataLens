"""E8 portable source backups, strict archive validation and independent restoration."""
import hashlib
import io
import json
import sqlite3
import zipfile
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from datalens.sources import SourceStore, SourceError
from datalens.source_backup import export_database, export_backup, restore_backup, LIMITS
from datalens.web import create_app
from datalens.evaluation import reference_result


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def repack(files, rehash=False):
    if rehash:
        manifest = json.loads(files["manifest.json"])
        manifest["files"] = {name: {"size": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                             for name, value in files.items() if name != "manifest.json"}
        files["manifest.json"] = json.dumps(manifest).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return buffer.getvalue()


def test_roundtrip_relational_source_and_confirmed_semantics(tmp_path):
    original = tmp_path / "orders.db"
    with closing(sqlite3.connect(original)) as db, db:
        db.executescript("""
            CREATE TABLE parent(id INTEGER PRIMARY KEY);
            CREATE TABLE child(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id), amount REAL);
            CREATE INDEX child_parent ON child(parent_id);
            INSERT INTO parent VALUES(1);
            INSERT INTO child VALUES(1,1,12.5);
        """)
    store = SourceStore(tmp_path / "sources")
    imported = store.import_file("orders.db", original.read_bytes(), "订单")
    sid = imported["id"]
    store.update_semantics(sid, [{"table": "child", "column": "amount", "role": "measure",
                                  "aggregation": "avg", "unit": "元"}])
    original_profile = store.profile(sid)
    raw = export_database(store, sid)
    assert raw == original.read_bytes()
    backup = export_backup(store, sid)
    files = unpack(backup)
    assert set(files) == set(LIMITS)
    assert json.loads(files["manifest.json"])["format"] == "datalens-source"
    assert files["data.db"] == raw
    assert "signature" not in json.loads(files["profile.json"])
    store.update(sid, archived=True)
    assert export_database(store, sid) == raw
    restored = restore_backup(store, backup)
    assert restored["id"] != sid and restored["name"] == "订单 (2)"
    assert restored["restored_from"] == sid and not restored["archived"]
    newpath, _ = store.resolve(restored["id"])
    assert newpath.read_bytes() == raw
    with closing(sqlite3.connect(newpath)) as db:
        assert db.execute("SELECT SUM(c.amount) FROM child c JOIN parent p ON c.parent_id=p.id").fetchone() == (12.5,)
        assert db.execute("PRAGMA foreign_key_list(child)").fetchone()[2] == "parent"
        assert db.execute("SELECT name FROM sqlite_master WHERE name='child_parent'").fetchone()
    def sem(profile):
        return next(c["semantic"] for t in profile["tables"] if t["name"] == "child"
                    for c in t["columns"] if c["name"] == "amount")
    expected, actual = sem(original_profile), sem(store.profile(restored["id"]))
    for key in ("role", "confirmed", "source", "aggregation", "unit"):
        assert actual[key] == expected[key]
    store.delete(sid)
    new = restore_backup(store, backup, "恢复的订单")
    assert new["id"] not in (sid, restored["id"])
    assert store.deleted_meta(sid)
    assert original.read_bytes() == raw


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_tabular_import_metadata_roundtrip(tmp_path, kind):
    store = SourceStore(tmp_path / "sources")
    if kind == "csv":
        data = "项目 名称,金额,空白\nA,1.5,\nB,2,\n".encode()
    else:
        from openpyxl import Workbook
        book = Workbook()
        book.active.title = "第一 张表"
        book.active.append(["项目 名称", "金额", "空白"])
        book.active.append(["A", 1.5, None])
        book.active.append(["B", 2, None])
        book.create_sheet("第二 张表").append(["a"])
        buffer = io.BytesIO()
        book.save(buffer)
        book.close()
        data = buffer.getvalue()
    source = store.import_file("test." + kind, data)
    backup = export_backup(store, source["id"])
    restored = restore_backup(store, backup)
    assert restored["kind"] == kind
    assert restored["row_count"] == source["row_count"]
    assert [t["original_name"] for t in restored["tables"]] == [t["original_name"] for t in source["tables"]]
    for before, after in zip(source["tables"], restored["tables"]):
        assert [(c["original_name"], c["type"]) for c in before["columns"]] == [
            (c["original_name"], c["type"]) for c in after["columns"]]


def test_bad_archives_never_publish(tmp_path):
    store = SourceStore(tmp_path / "sources")
    source = store.import_file("metrics.csv", b"amount\n4\n7")
    valid = export_backup(store, source["id"])
    files = unpack(valid)
    samples = [b"not zip", valid[:30], repack({**files, "../bad": b"bad"}),
               repack({**files, "data.db": b"fake"}),
               repack({**files, "data.db": b"fake"}, rehash=True)]
    manifest = json.loads(files["manifest.json"])
    manifest["version"] = 2
    samples.append(repack({**files, "manifest.json": json.dumps(manifest).encode()}))
    meta = json.loads(files["meta.json"])
    meta["tables"][0]["columns"][0]["name"] = "fake"
    samples.append(repack({**files, "meta.json": json.dumps(meta).encode()}, rehash=True))
    profile = json.loads(files["profile.json"])
    profile["tables"][0]["columns"][0]["semantic"].update(confirmed=True, source="user", role="invalid")
    samples.append(repack({**files, "profile.json": json.dumps(profile).encode()}, rehash=True))
    # Duplicate entries are rejected rather than relying on zipfile's last-match behavior.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for key, value in files.items():
            z.writestr(key, value)
        with pytest.warns(UserWarning):
            z.writestr("data.db", files["data.db"])
    samples.append(buffer.getvalue())
    for sample in samples:
        with pytest.raises(SourceError):
            restore_backup(store, sample)
        assert [x["id"] for x in store.list()] == [source["id"]]
        assert not list(store.root.glob(".restore-*"))
    assert not (tmp_path / "bad").exists()


def test_backup_api_recovery_is_shared_and_keeps_old_history_readonly(tmp_path):
    async def runner(question, **kwargs):
        sql = "SELECT SUM(amount) FROM metrics"
        ref = reference_result(kwargs["db_path"], sql)
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="11")]}],
                "executed_sql": [sql], "query_results": [dict(ref, sql=sql)]}
    app = create_app(tmp_path / "history.db", agent_runner=runner)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        headers = {"Content-Type": "application/octet-stream"}
        source = c.post("/api/sources/import?filename=metrics.csv", content=b"amount\n4\n7", headers=headers).json()
        sid = source["id"]
        url = "/api/sources/" + sid
        turn = c.post("/api/query", json={"source_id": sid, "question": "sum"})
        assert turn.status_code == 200, turn.text
        session = turn.json()["session_id"]
        raw = c.get(url+"/export/db")
        assert raw.status_code == 200 and raw.content[:16] == b"SQLite format 3\x00"
        zip_response = c.get(url+"/export/zip")
        assert zip_response.status_code == 200 and zip_response.headers["cache-control"] == "no-store"
        assert "attachment" in zip_response.headers["content-disposition"]
        assert c.get(url+"/export/zip", headers={"Origin": "https://evil.invalid"}).status_code == 403
        assert c.request("DELETE", url, json={"confirmed": True}).status_code == 200
        restored = c.post("/api/sources/import?filename=backup.ZIP&name=Recovered",
                          headers=headers, content=zip_response.content)
        assert restored.status_code == 201, restored.text
        new = restored.json()
        assert new["id"] != sid and new["name"] == "Recovered"
        assert c.get(url+"/export/zip").status_code == 410
        assert c.get("/api/conversations/"+session).json()["source_deleted"]
        assert c.post("/api/query", json={"session_id": session, "question": "again"}).status_code == 410
        assert c.post("/api/query", json={"source_id": new["id"], "question": "sum"}).status_code == 200
        dataset = c.post("/api/evaluation/datasets", json={"source_id": new["id"], "name": "Recovered test"})
        assert dataset.status_code == 201
        assert c.post("/api/sources/import?filename=bad.zip", content=b"bad", headers=headers).status_code == 400
        assert len(c.get("/api/sources").json()) == 1



def test_restore_legacy_brand_manifest_preserves_rows(tmp_path):
    store = SourceStore(tmp_path / "sources")
    source = store.import_file("legacy.csv", b"amount\n4\n7")
    files = unpack(export_backup(store, source["id"]))
    manifest = json.loads(files["manifest.json"])
    manifest["format"] = "sql-analyst-source"
    files["manifest.json"] = json.dumps(manifest).encode()
    restored = restore_backup(store, repack(files))
    assert restored["id"] != source["id"]
    path, _ = store.resolve(restored["id"])
    assert reference_result(path, "SELECT SUM(amount) FROM legacy")["rows"] == [[11]]

    manifest["format"] = "unknown-source"
    files["manifest.json"] = json.dumps(manifest).encode()
    with pytest.raises(SourceError, match="不支持的备份格式"):
        restore_backup(store, repack(files))
