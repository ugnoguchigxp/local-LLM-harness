#!/usr/bin/env python3
"""Install the file-only worker and retire old Wiki ingress. Default: review only.

Read storage and runtimes from effective deployed units, never repository defaults.
Requires the existing resident GET/PUT daemon integration before --apply.
For library extensions, update the consumer and this worker before deploying
the daemon release that advertises the new methods.
Does not start/stop Docling or alter its SQLite, documents or search indexes.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import tempfile

APP = "larm-local-service-docling-desk-app.service"
GATEWAY = "larm-docling-gateway.service"
DAEMON = "larm-daemon.service"
WORKER = "larm-docling-files.service"
CONFIG = Path("/etc/larm-local-services/docling-desk")
PROCESS = Path("/etc/larm-local-services/process/docling-desk.json")
SOCKET = "/run/larm-docling-files/files.sock"
ASSETS = {"worker.py", "file_catalog.py", "file_library.py", "gateway.js", "docling_lifecycle.py"}


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def checksum(raw):
    return hashlib.sha256(raw).hexdigest()


def show(unit, key):
    return subprocess.check_output(["systemctl", "show", unit, "-p", key, "--value"], text=True).strip()


def protected(path):
    path = Path(path)
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted_deployment_file")
    return path


def effective_environment(unit):
    result = dict(part.split("=", 1) for part in shlex.split(show(unit, "Environment")) if "=" in part)
    files = []
    for filename, optional in re.findall(r'(\S+) \(ignore_errors=(yes|no)\)', show(unit, "EnvironmentFiles")):
        path = Path(filename)
        if not path.exists() and optional == "yes":
            continue
        protected(path)
        files.append(path)
        # Fail on systemd constructs we cannot interpret exactly; never source a shell file.
        for line in path.read_text().splitlines():
            if not line.strip() or line.lstrip().startswith(("#", ";")):
                continue
            if "=" not in line or line.rstrip().endswith("\\"):
                raise ValueError("unsupported_environment_file_syntax")
            key, raw = line.split("=", 1)
            values = shlex.split(raw, comments=False)
            if len(values) > 1:
                raise ValueError("unsupported_environment_file_value")
            result[key] = values[0] if values else ""
    return result, files


def safe_value(value):
    if not re.fullmatch(r"[A-Za-z0-9_./:@+-]+", value):
        raise ValueError("unsupported_deployment_path")
    return value


def replace_directive(text, name, value):
    pattern = re.compile(r"^" + re.escape(name) + r"=.*$", re.MULTILINE)
    if len(pattern.findall(text)) != 1:
        raise ValueError("unexpected_unit_layout")
    return pattern.sub(lambda _: name + "=" + value, text)


def executable(text):
    lines = re.findall(r"^ExecStart=(.+)$", text, re.MULTILINE)
    if len(lines) != 1:
        raise ValueError("unexpected_exec_start")
    return shlex.split(lines[0])


def prepare(stage, namespaces, daemon_user, expected):
    manifest = json.loads((stage / "bundle.json").read_text())
    if set(manifest.get("files", {})) != ASSETS or manifest.get("schemaVersion") != 1:
        raise ValueError("invalid_bundle")
    bundle = checksum(canonical(manifest["files"]))
    if bundle != manifest.get("bundleDigest") or (expected and bundle != expected):
        raise ValueError("bundle_digest_changed")
    assets = {}
    for name, digest in manifest["files"].items():
        source = stage / name
        if source.is_symlink() or checksum(source.read_bytes()) != digest:
            raise ValueError("bundle_asset_changed")
        assets[name] = source.read_bytes()
    destination = Path("/opt/larm-local-services/docling-files") / bundle
    app = protected(show(APP, "FragmentPath"))
    gateway = protected(show(GATEWAY, "FragmentPath"))
    if show(APP, "DropInPaths"):
        raise ValueError("unexpected_docling_dropins")
    env, env_files = effective_environment(APP)
    daemon_env, _ = effective_environment(DAEMON)
    services_path = protected(daemon_env["LARM_LOCAL_SERVICES_FILE"])
    data = Path(env["DOCLING_DATA_DIR"])
    if not data.is_absolute() or data.resolve() != data or not data.is_dir():
        raise ValueError("invalid_effective_docling_data")
    if not (data / "content/manifests/wiki.json").is_file() or not (data / ".write-lock").is_file():
        raise ValueError("docling_catalog_must_already_be_initialized")
    for item in (data / "content/manifests/wiki.json", data / ".write-lock"):
        if item.resolve() != item:
            raise ValueError("unsafe_storage")
    if any(not n or len(n.encode()) > 256 for n in namespaces):
        raise ValueError("invalid_namespace")
    original_process = protected(PROCESS).read_bytes()
    process = json.loads(original_process)
    if checksum(canonical({k: v for k, v in process.items() if k != "manifestDigest"})) != process["manifestDigest"]:
        raise ValueError("process_descriptor_changed")
    for name, digest in process["unitHashes"].items():
        if checksum(protected(Path("/etc/systemd/system") / name).read_bytes()) != digest:
            raise ValueError("registered_unit_changed")
    old_app = app.read_text()
    app_argv = executable(old_app)
    app_arguments = app_argv[3:]
    if app_arguments[:1] == ["--app-dir"]:
        app_arguments = app_arguments[2:]
    if app_argv[1:3] != ["-m", "uvicorn"] or app_arguments[:1] != ["docling_lifecycle:create_app"]:
        raise ValueError("unsupported_docling_entrypoint")
    python = safe_value(app_argv[0])
    protected(python)
    new_app = replace_directive(old_app, "ExecStart", " ".join([python, "-m", "uvicorn", "--app-dir", str(destination), *app_arguments]))
    old_gateway = gateway.read_text()
    bun = safe_value(executable(old_gateway)[0])
    protected(bun)
    new_gateway = replace_directive(old_gateway, "ExecStart", f"{bun} {destination}/gateway.js")
    new_gateway = replace_directive(new_gateway, "WorkingDirectory", str(destination))
    process["unitHashes"][app.name] = checksum(new_app.encode())
    for name, digest in manifest["files"].items():
        process["assetHashes"][str(destination / name)] = digest
    process["manifestDigest"] = checksum(canonical({k: v for k, v in process.items() if k != "manifestDigest"}))
    services = json.loads(services_path.read_text())
    docling = services["services"]["docling-desk"]
    if docling["deployment"]["manifestDigest"] != json.loads(original_process)["manifestDigest"]:
        raise ValueError("daemon_and_controller_registration_differ")
    docling["deployment"]["manifestDigest"] = process["manifestDigest"]
    worker_user = show(APP, "User")
    worker_group = show(APP, "Group") or worker_user
    daemon_group = pwd.getpwnam(daemon_user).pw_gid
    if worker_user != process["user"] or not worker_user or worker_user == "root":
        raise ValueError("non_root_deployed_user_required")
    safe_value(worker_user)
    safe_value(worker_group)
    safe_value(str(data))
    # Preserve the mount identity/reserve from the registered deployment.
    mount = process["storage"]
    observed = json.loads(subprocess.check_output(["findmnt", "--json", "--mountpoint", mount["mountPoint"], "--output", "UUID,OPTIONS"], text=True))["filesystems"]
    if len(observed) != 1 or observed[0]["uuid"] != mount["filesystemUuid"] or "rw" not in observed[0]["options"].split(","):
        raise ValueError("registered_storage_unavailable")
    if Path(mount["dataRoot"]) not in data.parents:
        raise ValueError("data_outside_registered_storage")
    for field in ("DOCLING_ENV_FILE", "DOCLING_DATA_DIR", "DOCLING_STATE_DIR", "DOCLING_CACHE_DIR", "DOCLING_MODELS_DIR", "PYTHONPATH"):
        safe_value(env[field])
    files = {app: new_app.encode(), gateway: new_gateway.encode(), PROCESS: json.dumps(process, indent=2, sort_keys=True).encode(),
             services_path: json.dumps(services, indent=2, sort_keys=True).encode()}
    fingerprints = {str(path): checksum(raw) for path, raw in files.items() if path != gateway}
    for path in env_files:
        fingerprints[str(path)] = checksum(path.read_bytes())
    for relative in ("docling_desk/knowledge/files.py", "docling_desk/operations/backup.py"):
        candidates = [Path(p) / relative for p in env["PYTHONPATH"].split(":") if (Path(p) / relative).is_file()]
        if len(candidates) != 1:
            raise ValueError("ambiguous_deployed_docling_package")
        path = protected(candidates[0])
        fingerprints[str(path)] = checksum(path.read_bytes())
    binding = {"dataDir": str(data), "namespaces": sorted(set(namespaces)), "files": fingerprints,
               "doclingRelease": process["release"], "fileApiBundle": bundle}
    files[CONFIG / "files-binding.json"] = json.dumps(binding, indent=2).encode()
    import grp
    group = grp.getgrgid(daemon_group).gr_name
    unit = f'''[Unit]
Description=LARM resident Docling document files (no application or inference)
RequiresMountsFor={data}
[Service]
Type=simple
User={worker_user}
Group={group}
SupplementaryGroups={worker_group}
ExecStart={python} {destination}/worker.py --socket {SOCKET} --binding {CONFIG}/files-binding.json
RuntimeDirectory=larm-docling-files
RuntimeDirectoryMode=0750
UMask=0077
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX
CapabilityBoundingSet=
ReadWritePaths={data}/content {data}/.write-lock
MemoryMax=536870912
TasksMax=32
TimeoutStopSec=30
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONNOUSERSITE=1
Environment=DOCLING_ENV_FILE=/dev/null
'''
    for key in ("PYTHONPATH", "DOCLING_DATA_DIR", "DOCLING_STATE_DIR", "DOCLING_CACHE_DIR", "DOCLING_MODELS_DIR"):
        unit += f'Environment="{key}={env[key]}"\n'
    unit += '[Install]\nWantedBy=multi-user.target\n'
    files[Path("/etc/systemd/system") / WORKER] = unit.encode()
    files[Path("/etc/systemd/system/larm-daemon.service.d/76-docling-files.conf")] = f'[Service]\nEnvironment=LARM_DOCLING_FILES_SOCKET={SOCKET}\n'.encode()
    return files, assets, destination, worker_group, binding


def atomic(path, raw, mode=0o644):
    for parent in (path.parent, *path.parent.parents):
        if parent.exists() or parent.is_symlink():
            protected(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("unsafe_destination")
    fd, temporary = tempfile.mkstemp(prefix=".docling-files-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--namespace", action="append", required=True)
    parser.add_argument("--daemon-user", required=True)
    parser.add_argument("--expected-digest")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    files, assets, destination, worker_group, binding = prepare(args.stage, args.namespace, args.daemon_user, args.expected_digest)
    print(json.dumps({"fileApiBundle": binding["fileApiBundle"], "doclingRelease": binding["doclingRelease"],
        "dataDir": binding["dataDir"], "namespaces": binding["namespaces"], "replace": [str(p) for p in files],
        "start": [WORKER], "restart": [DAEMON, GATEWAY], "startDocling": False, "apply": args.apply}))
    if not args.apply:
        return
    if os.geteuid() != 0 or not args.expected_digest:
        raise ValueError("administrator_and_explicit_bundle_digest_required")
    # Keep the process controller from starting Docling during the configuration switch.
    with Path("/var/lib/larm-local-services/observations/.docling-desk.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if show(APP, "ActiveState") != "inactive":
            raise ValueError("docling_must_be_stopped_before_installation")
        daemon_argv = show(DAEMON, "ExecStart")
        match = re.search(r"argv\[\]=\S+ run (\S+)/apps/daemon/src/main.ts", daemon_argv)
        if not match or "registerDoclingDocumentRoutes" not in (Path(match[1]) / "apps/daemon/src/app.ts").read_text():
            raise ValueError("deploy_updated_larm_daemon_release_first")
        # Re-read under the deployment lock before placing anything.
        fresh = prepare(args.stage, args.namespace, args.daemon_user, args.expected_digest)
        if fresh[:3] != (files, assets, destination):
            raise ValueError("deployment_changed_during_preparation")
        backup = Path(tempfile.mkdtemp(prefix="docling-files-install-", dir="/var/lib/larm-local-services"))
        for path in files:
            if path.exists():
                shutil.copy2(path, backup / path.as_posix().replace("/", "_"))
        for name, raw in assets.items():
            atomic(destination / name, raw)
        for path, raw in files.items():
            atomic(path, raw)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", WORKER], check=True)
        subprocess.run(["systemctl", "restart", WORKER], check=True)
        subprocess.run(["systemctl", "restart", DAEMON, GATEWAY], check=True)
        if show(APP, "ActiveState") != "inactive":
            raise ValueError("unexpected_docling_activation")
        print(json.dumps({"installed": True, "doclingStopped": True, "configurationBackup": str(backup),
                          "acceptance": "run authenticated HTTP tests separately; installation is not inference acceptance"}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # No environment contents, credentials, or document content in diagnostics.
        print(json.dumps({"installed": False, "error": type(error).__name__, "reason": str(error) if isinstance(error, ValueError) else "deployment_inspection_or_installation_failed"}))
        raise SystemExit(1)
