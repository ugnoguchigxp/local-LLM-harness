"""Separate acceptance: Docling's unmodified Store synchronizes disposable files.

Unlike the file-only tests this deliberately starts Docling's SQLite writer.
It never uses the deployed data directory, service, OCR or inference providers.
"""
import importlib.util
import json
from pathlib import Path
import tempfile

spec = importlib.util.spec_from_file_location("file_worker", Path(__file__).with_name("worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
from docling_desk.knowledge.files import WikiFiles
from docling_desk.knowledge.store import Store

with tempfile.TemporaryDirectory(prefix="larm-docling-index-") as temporary:
    data = Path(temporary)
    WikiFiles(data).publish({})
    documents = worker.Documents(data, ["eumenes"])
    sid = "wiki-" + "3" * 32
    markdown = "# 索引受入\r\n\r\n日本語の検索対象と **強調**。\r\n"
    recovery = '{ "plate": [{"bold":true}], "original":"取込原文\\r\\n" }\r\n'
    documents.execute("PUT", sid, {"namespace": "eumenes", "path": "受入.md", "title": "索引受入", "markdown": markdown, "recovery": recovery}, none_match="*")
    assert not list(data.rglob("*.sqlite*"))
    manifest_before = documents.files.manifest.read_bytes()
    store = Store(data)
    source = store.source(sid)
    assert source["id"] == sid and source["larm_editor_recovery_v1"] == recovery
    assert documents.files.manifest.read_bytes() == manifest_before
    with store.connection(readonly=True) as db:
        count = db.execute("SELECT count(*) FROM chunks WHERE source_id=?", (sid,)).fetchone()[0]
        assert count > 0
        assert db.execute("SELECT count(*) FROM chunk_fts WHERE chunk_fts MATCH ?", ('"日本語"',)).fetchone()[0] > 0
    first = documents.execute("GET", sid)[1]
    updated = markdown + "\r\n追記した索引対象。\r\n"
    documents.execute("PUT", sid, {"markdown": updated, "recovery": recovery}, match=first["etag"])
    store.sync_wiki()
    assert store.source(sid)["body"] == updated
    assert documents.execute("GET", sid)[1]["markdown"] == updated
    latest = documents.execute("GET", sid)[1]
    moved = documents.execute("PATCH", sid, {"path": "整理/受入.md"}, match=latest["etag"])[1]
    store.sync_wiki()
    assert store.source(sid)["path"] == "整理/受入.md"
    folder = next(e for e in documents.execute("GET", resource="library", namespace="eumenes")[1]["entries"] if e["kind"] == "folder")
    documents.execute("PATCH", folder["id"], {"path": "移動済"}, match=folder["etag"], resource="folders")
    store.sync_wiki()
    assert store.source(sid)["path"] == "移動済/受入.md"
    moved = documents.execute("GET", sid)[1]
    copy_id = "wiki-" + "5" * 32
    documents.execute("COPY", sid, {"id": copy_id, "path": "残す文書.md"}, match=moved["etag"])
    store.sync_wiki()
    database_before = {p: p.read_bytes() for p in data.rglob("*.sqlite*")}
    documents.execute("DELETE", sid, match=moved["etag"])
    assert all(p.read_bytes() == raw for p, raw in database_before.items())
    store.sync_wiki()
    assert store.source(sid) is None
    assert store.source(copy_id)["larm_editor_recovery_v1"] == recovery
    with store.connection(readonly=True) as db:
        assert db.execute("SELECT count(*) FROM chunks WHERE source_id=?", (sid,)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM chunks WHERE source_id=?", (copy_id,)).fetchone()[0] > 0
    print(json.dumps({"deployedWikiFiles": True, "storeSync": True, "ftsChunks": count, "stableId": True,
                      "moveAndCopySync": True, "deleteSyncRemovesChunks": True, "fileDeleteDidNotWriteSQLite": True,
                      "applicationServiceStarted": False, "sqliteWriterStarted": True, "productionDataAccessed": False}))
