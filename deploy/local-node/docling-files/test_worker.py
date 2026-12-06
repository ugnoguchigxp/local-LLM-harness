"""Exercise the real deployed WikiFiles and shared lock against disposable data."""
import importlib.util
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import signal
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

if importlib.util.find_spec("docling_desk") is None:
    raise unittest.SkipTest("Set PYTHONPATH to the deployed Docling site-packages and use its Python runtime")

spec = importlib.util.spec_from_file_location("docling_file_worker", Path(__file__).with_name("worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
from docling_desk.knowledge.files import WikiFiles
from docling_desk.operations.backup import exclusive_write

ONE = "wiki-" + "1" * 32
TWO = "wiki-" + "2" * 32
RAW = '# 日本語\r\n\r\n**強調**　末尾  \r\n\ufeff本文😀\r\n'
RECOVERY = '{ "plate": [{"type":"p","children":[{"text":"日本語", "bold":true,"color":"#ab12cd"}]}],\r\n "original": "# 取込原文\\r\\n" }\r\n'


class DocumentsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.files = WikiFiles(self.data)
        self.files.publish({})
        self.docs = worker.Documents(self.data, ["eumenes"])

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, sid=ONE):
        status, value = self.docs.execute("PUT", sid, {"namespace": "eumenes", "path": sid + ".md", "title": "日本語", "markdown": RAW, "recovery": RECOVERY}, none_match="*")
        self.assertEqual(status, 201)
        return value

    def update(self, current, raw="変更\r\n"):
        return self.docs.execute("PUT", ONE, {"markdown": raw, "recovery": RECOVERY}, match=current["etag"])

    def test_roundtrip_ids_metadata_and_no_database(self):
        first = self.create()
        other = self.create(TWO)
        self.assertEqual(first["markdown"].encode(), RAW.encode())
        self.assertEqual(first["recovery"].encode(), RECOVERY.encode())
        records = self.files.load()
        records[ONE]["metadata"]["human"] = {"未知": [1, 2]}
        self.files.publish(records)
        current = self.docs.execute("GET", ONE)[1]
        self.assertNotEqual(current["etag"], first["etag"])
        _, updated = self.update(current)
        self.assertEqual(updated["id"], first["id"])
        self.assertEqual(self.docs.execute("GET", TWO)[1], other)
        self.assertEqual(self.files.load()[ONE]["metadata"]["human"], {"未知": [1, 2]})
        self.assertFalse(any(self.data.rglob("*.sqlite*")))
        self.assertEqual(self.docs.execute("GET", limit=1)[1]["nextCursor"], ONE)
        self.assertEqual(self.docs.execute("GET", after=ONE)[1]["documents"][0]["id"], TWO)

    def test_same_body_recovery_and_metadata_change_etag(self):
        first = self.create()
        _, updated = self.docs.execute("PUT", ONE, {"markdown": RAW, "recovery": RECOVERY + " "}, match=first["etag"])
        self.assertNotEqual(first["etag"], updated["etag"])
        self.assertNotEqual(first["contentDigest"], updated["contentDigest"])
        self.assertEqual(first["markdownSha256"], updated["markdownSha256"])

    def test_csv_navigation_is_preserved_outside_markdown_editor(self):
        first = self.create()
        records = self.files.load()
        records[TWO] = self.files.stage({"id": TWO, "kind": "wiki", "namespace": "eumenes", "path": "navigation.csv",
                                        "title": "Navigation", "revision": "fixture", "metadata": '{}', "deleted": 0, "updated": 1}, "title,path\r\n")
        self.files.publish(records)
        before = self.files.load()[TWO]
        self.update(first)
        self.assertEqual(self.files.load()[TWO], before)
        self.assertEqual(len(self.docs.execute("GET")[1]["documents"]), 1)
        with self.assertRaises(worker.Failure) as failed:
            self.docs.execute("GET", TWO)
        self.assertEqual(failed.exception.status, 404)

    def test_concurrent_processes_and_stale_etag(self):
        first = self.create()
        context = multiprocessing.get_context("fork")
        queue, gate = context.Queue(), context.Event()
        def save(raw):
            gate.wait()
            try:
                queue.put(self.update(first, raw)[0])
            except worker.Failure as error:
                queue.put(error.status)
        processes = [context.Process(target=save, args=(str(i),)) for i in range(4)]
        for process in processes:
            process.start()
        gate.set()
        for process in processes:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(sorted(queue.get(timeout=1) for _ in processes), [200, 412, 412, 412])
        with self.assertRaises(worker.Failure) as failed:
            self.update(first)
        self.assertEqual(failed.exception.status, 412)

    def test_shared_docling_lock_covers_precondition_and_commit(self):
        first = self.create()
        started, finished = threading.Event(), threading.Event()
        result = []
        def save():
            started.set()
            try:
                result.append(self.update(first)[0])
            except worker.Failure as error:
                result.append(error.status)
            finished.set()
        with exclusive_write(self.data, "index"):
            thread = threading.Thread(target=save)
            thread.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(0.1))
            records = self.files.load()
            records[ONE]["metadata"]["parallel_docling_writer"] = True
            self.files.publish(records)
        thread.join(5)
        self.assertEqual(result, [412])
        self.assertEqual(self.files.read(self.files.load()[ONE]), RAW)

    def test_crash_between_stage_and_publish_preserves_manifest(self):
        first = self.create()
        before = self.files.manifest.read_bytes()
        context = multiprocessing.get_context("fork")
        reached = context.Event()
        def crash():
            def stop(*args):
                reached.set()
                while True:
                    time.sleep(1)
            self.docs.catalog.commit = stop
            self.update(first)
        process = context.Process(target=crash)
        process.start()
        self.assertTrue(reached.wait(5))
        os.kill(process.pid, signal.SIGKILL)
        process.join(5)
        self.assertEqual(self.files.manifest.read_bytes(), before)
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)
        # A kernel-released lock permits subsequent writes after the crash.
        self.assertEqual(self.update(first)[0], 200)

    def test_post_publish_failure_and_response_loss_are_reconcilable(self):
        first = self.create()
        original = self.files.load
        def fail_readback():
            records = original()
            if records[ONE]["revision"] == worker.digest("変更\r\n".encode()):
                raise OSError("synthetic readback failure")
            return records
        with patch.object(self.docs.files, "load", fail_readback):
            with self.assertRaises(OSError):
                self.update(first)
        saved = self.docs.execute("GET", ONE)[1]
        self.assertEqual(saved["contentDigest"], worker.content_digest("変更\r\n", RECOVERY))
        # A client that lost a successful response does a GET, never a blind PUT.
        self.assertEqual(self.docs.execute("GET", ONE)[1], saved)
        with self.assertRaises(worker.Failure) as failed:
            self.update(first)
        self.assertEqual(failed.exception.status, 412)

    def test_sync_failure_before_publication_cannot_succeed(self):
        first = self.create()
        with patch.object(worker, "sync_file", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.update(first)
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)

    def test_partial_staged_body_cannot_replace_published_document(self):
        first = self.create()
        original_open = Path.open
        class PartialFile:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                return self
            def write(self, value):
                self.stream.write(value[:2])
                self.stream.flush()
                raise OSError("synthetic interrupted body write")
            def __exit__(self, *args):
                self.stream.close()
        def open_file(path, mode="r", *args, **kwargs):
            stream = original_open(path, mode, *args, **kwargs)
            return PartialFile(stream) if mode == "x" else stream
        with patch.object(Path, "open", open_file):
            with self.assertRaises(OSError):
                self.update(first)
        self.assertEqual(self.docs.execute("GET", ONE)[1], first)

    def test_future_catalog_metadata_is_not_silently_dropped(self):
        self.create()
        value = json.loads(self.files.manifest.read_bytes())
        value["future_management"] = {"preserve": True}
        self.files.manifest.write_text(json.dumps(value))
        before = self.files.manifest.read_bytes()
        with self.assertRaises(worker.Failure) as failed:
            self.docs.execute("GET")
        self.assertEqual(failed.exception.code, "unsupported_catalog")
        self.assertEqual(self.files.manifest.read_bytes(), before)

    def test_boundaries_and_missing_manifest(self):
        self.create()
        for field, value in [("path", "../escape.md"), ("path", "/tmp/escape.md"), ("namespace", "private"), ("command", "sh")]:
            body = {"namespace": "eumenes", "path": "new.md", "title": "test", "markdown": RAW, "recovery": RECOVERY, field: value}
            with self.assertRaises(worker.Failure):
                self.docs.execute("PUT", TWO, body, none_match="*")
        with self.assertRaises(worker.Failure) as failed:
            self.docs.execute("PUT", ONE, {"markdown": RAW, "recovery": RECOVERY})
        self.assertEqual(failed.exception.status, 428)
        with self.assertRaises(worker.Failure):
            self.docs.execute("PUT", TWO, {"namespace": "eumenes", "path": "new.md", "title": "test", "markdown": "\ud800", "recovery": RECOVERY}, none_match="*")
        manifest = self.files.manifest
        manifest.unlink()
        with self.assertRaises(worker.Failure) as failed:
            self.docs.execute("GET")
        self.assertEqual(failed.exception.code, "catalog_not_initialized")
        self.assertFalse(manifest.exists())

    def test_storage_symlink_refused(self):
        self.create()
        manifest = self.files.manifest
        original = manifest.with_suffix(".real")
        manifest.rename(original)
        manifest.symlink_to(original)
        with self.assertRaises(worker.Failure) as failed:
            self.docs.execute("GET")
        self.assertEqual(failed.exception.code, "unsafe_storage")

    def test_incomplete_http_upload_and_lost_http_response(self):
        socket_path = str(self.data / "worker.sock")
        class DropResponse(worker.Handler):
            def end_headers(handler):
                if getattr(handler.server, "drop_next", False):
                    handler.server.drop_next = False
                    raise BrokenPipeError("synthetic response loss after publication")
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
        request = {"method": "PUT", "sid": ONE, "none_match": "*", "value": {
            "namespace": "eumenes", "path": "http.md", "title": "HTTP", "markdown": RAW, "recovery": RECOVERY}}
        try:
            connection = socket.socket(socket.AF_UNIX)
            connection.connect(socket_path)
            connection.sendall(b"POST /execute HTTP/1.0\r\nContent-Length: 300\r\n\r\n{\"method\":")
            connection.shutdown(socket.SHUT_WR)
            self.assertIn(b"400", connection.recv(4096))
            connection.close()
            self.assertEqual(self.files.load(), {})
            server.drop_next = True
            client = Connection("localhost")
            client.request("POST", "/execute", json.dumps(request).encode())
            with self.assertRaises(http.client.RemoteDisconnected):
                client.getresponse()
            client.close()
            client = Connection("localhost")
            client.request("POST", "/execute", json.dumps({"method": "GET", "sid": ONE}).encode())
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            saved = json.loads(response.read())
            client.close()
            self.assertEqual(saved["contentDigest"], worker.content_digest(RAW, RECOVERY))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == "__main__":
    unittest.main()
