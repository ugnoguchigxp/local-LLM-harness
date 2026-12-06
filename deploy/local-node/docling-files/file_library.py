"""Scoped Markdown library operations; callers hold Docling's common write lock."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from file_catalog import sync_file, sync_directory

FOLDER_ID = re.compile(r"folder-[a-f0-9]{32}\Z")
DOCUMENT_ID = re.compile(r"wiki-[a-f0-9]{32}\Z")
STRONG_ETAG = re.compile(r'"[a-f0-9]{64}"\Z')
MAX_ITEMS, MAX_AFFECTED, MAX_COPY_BYTES = 100, 500, 20 * 1024 * 1024


def updated_at(record):
    """Only a persisted Unix timestamp is evidence; never use file mtime/now."""
    value = record.get("updated")
    if type(value) not in (int, float):
        return {}
    try:
        if not math.isfinite(value) or value <= 0:
            return {}
        stamp = datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return {}
    return {"updatedAt": stamp.isoformat(timespec="microseconds").replace("+00:00", "Z")}


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return '"' + hashlib.sha256(raw).hexdigest() + '"'


def copied_id(root_id, source_id):
    prefix = "wiki-" if source_id.startswith("wiki-") else "folder-"
    return prefix + hashlib.sha256((root_id + "\n" + source_id).encode("ascii")).hexdigest()[:32]


def below(path, parent):
    return path == parent or path.startswith(parent + "/")


class Library:
    def __init__(self, documents, catalog, records):
        self.docs, self.catalog, self.records = documents, catalog, records
        self.explicit = catalog.folders()
        self.folders = deepcopy(self.explicit)
        for fid, folder in self.folders.items():
            if (not FOLDER_ID.fullmatch(fid) or not {"namespace", "path"} <= set(folder)
                    or set(folder) - {"namespace", "path", "updated"}):
                self.fail("invalid_folder_catalog", 503)
            self.path(folder["path"])
        self.derive()
        self.validate()
        self.before_records = deepcopy(records)
        self.before_folders = deepcopy(self.folders)

    def fail(self, code, status):
        raise self.docs.failure(code, status)

    def namespace(self, value):
        if not isinstance(value, str) or not value:
            self.fail("invalid_input", 400)
        if value not in self.docs.namespaces:
            self.fail("namespace_not_allowed", 403)
        return value

    def path(self, value, markdown=False):
        if not isinstance(value, str) or len(value.encode("utf-8")) > 2048:
            self.fail("invalid_path", 400)
        if not markdown:
            # Native normalize_path additionally requires an article suffix.
            # Folder names use its same exact relative-path rules without one.
            if (not value or len(value) > 512 or value != value.strip() or value.startswith("/")
                    or "\\" in value or any(ord(c) < 32 for c in value)
                    or any(part in {"", ".", ".."} for part in value.split("/"))):
                self.fail("invalid_path", 400)
            return value
        try:
            normalized = self.docs.normalize_path(value)
        except ValueError:
            self.fail("invalid_path", 400)
        if normalized != value or (markdown and not value.lower().endswith((".md", ".markdown"))):
            self.fail("invalid_path", 400)
        return value

    def fields(self, value, required, optional=()):
        if not isinstance(value, dict) or set(value) - set(required) - set(optional) or not set(required) <= set(value):
            self.fail("invalid_input", 400)

    def derive(self):
        occupied = {(f["namespace"], f["path"]): fid for fid, f in self.folders.items()}
        paths = [(r["namespace"], r["path"]) for r in self.records.values() if not r.get("deleted") and r["namespace"] in self.docs.namespaces]
        paths += [(f["namespace"], f["path"] + "/placeholder") for f in list(self.folders.values()) if f["namespace"] in self.docs.namespaces]
        for namespace, path in paths:
            parts = path.split("/")
            for count in range(1, len(parts)):
                parent = "/".join(parts[:count])
                if (namespace, parent) not in occupied:
                    fid = "folder-" + hashlib.sha256((namespace + "\0" + parent).encode()).hexdigest()[:32]
                    if fid in self.folders:
                        self.fail("folder_id_collision", 409)
                    self.folders[fid] = {"namespace": namespace, "path": parent}
                    occupied[(namespace, parent)] = fid

    def validate(self):
        paths = set()
        for folder in self.folders.values():
            key = (folder["namespace"], folder["path"])
            if key in paths:
                self.fail("path_exists", 409)
            paths.add(key)
        for record in self.records.values():
            key = (record["namespace"], record["path"])
            if key in paths:
                self.fail("path_exists", 409)
            paths.add(key)

    def etag(self, namespace):
        return fingerprint({"namespace": namespace,
                            "records": {k: r for k, r in self.records.items() if r["namespace"] == namespace},
                            "folders": {k: f for k, f in self.folders.items() if f["namespace"] == namespace}})

    def condition(self, match, expected, none_match=None):
        if none_match is not None or not isinstance(match, str) or not STRONG_ETAG.fullmatch(match):
            self.fail("precondition_required", 428)
        if match != expected:
            self.fail("etag_mismatch", 412)

    def document(self, sid):
        if not isinstance(sid, str) or not DOCUMENT_ID.fullmatch(sid):
            self.fail("invalid_document_id", 400)
        record = self.records.get(sid)
        if record and record["namespace"] not in self.docs.namespaces:
            self.fail("namespace_not_allowed", 403)
        if record is None or not self.docs.visible(record):
            self.fail("not_found", 404)
        return record

    def folder(self, fid):
        if not isinstance(fid, str) or not FOLDER_ID.fullmatch(fid):
            self.fail("invalid_folder_id", 400)
        folder = self.folders.get(fid)
        if folder and folder["namespace"] not in self.docs.namespaces:
            self.fail("namespace_not_allowed", 403)
        if folder is None:
            self.fail("not_found", 404)
        return folder

    def descendants(self, folder):
        ns, path = folder["namespace"], folder["path"]
        records = {k: r for k, r in self.records.items() if r["namespace"] == ns and below(r["path"], path)}
        folders = {k: f for k, f in self.folders.items() if f["namespace"] == ns and below(f["path"], path)}
        return records, folders

    def describe_folder(self, fid):
        folder = self.folder(fid)
        records, folders = self.descendants(folder)
        return {"id": fid, "namespace": folder["namespace"], "path": folder["path"], **updated_at(folder),
                "name": folder["path"].rsplit("/", 1)[-1],
                "etag": fingerprint({"records": records, "folders": folders}),
                "documentCount": sum(self.docs.visible(r) for r in records.values()),
                "folderCount": len(folders) - 1,
                "hasUnsupportedEntries": any(not self.docs.visible(r) for r in records.values())}

    def snapshot(self, namespace, path="", after="", limit=100, sort="id-asc"):
        self.namespace(namespace)
        if sort not in {"id-asc", "updated-desc"}:
            self.fail("invalid_sort", 400)
        if path:
            self.path(path)
            if not any(f["namespace"] == namespace and f["path"] == path for f in self.folders.values()):
                self.fail("not_found", 404)
        entries = []
        for fid, folder in self.folders.items():
            if folder["namespace"] == namespace and folder["path"].rpartition("/")[0] == path:
                entries.append({"kind": "folder", **self.describe_folder(fid)})
        for sid, record in self.records.items():
            if self.docs.visible(record) and record["namespace"] == namespace and record["path"].rpartition("/")[0] == path:
                entries.append({"kind": "document", **self.docs.describe(record)})
        entries.sort(key=lambda e: e["id"])
        if sort == "updated-desc":
            # Canonical UTC strings have fixed precision. Stable sorting keeps
            # equal timestamps (and missing timestamps) in ascending ID order.
            entries.sort(key=lambda e: e.get("updatedAt", ""), reverse=True)
            if after:
                anchor = next((i for i, entry in enumerate(entries) if entry["id"] == after), None)
                if anchor is None:
                    self.fail("invalid_cursor", 400)
                entries = entries[anchor + 1:]
        else:
            entries = [e for e in entries if e["id"] > after]
        page = entries[:limit]
        return 200, {"namespace": namespace, "path": path, "etag": self.etag(namespace), "entries": page,
                     "nextCursor": page[-1]["id"] if len(entries) > limit else None}

    def create_folder(self, fid, value, match, none_match):
        if not FOLDER_ID.fullmatch(fid):
            self.fail("invalid_folder_id", 400)
        if none_match != "*" or match is not None:
            self.fail("precondition_required", 428)
        if fid in self.folders:
            self.fail("etag_mismatch", 412)
        self.fields(value, {"namespace", "path"})
        folder = {"namespace": self.namespace(value["namespace"]), "path": self.path(value["path"])}
        self.folders[fid] = folder
        self.validate()
        self.derive()
        self.validate()
        self.commit()
        return 201, self.describe_folder(fid)

    def commit(self, deleted_keys=()):
        # Persist inferred parents as well, so their IDs survive subsequent moves.
        self.derive()
        self.validate()
        # A folder reflects committed changes anywhere in its subtree,
        # including both locations of a move and the last child's deletion.
        # Derivation during GET remains in memory and never assigns a date.
        locations = set()
        for before, after in ((self.before_records, self.records), (self.before_folders, self.folders)):
            for sid in before.keys() | after.keys():
                if before.get(sid) != after.get(sid):
                    for record in (before.get(sid), after.get(sid)):
                        if record is not None:
                            locations.add((record["namespace"], record["path"]))
        now = time.time()
        for fid, folder in self.folders.items():
            if fid not in self.before_folders or any(ns == folder["namespace"] and below(path, folder["path"])
                                                   for ns, path in locations):
                folder["updated"] = now
        self.catalog.commit(self.records, self.folders, deleted_keys)

    def stage(self, source, raw, previous=None):
        record = self.docs.files.stage(source, raw, previous)
        # Native WikiFiles elides updated-only changes. An accepted save still
        # persists its commit time, including an identical content save.
        record = {**record, "updated": source["updated"]}
        target = self.docs.files.target(record["key"])
        sync_file(target)
        for directory in (target.parent, *target.parent.parents):
            sync_directory(directory)
            if directory == self.docs.data:
                break
        return record

    def patch_document(self, sid, value, match, none_match):
        record = self.document(sid)
        self.condition(match, self.docs.describe(record)["etag"], none_match)
        self.fields(value, set(), {"path", "title"})
        if not value:
            self.fail("invalid_input", 400)
        source = deepcopy(record)
        if "path" in value:
            source["path"] = self.path(value["path"], True)
        if "title" in value:
            source["title"] = self.docs.text(value["title"], 4096, False)
        if source["path"] != record["path"]:
            source["metadata"]["larm_editor_location_v1"] = {"namespace": source["namespace"], "path": source["path"]}
        source["updated"] = time.time()
        source["metadata"] = json.dumps(source["metadata"], ensure_ascii=False)
        self.records[sid] = self.stage(source, self.docs.files.read(record), record)
        self.commit()
        return 200, self.docs.describe(self.records[sid], True)

    def operate(self, value, match, none_match=None):
        self.fields(value, {"namespace", "action", "items"})
        ns = self.namespace(value["namespace"])
        self.condition(match, self.etag(ns), none_match)
        action, items = value["action"], value["items"]
        if action not in {"move", "copy", "delete"} or not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            self.fail("invalid_input", 400)
        refs, selected = set(), []
        for item in items:
            self.fields(item, {"kind", "id"} | ({"path"} if action != "delete" else set())
                        | ({"newId"} if action == "copy" else set()))
            kind, sid = item["kind"], item["id"]
            if kind not in {"document", "folder"} or not isinstance(sid, str) or (kind, sid) in refs:
                self.fail("invalid_input", 400)
            refs.add((kind, sid))
            source = self.document(sid) if kind == "document" else self.folder(sid)
            if source["namespace"] != ns:
                self.fail("namespace_not_allowed", 403)
            selected.append((item, source))
        roots = []
        for item, source in selected:
            if any(other["kind"] == "folder" and other["id"] != item["id"] and below(source["path"], parent["path"])
                   for other, parent in selected):
                if action == "delete":
                    continue
                self.fail("overlapping_selection", 400)
            roots.append((item, source))
        planned, touched, copy_bytes = [], set(), 0
        for item, source in roots:
            sid = item["id"]
            records, folders = ({sid: source}, {}) if item["kind"] == "document" else self.descendants(source)
            if any(not self.docs.visible(r) for r in records.values()):
                self.fail("unsupported_items", 409)
            touched.update(records)
            touched.update(folders)
            if action != "delete":
                destination = self.path(item["path"], item["kind"] == "document")
                if item["kind"] == "folder" and below(destination, source["path"]):
                    self.fail("invalid_destination", 409)
            else:
                destination = None
            if action == "copy":
                regex = DOCUMENT_ID if item["kind"] == "document" else FOLDER_ID
                if not isinstance(item["newId"], str) or not regex.fullmatch(item["newId"]):
                    self.fail("invalid_input", 400)
                copy_bytes += sum(len(self.docs.files.read(r).encode()) + len(r["metadata"].get("larm_editor_recovery_v1", "").encode()) for r in records.values())
            planned.append((item, source, records, folders, destination))
        if len(touched) > MAX_AFFECTED or copy_bytes > MAX_COPY_BYTES:
            self.fail("operation_too_large", 413)
        deleted_keys, results = [], []
        for item, source, records, folders, destination in planned:
            if action == "delete":
                for sid, record in records.items():
                    # Validate every current body before changing the catalog.
                    self.docs.describe(record)
                    deleted_keys.append(record["key"])
                    self.records.pop(sid)
                for fid in folders:
                    self.folders.pop(fid)
                results.append({"kind": item["kind"], "id": item["id"], "deleted": True})
                continue
            mapping = {}
            for sid, record in records.items():
                target_id = sid if action == "move" else item["newId"] if sid == item["id"] else copied_id(item["newId"], sid)
                if action == "copy" and target_id in self.records:
                    self.fail("etag_mismatch", 412)
                path = destination + record["path"][len(source["path"]):]
                self.path(path, True)
                metadata = deepcopy(record["metadata"])
                if path != record["path"]:
                    # The deployed Store.replace skips a path-only change if
                    # revision/title/metadata match. This file metadata change
                    # lets the existing sync update its derived row, no SQL here.
                    metadata["larm_editor_location_v1"] = {"namespace": ns, "path": path}
                target = {**record, "id": target_id, "path": path, "updated": time.time(),
                          "metadata": json.dumps(metadata, ensure_ascii=False)}
                self.records[target_id] = self.stage(target, self.docs.files.read(record), record if action == "move" else None)
                mapping[sid] = target_id
            for fid, folder in folders.items():
                target_id = fid if action == "move" else item["newId"] if fid == item["id"] else copied_id(item["newId"], fid)
                if action == "copy" and target_id in self.folders:
                    self.fail("etag_mismatch", 412)
                path = destination + folder["path"][len(source["path"]):]
                self.path(path)
                self.folders[target_id] = {"namespace": ns, "path": path}
                mapping[fid] = target_id
            results.append({"kind": item["kind"], "id": item["id"] if action == "move" else item["newId"],
                            "sourceId": item["id"], "ids": mapping})
        self.commit(deleted_keys)
        return 200, {"namespace": ns, "etag": self.etag(ns), "items": results}

    def single(self, resource, method, sid, value, match, none_match, recursive=False):
        source = self.document(sid) if resource == "documents" else self.folder(sid)
        current = self.docs.describe(source)["etag"] if resource == "documents" else self.describe_folder(sid)["etag"]
        self.condition(match, current, none_match)
        ns = source["namespace"]
        if method == "DELETE":
            if value is not None:
                self.fail("body_not_allowed", 400)
            if resource == "folders" and not recursive:
                records, folders = self.descendants(source)
                if records or len(folders) > 1:
                    self.fail("folder_not_empty", 409)
            item, action = {"kind": "document" if resource == "documents" else "folder", "id": sid}, "delete"
        else:
            action = "copy" if method == "COPY" else "move"
            self.fields(value, {"id", "path"} if action == "copy" else {"path"})
            item = {"kind": "document" if resource == "documents" else "folder", "id": sid, "path": value["path"]}
            if action == "copy":
                item["newId"] = value["id"]
        self.operate({"namespace": ns, "action": action, "items": [item]}, self.etag(ns))
        if method == "DELETE":
            return 200, {"id": sid, "deleted": True}
        target = item.get("newId", sid)
        return (201 if method == "COPY" else 200), self.docs.describe(self.records[target], True) if resource == "documents" else self.describe_folder(target)
