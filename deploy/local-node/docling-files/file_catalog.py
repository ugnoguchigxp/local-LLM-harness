"""Atomic publication of WikiFiles plus logical folder metadata, under its lock.

Linux renameat2 exchanges the entire manifests directory at one commit point.
Docling's native WikiFiles remains the article serializer. No database is opened.
The cleanup intent is crash recovery, not a receipt or an independent history.
"""
import ctypes
import json
import os
import re
import shutil
from uuid import uuid4

FOLDERS = "docling-files-folders.json"
PENDING = "docling-files-cleanup.json"
STAGING = re.compile(r"\.larm-manifests-[a-f0-9]{32}\Z")


def sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def checked_tree(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("unsafe_manifest_directory")
    for entry in path.rglob("*"):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise ValueError("unsafe_manifest_entry")


def exchange(first, second):
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(first), -100, os.fsencode(second), 2) != 0:
        raise OSError(ctypes.get_errno(), "manifest_exchange_failed")


class Catalog:
    def __init__(self, files):
        self.files = files
        self.directory = files.manifest.parent

    def folders(self):
        path = self.directory / FOLDERS
        if not path.exists():
            return {}
        if path.is_symlink():
            raise ValueError("unsafe_folder_catalog")
        value = json.loads(path.read_bytes())
        if set(value) != {"version", "folders"} or value["version"] != 1 or not isinstance(value["folders"], dict):
            raise ValueError("unsupported_folder_catalog")
        return value["folders"]

    def recover(self, records):
        """Finish only a published cleanup, never replay a user mutation."""
        checked_tree(self.directory)
        # A killed publisher may have exchanged directories but not yet fsynced
        # their parent. Make the observed commit durable before removing any
        # body or old manifest that a power-loss rollback could otherwise need.
        sync_directory(self.files.root)
        sync_directory(self.directory)
        pending = self.directory / PENDING
        if pending.exists():
            value = json.loads(pending.read_bytes())
            if set(value) != {"version", "keys"} or value["version"] != 1 or not isinstance(value["keys"], list):
                raise ValueError("invalid_cleanup_intent")
            referenced = {record["key"] for record in records.values()}
            targets = [self.files.target(key) for key in value["keys"] if key not in referenced]
            for target in targets:
                target.unlink(missing_ok=True)
                sync_directory(target.parent)
            if any(target.exists() for target in targets):
                raise OSError("cleanup_readback_failed")
            pending.unlink()
            sync_directory(self.directory)
        # These contain uncommitted metadata or the replaced directory. Native
        # readers never use them; no original body is removed by this sweep.
        for path in self.files.root.iterdir():
            if STAGING.fullmatch(path.name):
                checked_tree(path)
                shutil.rmtree(path)
                sync_directory(self.files.root)

    def commit(self, records, folders, deleted_keys=()):
        checked_tree(self.directory)
        previous = self.files.load()
        stage = self.files.root / (".larm-manifests-" + uuid4().hex)
        shutil.copytree(self.directory, stage)
        # Reuse the native serializer without publishing its result separately
        # from the folder catalog. Preserve every other manifest byte-for-byte.
        staged_files = type(self.files)(self.files.root.parent)
        staged_files.manifest = stage / self.files.manifest.name
        staged_files.publish(records)
        (stage / FOLDERS).write_bytes(json.dumps({"version": 1, "folders": folders}, ensure_ascii=False).encode())
        referenced = {record["key"] for record in records.values()}
        keys = sorted(set(deleted_keys) - referenced)
        if keys:
            (stage / PENDING).write_bytes(json.dumps({"version": 1, "keys": keys}).encode())
        for path in stage.rglob("*"):
            if path.is_file():
                sync_file(path)
        directories = [stage, *(p for p in stage.rglob("*") if p.is_dir())]
        for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            sync_directory(path)
        sync_directory(self.files.root)
        exchange(stage, self.directory)
        sync_directory(self.files.root)
        if self.files.load() != records or self.folders() != folders:
            raise OSError("publication_readback_failed")
        for sid, record in records.items():
            if previous.get(sid) != record:
                self.files.read(record)
        self.recover(records)
