"""Separate full application acceptance, with disposable state and no inference.

This explicitly starts the ordinary Docling ASGI application in-process. It is
not part of file-only/offline acceptance and never starts the production unit.
"""
import json
import os
from pathlib import Path
import tempfile

with tempfile.TemporaryDirectory(prefix="larm-docling-application-") as temporary:
    root = Path(temporary)
    data = root / "data"
    data.mkdir()
    token = root / "lifecycle-token"
    token.write_text("fixture-" + "x" * 40)
    os.environ.update(DOCLING_ENV_FILE="/dev/null", DOCLING_DATA_DIR=str(data), DOCLING_STATE_DIR=str(root / "state"),
                      DOCLING_CACHE_DIR=str(root / "cache"), DOCLING_AUTH_MODE="none",
                      LARM_DOCLING_LIFECYCLE_TOKEN_FILE=str(token))
    # No production .env or mirror credentials are used in this isolated run.
    for key in list(os.environ):
        if key.startswith("AZURE_"):
            del os.environ[key]
    from docling_desk.knowledge.files import WikiFiles
    from docling_lifecycle import create_app
    from starlette.testclient import TestClient
    from worker import Documents
    WikiFiles(data).publish({})
    documents = Documents(data, ["eumenes"])
    sid = "wiki-" + "4" * 32
    raw = "# 通常起動での受入\r\n\r\n日本語の索引同期。\r\n"
    recovery = '{ "plate": [{"bold":true}], "original":"原文\\r\\n" }\r\n'
    first = documents.execute("PUT", sid, {"namespace": "eumenes", "path": "起動受入.md", "title": "通常起動", "markdown": raw, "recovery": recovery}, none_match="*")[1]
    assert not list(data.rglob("*.sqlite*"))
    application = create_app()
    with TestClient(application, base_url="http://127.0.0.1") as client:
        response = client.get("/api/knowledge/status")
        assert response.status_code == 200, response.status_code
        store = application.app.state.knowledge.store
        source = store.source(sid)
        assert source["body"] == raw and source["larm_editor_recovery_v1"] == recovery
        assert client.get("/api/wiki/catalog").status_code == 410
        updated = raw + "\r\n起動中の追記。\r\n"
        documents.execute("PUT", sid, {"markdown": updated, "recovery": recovery}, match=first["etag"])
        assert client.get("/api/knowledge/status").status_code == 200
        assert store.source(sid)["body"] == updated
    assert documents.execute("GET", sid)[1]["recovery"] == recovery
    current = documents.execute("GET", sid)[1]
    copy_id = "wiki-" + "6" * 32
    documents.execute("COPY", sid, {"id": copy_id, "path": "残す文書.md"}, match=current["etag"])
    folder_id = "folder-" + "6" * 32
    documents.execute("PUT", folder_id, {"namespace": "eumenes", "path": "空フォルダー"}, none_match="*", resource="folders")
    documents.execute("DELETE", sid, match=current["etag"])
    application = create_app()
    with TestClient(application, base_url="http://127.0.0.1") as client:
        assert client.get("/api/knowledge/status").status_code == 200
        store = application.app.state.knowledge.store
        assert store.source(sid) is None
        assert store.source(copy_id)["larm_editor_recovery_v1"] == recovery
        with store.connection(readonly=True) as db:
            assert db.execute("SELECT count(*) FROM chunks WHERE source_id=?", (sid,)).fetchone()[0] == 0
    assert documents.execute("GET", folder_id, resource="folders")[1]["path"] == "空フォルダー"
    print(json.dumps({"doclingApplicationStarted": True, "productionServiceStarted": False,
                      "startupAndKnowledgeSync": True, "runningApplicationUpdate": True,
                      "nextStartupDeleteSync": True, "emptyFolderPreserved": True,
                      "legacyWikiRetired": True, "ocrOrInferenceRequested": False}))
