"""LARM's private, file-only adapter to the deployed Docling WikiFiles contract.

No Store, application factory, index writer, model, or lifecycle client is used.
The administrator supplies the deployed Docling environment and allowed namespaces.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
import time
from file_catalog import Catalog
from file_library import Library, updated_at

MAX_REQUEST = 20 * 1024 * 1024
MAX_CONTENT = 8 * 1024 * 1024
RECOVERY_KEY = "larm_editor_recovery_v1"
ID = re.compile(r"wiki-[a-f0-9]{32}\Z")


class Failure(Exception):
    def __init__(self, code, status):
        self.code, self.status = code, status


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def content_digest(markdown, recovery):
    return digest((digest(markdown.encode("utf-8")) + "\n" + digest(recovery.encode("utf-8"))).encode("ascii"))


def sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def safe_tree(path):
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise Failure("unsafe_storage", 503)


def text(value, maximum, empty=True):
    if not isinstance(value, str):
        raise Failure("invalid_input", 400)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise Failure("invalid_utf8", 400) from None
    if size > maximum:
        raise Failure("content_too_large", 413)
    if not empty and not value:
        raise Failure("invalid_input", 400)
    return value


class Documents:
    failure, text = Failure, staticmethod(text)

    def __init__(self, data, namespaces, binding=None):
        # Import only the deployed implementation. Importing these modules does
        # not establish SQLite connections or initialize Docling/transformers.
        from docling_desk.knowledge.files import WikiFiles
        from docling_desk.operations.backup import exclusive_write
        from docling_desk.knowledge.content import normalize_path
        self.data = Path(data)
        safe_tree(self.data)
        if not self.data.is_dir() or not namespaces or any(not isinstance(n, str) or not n for n in namespaces):
            raise ValueError("configured_storage_and_namespaces_required")
        self.namespaces = frozenset(namespaces)
        self.binding = binding or {}
        self.files = WikiFiles(self.data)
        self.catalog = Catalog(self.files)
        self.lock, self.normalize_path = exclusive_write, normalize_path

    def guard(self):
        for name, expected in self.binding.items():
            path = Path(name)
            safe_tree(path)
            if digest(path.read_bytes()) != expected:
                raise Failure("deployment_configuration_changed", 503)
        safe_tree(self.data)
        safe_tree(self.data / ".write-lock")
        safe_tree(self.files.manifest)
        # An absent manifest may contain legacy SQLite-only articles. Never
        # replace it with an empty catalog; normal Docling migration comes first.
        if not self.files.manifest.is_file():
            raise Failure("catalog_not_initialized", 503)

    def visible(self, record):
        return (record.get("namespace") in self.namespaces and not record.get("deleted")
                and record.get("path", "").lower().endswith((".md", ".markdown")))

    def describe(self, record, full=False):
        raw = self.files.read(record)
        metadata = record["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        recovery = metadata.get(RECOVERY_KEY, "")
        if not isinstance(recovery, str):
            raise Failure("invalid_catalog", 503)
        value = {"id": record["id"], "namespace": record["namespace"], "path": record["path"],
                 "title": record["title"], "etag": '"' + digest(encoded(record)) + '"',
                 "markdownSha256": digest(raw.encode("utf-8")),
                 "recoverySha256": digest(recovery.encode("utf-8")),
                 "contentDigest": content_digest(raw, recovery)}
        value.update(updated_at(record))
        if full:
            value.update(markdown=raw, recovery=recovery)
        return value

    def execute(self, method, sid=None, value=None, match=None, none_match=None, after="", limit=100,
                resource="documents", namespace=None, path="", recursive=False, sort="id-asc"):
        self.guard()
        if resource == "documents" and sid is not None and not ID.fullmatch(sid):
            raise Failure("invalid_document_id", 400)
        permitted = {"documents": {"GET", "PUT", "PATCH", "COPY", "DELETE"},
                     "folders": {"GET", "PUT", "PATCH", "COPY", "DELETE"},
                     "library": {"GET"}, "operations": {"POST"}}
        if resource not in permitted or method not in permitted[resource] or (resource in {"documents", "folders"} and method != "GET" and sid is None):
            raise Failure("method_not_allowed", 405)
        # Includes lookup, ETag comparison, staging, publish and readback.
        with self.lock(self.data, "index", wait=5):
            self.guard()
            if set(json.loads(self.files.manifest.read_bytes())) != {"version", "articles"}:
                # WikiFiles.publish only knows these two fields. Refuse a future
                # catalog format rather than silently discarding its metadata.
                raise Failure("unsupported_catalog", 503)
            records = self.files.load()
            self.catalog.recover(records)
            if resource != "documents" or method not in {"GET", "PUT"}:
                library = Library(self, self.catalog, records)
                if resource == "library":
                    return library.snapshot(namespace, path, after, limit, sort)
                if resource == "operations":
                    return library.operate(value, match, none_match)
                if resource == "folders" and method == "GET":
                    return 200, library.describe_folder(sid)
                if resource == "folders" and method == "PUT":
                    return library.create_folder(sid, value, match, none_match)
                if resource == "documents" and method == "PATCH":
                    return library.patch_document(sid, value, match, none_match)
                return library.single(resource, method, sid, value, match, none_match, recursive)
            if sid is None:
                ids = sorted(k for k, r in records.items() if self.visible(r) and k > after)
                page = ids[:limit]
                return 200, {"documents": [self.describe(records[k]) for k in page],
                             "namespaces": sorted(self.namespaces),
                             "nextCursor": page[-1] if len(ids) > limit else None}
            previous = records.get(sid)
            if previous is not None and not self.visible(previous):
                raise Failure("document_not_found", 404)
            if method == "GET":
                if previous is None:
                    raise Failure("document_not_found", 404)
                return 200, self.describe(previous, True)
            create = none_match == "*" and match is None
            if not create and (not match or none_match is not None or not re.fullmatch(r'"[a-f0-9]{64}"', match)):
                raise Failure("precondition_required", 428)
            if create and previous is not None:
                raise Failure("etag_mismatch", 412)
            if not create:
                if previous is None:
                    raise Failure("document_not_found", 404)
                if self.describe(previous)["etag"] != match:
                    raise Failure("etag_mismatch", 412)
            fields = {"markdown", "recovery", "title"} | ({"namespace", "path"} if create else set())
            required = fields if create else {"markdown", "recovery"}
            if not isinstance(value, dict) or set(value) - fields or not required <= set(value):
                raise Failure("invalid_input", 400)
            raw = text(value["markdown"], MAX_CONTENT)
            recovery = text(value["recovery"], MAX_CONTENT)
            title = text(value.get("title", previous["title"] if previous else ""), 4096, False)
            if create:
                namespace = text(value["namespace"], 256, False)
                if namespace not in self.namespaces:
                    raise Failure("namespace_not_allowed", 403)
                path = text(value["path"], 2048, False)
                try:
                    normalized = self.normalize_path(path)
                except ValueError:
                    raise Failure("invalid_path", 400) from None
                if normalized != path or not path.lower().endswith((".md", ".markdown")):
                    raise Failure("invalid_path", 400)
                if any(r["namespace"] == namespace and r["path"] == path for r in records.values()):
                    raise Failure("path_exists", 409)
                previous_metadata = {}
                source = {"id": sid, "kind": "wiki", "namespace": namespace, "path": path, "deleted": 0}
            else:
                previous_metadata = previous["metadata"]
                if isinstance(previous_metadata, str):
                    previous_metadata = json.loads(previous_metadata)
                source = {**previous}
            if create:
                # Preserve the PUT wire contract, while respecting folders that
                # are now also part of the logical library's occupied paths.
                Library(self, self.catalog, {**records, sid: {**source, "title": title}})
            # Recovery is an opaque UTF-8 string, including the original import
            # and Plate JSON when the consumer chooses to serialize them there.
            metadata = {**previous_metadata, RECOVERY_KEY: recovery}
            source.update(title=title, revision=digest(raw.encode("utf-8")),
                          metadata=json.dumps(metadata, ensure_ascii=False), updated=time.time())
            library = Library(self, self.catalog, records)
            staged = {**self.files.stage(source, raw, previous), "updated": source["updated"]}
            target = self.files.target(staged["key"])
            # WikiFiles.stage writes immutable bytes; make the bytes AND all new
            # directory entries durable before the manifest can refer to them.
            sync_file(target)
            for directory in (target.parent, *target.parent.parents):
                sync_directory(directory)
                if directory == self.data:
                    break
            records[sid] = staged
            library.commit()
            confirmed = self.files.load()
            if confirmed != records:
                raise Failure("save_outcome_unknown", 503)
            result = self.describe(confirmed[sid], True)
            if result["markdown"] != raw or result["recovery"] != recovery:
                raise Failure("save_outcome_unknown", 503)
            return (201 if create else 200), result


class Server(ThreadingMixIn, HTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    request_queue_size = 16

    def handle_error(self, request, client_address):
        pass  # Never log request content, paths, tokens, or exception payloads.


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        status, result = 503, {"error": {"code": "save_outcome_unknown"}}
        try:
            if self.path != "/execute" or self.headers.get("transfer-encoding"):
                raise Failure("invalid_input", 400)
            length = self.headers.get("content-length", "")
            if not length.isdecimal():
                raise Failure("invalid_input", 400)
            if int(length) > MAX_REQUEST:
                raise Failure("content_too_large", 413)
            self.connection.settimeout(15)
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise Failure("incomplete_request", 400)
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict) or set(request) - {"method", "sid", "value", "match", "none_match", "after", "limit", "resource", "namespace", "path", "recursive", "sort"}:
                raise Failure("invalid_input", 400)
            method = request.get("method")
            unknown = "save_outcome_unknown" if method == "PUT" else "delete_outcome_unknown" if method == "DELETE" else "storage_unavailable" if method == "GET" else "operation_outcome_unknown"
            result = {"error": {"code": unknown}}
            limit = request.get("limit", 100)
            after = request.get("after", "")
            if request.get("sort", "id-asc") not in ("id-asc", "updated-desc"):
                raise Failure("invalid_sort", 400)
            if type(limit) is not int or not 1 <= limit <= 100 or not isinstance(after, str) or (after and not re.fullmatch(r"(?:wiki|folder)-[a-f0-9]{32}", after)) or type(request.get("recursive", False)) is not bool:
                raise Failure("invalid_input", 400)
            status, result = self.server.documents.execute(**request)
        except Failure as error:
            status, result = error.status, {"error": {"code": error.code}}
        except (UnicodeError, json.JSONDecodeError, TypeError):
            status, result = 400, {"error": {"code": "invalid_input"}}
        except ValueError:
            status, result = 503, {"error": {"code": "storage_unavailable"}}
        except Exception:
            # Publication may already have happened. The caller must reconcile
            # by stable ID and current state; never replay the mutation.
            pass
        payload = encoded(result)
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--binding", required=True, help="Administrator-owned deployment binding JSON")
    args = parser.parse_args()
    binding = json.loads(Path(args.binding).read_text())
    documents = Documents(binding["dataDir"], binding["namespaces"], binding["files"])
    documents.guard()
    path = Path(args.socket)
    if path.exists():
        if not path.is_socket():
            raise ValueError("socket_path_occupied")
        path.unlink()
    server = Server(str(path), Handler)
    os.chmod(path, 0o660)
    server.documents = documents
    server.serve_forever()
