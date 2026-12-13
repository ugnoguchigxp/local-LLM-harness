"""Regression tests against the deployed Docling files/lock, disposable state only."""
import json
import http.client
import multiprocessing
import os
from pathlib import Path
import signal
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_worker import worker, WikiFiles, exclusive_write, ONE, TWO, RAW, RECOVERY
import file_catalog
import file_library

FOLDER = "folder-" + "a" * 32
COPY = "folder-" + "b" * 32
THREE = "wiki-" + "3" * 32


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.files = WikiFiles(self.data)
        self.files.publish({})
        self.docs = worker.Documents(self.data, ["eumenes"])

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, sid=ONE, path="notes/one.md"):
        return self.docs.execute("PUT", sid, {"namespace": "eumenes", "path": path, "title": "日本語",
                                 "markdown": RAW, "recovery": RECOVERY}, none_match="*")[1]

    def folder(self, fid=FOLDER, path="notes"):
        return self.docs.execute("PUT", fid, {"namespace": "eumenes", "path": path},
                                 none_match="*", resource="folders")[1]

    def library(self):
        return self.docs.execute("GET", resource="library", namespace="eumenes")[1]

    def failure(self, code, call):
        with self.assertRaises(worker.Failure) as failed:
            call()
        self.assertEqual(failed.exception.code, code)
        return failed.exception.status

    def test_delete_removes_current_body_recovery_and_preserves_other_manifests(self):
        first = self.create()
        other = self.create(TWO, "other.md")
        target = self.files.target(self.files.load()[ONE]["key"])
        auxiliary = self.files.manifest.parent / "library.json"
        auxiliary.write_bytes(b'{ "human": "untouched" }\r\n')
        self.assertEqual(self.docs.execute("DELETE", ONE, match=first["etag"]), (200, {"id": ONE, "deleted": True}))
        self.assertEqual(self.failure("document_not_found", lambda: self.docs.execute("GET", ONE)), 404)
        self.assertEqual(self.failure("not_found", lambda: self.docs.execute("DELETE", ONE, match=first["etag"])), 404)
        self.assertFalse(target.exists())
        self.assertNotIn(ONE, self.files.load())
        self.assertEqual(self.docs.execute("GET", TWO)[1], other)
        self.assertEqual(auxiliary.read_bytes(), b'{ "human": "untouched" }\r\n')
        self.assertFalse((self.files.manifest.parent / file_catalog.PENDING).exists())
        self.assertFalse(list(self.data.rglob("*.sqlite*")))

    def test_delete_rejects_missing_weak_wildcard_multiple_stale_and_body(self):
        first = self.create()
        for etag in [None, "*", 'W/' + first["etag"], first["etag"] + "," + first["etag"]]:
            self.assertEqual(self.failure("precondition_required", lambda: self.docs.execute("DELETE", ONE, match=etag)), 428)
        self.assertEqual(self.failure("etag_mismatch", lambda: self.docs.execute("DELETE", ONE, match='"' + '0' * 64 + '"')), 412)
        self.failure("body_not_allowed", lambda: self.docs.execute("DELETE", ONE, {}, match=first["etag"]))
        self.failure("invalid_document_id", lambda: self.docs.execute("DELETE", "../escape", match=first["etag"]))
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)

    def test_namespace_boundary_never_deletes_other_records(self):
        self.create()
        records = self.files.load()
        records[ONE]["namespace"] = "private"
        self.files.publish(records)
        before = self.files.manifest.read_bytes()
        self.assertEqual(self.failure("namespace_not_allowed", lambda: self.docs.execute("DELETE", ONE, match='"' + '0' * 64 + '"')), 403)
        self.assertEqual(self.files.manifest.read_bytes(), before)

    def test_shared_lock_prevents_deleting_updated_document(self):
        first = self.create()
        started, finished, statuses = threading.Event(), threading.Event(), []
        def remove():
            started.set()
            try:
                statuses.append(self.docs.execute("DELETE", ONE, match=first["etag"])[0])
            except worker.Failure as error:
                statuses.append(error.status)
            finished.set()
        with exclusive_write(self.data, "index"):
            thread = threading.Thread(target=remove)
            thread.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(.1))
            records = self.files.load()
            records[ONE]["metadata"]["concurrent_writer"] = True
            self.files.publish(records)
        thread.join(5)
        self.assertEqual(statuses, [412])
        self.assertEqual(self.docs.execute("GET", ONE)[1]["markdown"], RAW)

    def test_multi_process_save_delete_race_has_one_winner(self):
        first = self.create()
        context = multiprocessing.get_context("fork")
        gate, queue = context.Event(), context.Queue()
        def change(method):
            gate.wait()
            try:
                value = {"markdown": "更新\r\n", "recovery": RECOVERY} if method == "PUT" else None
                queue.put((method, self.docs.execute(method, ONE, value, match=first["etag"])[0]))
            except worker.Failure as error:
                queue.put((method, error.status))
        processes = [context.Process(target=change, args=(method,)) for method in ["PUT", "DELETE"]]
        for process in processes:
            process.start()
        gate.set()
        for process in processes:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        result = dict(queue.get(timeout=1) for _ in processes)
        self.assertIn(result, [{"PUT": 200, "DELETE": 412}, {"PUT": 404, "DELETE": 200}])
        if result["PUT"] == 200:
            self.assertEqual(self.docs.execute("GET", ONE)[1]["markdown"], "更新\r\n")

    def test_cleanup_failure_is_not_success_and_next_read_finishes_cleanup(self):
        first = self.create()
        target = self.files.target(self.files.load()[ONE]["key"])
        unlink = Path.unlink
        def fail(path, *args, **kwargs):
            if path == target:
                raise OSError("injected deletion failure")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail):
            with self.assertRaises(OSError):
                self.docs.execute("DELETE", ONE, match=first["etag"])
        self.assertTrue(target.exists())
        self.assertNotIn(ONE, self.files.load())
        self.assertTrue((self.files.manifest.parent / file_catalog.PENDING).exists())
        self.failure("document_not_found", lambda: self.docs.execute("GET", ONE))
        self.assertFalse(target.exists())

    def test_prepublication_failure_keeps_document_and_folder_state(self):
        first = self.create()
        before = self.files.manifest.read_bytes()
        with patch.object(file_catalog, "exchange", side_effect=OSError("injected exchange failure")):
            with self.assertRaises(OSError):
                self.docs.execute("DELETE", ONE, match=first["etag"])
        self.assertEqual(self.files.manifest.read_bytes(), before)
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)
        self.assertFalse(list(self.files.root.glob(".larm-manifests-*")))

    def test_sigkill_before_and_after_publication_has_atomic_state(self):
        for after in [False, True]:
            with self.subTest(after=after):
                sid = ONE if not after else TWO
                first = self.create(sid, sid + ".md")
                target = self.files.target(self.files.load()[sid]["key"])
                context = multiprocessing.get_context("fork")
                reached = context.Event()
                def crash():
                    original = file_catalog.exchange
                    def stop(*args):
                        if after:
                            original(*args)
                        reached.set()
                        signal.pause()
                    file_catalog.exchange = stop
                    self.docs.execute("DELETE", sid, match=first["etag"])
                process = context.Process(target=crash)
                process.start()
                try:
                    self.assertTrue(reached.wait(5))
                finally:
                    os.kill(process.pid, signal.SIGKILL)
                    process.join(5)
                if after:
                    self.failure("document_not_found", lambda: self.docs.execute("GET", sid))
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(self.docs.execute("GET", sid)[1], first)

    def test_empty_folder_create_list_move_delete_and_put_preserves_registry(self):
        folder = self.folder(path="空/日本語")
        self.assertEqual(self.docs.execute("GET", FOLDER, resource="folders")[1], folder)
        self.assertEqual(self.library()["entries"][0]["path"], "空")
        self.create()
        self.assertEqual(self.docs.execute("GET", FOLDER, resource="folders")[1], folder)
        moved = self.docs.execute("PATCH", FOLDER, {"path": "移動/空"}, match=folder["etag"], resource="folders")[1]
        self.assertEqual(moved["id"], FOLDER)
        self.assertEqual(moved["path"], "移動/空")
        self.assertEqual(self.docs.execute("DELETE", FOLDER, match=moved["etag"], resource="folders")[0], 200)

    def test_document_rename_move_copy_preserves_bytes_and_metadata(self):
        first = self.create()
        records = self.files.load()
        records[ONE]["metadata"]["human"] = {"未知": [1, 2]}
        self.files.publish(records)
        first = self.docs.execute("GET", ONE)[1]
        moved = self.docs.execute("PATCH", ONE, {"path": "archive/名前.markdown", "title": "新しい題"}, match=first["etag"])[1]
        self.assertEqual(moved["id"], ONE)
        self.assertEqual(moved["contentDigest"], first["contentDigest"])
        self.assertEqual(moved["recovery"], RECOVERY)
        self.assertEqual(self.files.load()[ONE]["metadata"]["human"], {"未知": [1, 2]})
        copied = self.docs.execute("COPY", ONE, {"id": TWO, "path": "archive/複製.md"}, match=moved["etag"])[1]
        self.assertEqual(copied["contentDigest"], moved["contentDigest"])
        self.assertEqual(copied["id"], TWO)
        self.docs.execute("DELETE", ONE, match=moved["etag"])
        self.assertEqual(self.docs.execute("GET", TWO)[1], copied)

    def test_folder_move_and_copy_keep_stable_ids_and_deterministic_copy_ids(self):
        self.folder()
        first = self.create()
        second = self.create(TWO, "notes/sub/two.md")
        current = self.docs.execute("GET", FOLDER, resource="folders")[1]
        moved = self.docs.execute("PATCH", FOLDER, {"path": "archive"}, match=current["etag"], resource="folders")[1]
        self.assertEqual(moved["documentCount"], 2)
        self.assertEqual(self.docs.execute("GET", ONE)[1]["path"], "archive/one.md")
        self.assertEqual(self.docs.execute("GET", TWO)[1]["contentDigest"], second["contentDigest"])
        copied = self.docs.execute("COPY", FOLDER, {"id": COPY, "path": "複製"}, match=moved["etag"], resource="folders")[1]
        copied_one = file_library.copied_id(COPY, ONE)
        self.assertEqual(self.docs.execute("GET", copied_one)[1]["contentDigest"], first["contentDigest"])
        self.assertEqual(self.docs.execute("GET", COPY, resource="folders")[1], copied)
        self.assertEqual(self.failure("etag_mismatch", lambda: self.docs.execute("COPY", FOLDER, {"id": COPY, "path": "複製"}, match=moved["etag"], resource="folders")), 412)

    def test_recursive_delete_and_batch_delete_are_atomic_and_protect_other_docs(self):
        self.folder()
        self.create()
        self.create(TWO, "notes/sub/two.md")
        other = self.create(THREE, "other.md")
        folder = self.docs.execute("GET", FOLDER, resource="folders")[1]
        self.assertEqual(self.failure("folder_not_empty", lambda: self.docs.execute("DELETE", FOLDER, match=folder["etag"], resource="folders")), 409)
        before = self.library()
        self.docs.execute("POST", resource="operations", match=before["etag"], value={"namespace": "eumenes", "action": "delete",
                          "items": [{"kind": "folder", "id": FOLDER}, {"kind": "document", "id": ONE}]})
        self.failure("document_not_found", lambda: self.docs.execute("GET", TWO))
        self.failure("not_found", lambda: self.docs.execute("GET", FOLDER, resource="folders"))
        self.assertEqual(self.docs.execute("GET", THREE)[1], other)

    def test_old_folder_and_library_etags_protect_new_descendants(self):
        folder = self.folder()
        snapshot = self.library()
        first = self.create()
        self.assertEqual(self.failure("etag_mismatch", lambda: self.docs.execute("DELETE", FOLDER, match=folder["etag"], resource="folders", recursive=True)), 412)
        self.assertEqual(self.failure("etag_mismatch", lambda: self.docs.execute("POST", resource="operations", match=snapshot["etag"], value={"namespace": "eumenes", "action": "delete", "items": [{"kind": "folder", "id": FOLDER}]})), 412)
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)

    def test_conflicts_traversal_cycles_and_limits_do_not_publish(self):
        first, other = self.create(), self.create(TWO, "other.md")
        before = self.files.manifest.read_bytes()
        for path in ["../escape.md", "/absolute.md", "bad//file.md", "other.md"]:
            with self.assertRaises(worker.Failure):
                self.docs.execute("PATCH", ONE, {"path": path}, match=first["etag"])
            self.assertEqual(self.files.manifest.read_bytes(), before)
        snapshot = self.library()
        operation = {"namespace": "eumenes", "action": "copy", "items": [{"kind": "document", "id": ONE, "newId": THREE, "path": "copy.md"}]}
        with patch.object(file_library, "MAX_COPY_BYTES", 1):
            self.assertEqual(self.failure("operation_too_large", lambda: self.docs.execute("POST", resource="operations", match=snapshot["etag"], value=operation)), 413)
        with patch.object(file_library, "MAX_AFFECTED", 0):
            self.assertEqual(self.failure("operation_too_large", lambda: self.docs.execute("POST", resource="operations", match=snapshot["etag"], value=operation)), 413)
        self.assertEqual(self.docs.execute("GET", TWO)[1], other)
        folder = next(e for e in snapshot["entries"] if e["kind"] == "folder")
        self.failure("invalid_destination", lambda: self.docs.execute("PATCH", folder["id"], {"path": "notes/sub"}, match=folder["etag"], resource="folders"))

    def test_bulk_move_and_copy_and_all_or_nothing_conflict(self):
        self.create()
        self.create(TWO, "two.md")
        snapshot = self.library()
        move = {"namespace": "eumenes", "action": "move", "items": [
            {"kind": "document", "id": ONE, "path": "target/one.md"},
            {"kind": "document", "id": TWO, "path": "target/two.md"}]}
        self.docs.execute("POST", resource="operations", match=snapshot["etag"], value=move)
        before = self.files.manifest.read_bytes()
        move["items"][0]["path"] = "target/two.md"
        self.failure("path_exists", lambda: self.docs.execute("POST", resource="operations", match=self.library()["etag"], value=move))
        self.assertEqual(self.files.manifest.read_bytes(), before)
        operation = {"namespace": "eumenes", "action": "copy", "items": [
            {"kind": "document", "id": ONE, "newId": THREE, "path": "copy/one.md"}]}
        self.docs.execute("POST", resource="operations", match=self.library()["etag"], value=operation)
        self.assertEqual(self.docs.execute("GET", THREE)[1]["recovery"], RECOVERY)

    def test_unsupported_csv_in_subtree_is_preserved(self):
        self.folder()
        self.create()
        records = self.files.load()
        records[TWO] = self.files.stage({"id": TWO, "kind": "wiki", "namespace": "eumenes", "path": "notes/navigation.csv",
                           "title": "CSV", "revision": "fixture", "metadata": '{}', "deleted": 0, "updated": 1}, "title,path\r\n")
        self.files.publish(records)
        before = self.files.manifest.read_bytes()
        folder = self.docs.execute("GET", FOLDER, resource="folders")[1]
        self.assertTrue(folder["hasUnsupportedEntries"])
        self.failure("unsupported_items", lambda: self.docs.execute("DELETE", FOLDER, match=folder["etag"], resource="folders", recursive=True))
        self.assertEqual(self.files.manifest.read_bytes(), before)

    def test_delete_lost_http_response_and_cleanup_failure_never_report_unconfirmed_success(self):
        first = self.create()
        other = self.create(TWO, "other.md")
        socket_path = str(self.data / "worker.sock")
        class DropResponse(worker.Handler):
            def end_headers(handler):
                if getattr(handler.server, "drop_next", False):
                    handler.server.drop_next = False
                    raise BrokenPipeError("injected lost deletion response")
                super().end_headers()
        server = worker.Server(socket_path, DropResponse)
        server.documents = self.docs
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        class Connection(http.client.HTTPConnection):
            def connect(client):
                client.sock = socket.socket(socket.AF_UNIX)
                client.sock.settimeout(5)
                client.sock.connect(socket_path)
        def request(value):
            client = Connection("localhost")
            try:
                client.request("POST", "/execute", json.dumps(value).encode())
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()
        try:
            target = self.files.target(self.files.load()[ONE]["key"])
            sync = file_catalog.sync_directory
            def fail(path):
                if path == target.parent:
                    raise OSError("injected cleanup fsync failure")
                return sync(path)
            with patch.object(file_catalog, "sync_directory", fail):
                status, body = request({"method": "DELETE", "sid": ONE, "match": first["etag"]})
                self.assertEqual(status, 503)
                self.assertEqual(body, {"error": {"code": "delete_outcome_unknown"}})
            self.assertEqual(request({"method": "GET", "sid": ONE})[0], 404)
            server.drop_next = True
            with self.assertRaises(http.client.RemoteDisconnected):
                request({"method": "DELETE", "sid": TWO, "match": other["etag"]})
            self.assertEqual(request({"method": "GET", "sid": TWO})[0], 404)
            # Absence is current state, not a replayable deletion receipt.
            self.assertEqual(request({"method": "DELETE", "sid": TWO, "match": other["etag"]}),
                             (404, {"error": {"code": "not_found"}}))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_folder_batch_prepublication_failure_and_body_fsync_failure_are_atomic(self):
        self.folder()
        first = self.create()
        self.create(TWO, "notes/two.md")
        snapshot = self.library()
        before, folders = self.files.manifest.read_bytes(), self.docs.catalog.folders()
        operation = {"namespace": "eumenes", "action": "delete", "items": [{"kind": "folder", "id": FOLDER}]}
        with patch.object(file_catalog, "exchange", side_effect=OSError("injected batch publication failure")):
            with self.assertRaises(OSError):
                self.docs.execute("POST", resource="operations", match=snapshot["etag"], value=operation)
        self.assertEqual(self.files.manifest.read_bytes(), before)
        self.assertEqual(self.docs.catalog.folders(), folders)
        with patch.object(file_library, "sync_file", side_effect=OSError("injected copy fsync failure")):
            with self.assertRaises(OSError):
                self.docs.execute("COPY", ONE, {"id": THREE, "path": "copy.md"}, match=first["etag"])
        self.assertEqual(self.files.manifest.read_bytes(), before)
        self.failure("document_not_found", lambda: self.docs.execute("GET", THREE))

    def test_native_shared_blob_is_not_removed_from_another_document(self):
        first = self.create()
        self.create(TWO, "two.md")
        records = self.files.load()
        records[TWO]["key"] = records[ONE]["key"]
        self.files.publish(records)
        target = self.files.target(records[ONE]["key"])
        self.docs.execute("DELETE", ONE, match=first["etag"])
        self.assertTrue(target.exists())
        self.assertEqual(self.docs.execute("GET", TWO)[1]["markdown"], RAW)

    def test_recovery_durably_records_exchange_before_deleting_original_bytes(self):
        first = self.create()
        target = self.files.target(self.files.load()[ONE]["key"])
        original = file_catalog.exchange
        def interrupted(*args):
            original(*args)
            raise OSError("injected interruption before commit parent fsync")
        with patch.object(file_catalog, "exchange", interrupted):
            with self.assertRaises(OSError):
                self.docs.execute("DELETE", ONE, match=first["etag"])
        self.assertTrue(target.exists())
        events = []
        sync, unlink = file_catalog.sync_directory, Path.unlink
        def record_sync(path):
            events.append(("sync", path))
            return sync(path)
        def record_unlink(path, *args, **kwargs):
            events.append(("unlink", path))
            return unlink(path, *args, **kwargs)
        with patch.object(file_catalog, "sync_directory", record_sync), patch.object(Path, "unlink", record_unlink):
            self.failure("document_not_found", lambda: self.docs.execute("GET", ONE))
        self.assertLess(events.index(("sync", self.files.root)), events.index(("unlink", target)))
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
