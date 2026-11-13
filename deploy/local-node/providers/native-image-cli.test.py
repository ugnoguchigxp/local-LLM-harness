"""Exercise the CLI boundary using tiny processes, with no image library or GPU."""
import importlib.util
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load("image_native", "qwen-image21-turbo-provider.py")
cli = load("image_cli", "native-image-cli.py")


class CliProviderTest(unittest.TestCase):
    def provider(self, script, available=lambda: 90 * 1024**3):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        engine = Path(temp.name) / "engine.py"
        engine.write_text("#!/usr/bin/env python3\n" + script)
        engine.chmod(0o700)
        provider = cli.provider_type(native.Provider, available)([str(engine)], "", Path(temp.name))
        provider.start()
        self.addCleanup(provider.close)
        return provider

    def test_exact_prompt_is_private_and_not_in_command_and_temporary_files_are_removed(self):
        prompt = "  猫の絵\n'quoted'; --  "
        provider = self.provider('''import sys, pathlib, os
args=sys.argv
prompt=pathlib.Path(args[args.index('--prompt-file')+1])
assert prompt.stat().st_mode & 0o777 == 0o600
assert prompt.parent.stat().st_mode & 0o777 == 0o700
assert '-W' in args and '-H' in args and '--seed' in args
pathlib.Path(args[args.index('-o')+1]).write_bytes(prompt.read_bytes())
''')
        popen = subprocess.Popen
        commands = []
        def launch(command, **kwargs):
            commands.append(command)
            return popen(command, **kwargs)
        with patch.object(cli.subprocess, "Popen", side_effect=launch):
            self.assertEqual(provider.generate_raw(prompt, 512, 512, 42), prompt.encode())
        self.assertFalse(Path(commands[0][commands[0].index('--prompt-file') + 1]).exists())
        self.assertNotIn(prompt, commands[0])
        self.assertIsNotNone(provider.child.poll())

    def test_failed_or_missing_native_output_cannot_succeed(self):
        for script in ("raise SystemExit(1)\n", "pass\n"):
            provider = self.provider(script)
            with self.assertRaises(RuntimeError):
                provider.generate_raw("cat", 512, 512, 0)
            self.assertIsNotNone(provider.child.poll())

    def test_memory_floor_terminates_owned_process(self):
        provider = self.provider("import time\ntime.sleep(30)\n", lambda: 15 * 1024**3)
        with self.assertRaisesRegex(RuntimeError, "memory floor"):
            provider.generate_raw("cat", 512, 512, 0)
        self.assertIsNotNone(provider.child.poll())

    def test_cancel_terminates_owned_process_and_returns(self):
        provider = self.provider("import time\ntime.sleep(30)\n")
        errors = []
        def generate():
            try:
                provider.generate_raw("cat", 512, 512, 0)
            except RuntimeError as error:
                errors.append(error)
        thread = threading.Thread(target=generate)
        thread.start()
        deadline = time.monotonic() + 3
        while provider.child is None and time.monotonic() < deadline:
            time.sleep(.01)
        provider.close()
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsNotNone(provider.child.poll())

    def test_timeout_terminates_owned_process(self):
        provider = self.provider("import time\ntime.sleep(30)\n")
        with patch.object(cli.time, "monotonic", side_effect=[0, 851]):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                provider.generate_raw("cat", 512, 512, 0)
        self.assertIsNotNone(provider.child.poll())


if __name__ == "__main__":
    unittest.main()
