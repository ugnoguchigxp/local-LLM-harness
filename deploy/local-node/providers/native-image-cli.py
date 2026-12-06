"""Run a configured native CLI while sharing image persistence with HTTP engines."""
import subprocess
import tempfile
import time
from pathlib import Path


def provider_type(base, available_bytes):
    class CliProvider(base):
        def start(self):
            self.closed.clear()

        def generate_raw(self, prompt, engine_width, engine_height, seed):
            with tempfile.TemporaryDirectory(prefix="larm-image-") as directory:
                root = Path(directory)
                prompt_file, output = root / "prompt.txt", root / "image.png"
                prompt_file.write_text(prompt, encoding="utf-8")
                prompt_file.chmod(0o600)
                command = [*self.command, "--prompt-file", str(prompt_file), "-W", str(engine_width),
                    "-H", str(engine_height), "--seed", str(seed), "-o", str(output)]
                # Native engine diagnostics may include the prompt; never journal them.
                with (root / "engine.log").open("wb") as diagnostics:
                    if self.closed.is_set():
                        raise RuntimeError("image generation cancelled")
                    self.child = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                        stdout=diagnostics, stderr=subprocess.STDOUT, start_new_session=True)
                    deadline = getattr(self, "generation_deadline", time.monotonic() + 850)
                    try:
                        while self.child.poll() is None:
                            if self.closed.is_set():
                                raise RuntimeError("image generation cancelled")
                            if available_bytes() < 16 * 1024**3:
                                raise RuntimeError("generation stopped at the 16 GiB memory floor")
                            if time.monotonic() >= deadline:
                                raise RuntimeError("image generation timed out")
                            time.sleep(0.2)
                        if self.closed.is_set() or self.child.returncode != 0:
                            raise RuntimeError("native image engine failed")
                        if output.is_symlink() or not output.is_file() or not 0 < output.stat().st_size <= 32 * 1024**2:
                            raise RuntimeError("native image engine did not produce a valid output file")
                        return output.read_bytes()
                    finally:
                        if self.child.poll() is None:
                            self.close()
    return CliProvider
