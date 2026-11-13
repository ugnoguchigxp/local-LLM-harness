import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("install", Path(__file__).parents[1] / "scripts/install-docling-files.py")
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


class InstallTest(unittest.TestCase):
    def test_plan_uses_effective_storage_and_updates_controller_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "different-docling-data"
            (data / "content/manifests").mkdir(parents=True)
            (data / "content/manifests/wiki.json").write_text('{"version":1,"articles":{}}')
            (data / ".write-lock").touch()
            site = root / "site-packages"
            for relative in ("docling_desk/knowledge/files.py", "docling_desk/operations/backup.py"):
                path = site / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# test deployed library")
            app_env = root / "app.env"
            app_env.write_text(f'DOCLING_DATA_DIR="{data}"\n')
            app = root / install.APP
            app.write_text('[Service]\nExecStart=/usr/bin/python3 -m uvicorn docling_lifecycle:create_app --factory --port 28766\n')
            gateway = root / install.GATEWAY
            gateway.write_text('[Service]\nWorkingDirectory=/old/release\nExecStart=/usr/bin/bun /old/release/gateway.js\n')
            environment = f'PYTHONPATH={site} DOCLING_DATA_DIR=/wrong/source/path DOCLING_ENV_FILE=/dev/null DOCLING_STATE_DIR={root}/state DOCLING_CACHE_DIR={root}/cache DOCLING_MODELS_DIR={root}/models'
            process_path = root / "process.json"
            process = {"version": 1, "user": "larm-docling", "release": "deployed-release", "unitHashes": {}, "assetHashes": {},
                       "storage": {"mountPoint": str(root), "filesystemUuid": "fixture-uuid", "dataRoot": str(root)}}
            process["manifestDigest"] = install.checksum(install.canonical(process))
            process_path.write_text(json.dumps(process))
            services = root / "active-services.json"
            services.write_text(json.dumps({"services": {"docling-desk": {"deployment": {"manifestDigest": process["manifestDigest"]}}}}))
            stage = root / "stage"
            stage.mkdir()
            hashes = {}
            for name in install.ASSETS:
                (stage / name).write_text("# test bundle")
                hashes[name] = install.checksum((stage / name).read_bytes())
            digest = install.checksum(install.canonical(hashes))
            (stage / "bundle.json").write_text(json.dumps({"schemaVersion": 1, "files": hashes, "bundleDigest": digest}))
            values = {(install.APP, "FragmentPath"): str(app), (install.GATEWAY, "FragmentPath"): str(gateway),
                      (install.APP, "DropInPaths"): "", (install.APP, "Environment"): environment,
                      (install.APP, "EnvironmentFiles"): f"{app_env} (ignore_errors=no)",
                      (install.DAEMON, "Environment"): f"LARM_LOCAL_SERVICES_FILE={services}",
                      (install.DAEMON, "EnvironmentFiles"): "", (install.APP, "User"): "larm-docling", (install.APP, "Group"): "larm-docling"}
            with patch.object(install, "show", side_effect=lambda unit, key: values[(unit, key)]), \
                    patch.object(install, "protected", side_effect=Path), patch.object(install, "PROCESS", process_path), \
                    patch.object(install.subprocess, "check_output", return_value=json.dumps({"filesystems": [{"uuid": "fixture-uuid", "options": "rw"}]})):
                files, assets, destination, group, binding = install.prepare(stage, ["eumenes"], pwd.getpwuid(os.getuid()).pw_name, digest)
            self.assertEqual(binding["dataDir"], str(data))
            self.assertIn(f"--app-dir {destination}", files[app].decode())
            updated = json.loads(files[process_path])
            self.assertEqual(updated["unitHashes"][app.name], install.checksum(files[app]))
            self.assertEqual(json.loads(files[services])["services"]["docling-desk"]["deployment"]["manifestDigest"], updated["manifestDigest"])
            unit = files[Path("/etc/systemd/system") / install.WORKER].decode()
            self.assertIn("RestrictAddressFamilies=AF_UNIX", unit)
            self.assertIn(f"ReadWritePaths={data}/content {data}/.write-lock", unit)
            self.assertNotIn("ReadWritePaths=" + str(data) + "\n", unit)
            self.assertNotIn("--app-dir", app.read_text())
            self.assertEqual(binding["files"][str(app)], install.checksum(files[app]))


if __name__ == "__main__":
    unittest.main()
