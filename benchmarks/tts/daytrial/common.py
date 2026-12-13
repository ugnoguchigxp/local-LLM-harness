from __future__ import annotations

import hashlib
import json
import os
import signal
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

PROTOCOL = "voice-matched-all-dev-v3"


def sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)


def edit_distance(a: Sequence[str], b: Sequence[str]) -> int:
    previous = list(range(len(b) + 1))
    for i, left in enumerate(a, 1):
        current = [i]
        for j, right in enumerate(b, 1):
            current.append(min(current[-1] + 1, previous[j] + 1,
                               previous[j - 1] + (left != right)))
        previous = current
    return previous[-1]


def run_logged(command: list[str], log: Path, *, timeout: float,
               cwd: Path | None = None, env: dict | None = None) -> int:
    """Bound the entire process group, including a hung codec or training loader."""
    if timeout <= 0:
        raise TimeoutError("experiment deadline reached")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as output:
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                   cwd=cwd, env=env, start_new_session=True)
        try:
            stop = time.monotonic() + timeout
            while True:
                remaining = stop - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("stage exceeded its time allowance")
                try:
                    result = process.wait(timeout=min(30, remaining))
                except subprocess.TimeoutExpired:
                    result = None
                with log.open("rb") as diagnostic:
                    diagnostic.seek(max(0, log.stat().st_size - 8192))
                    tail = diagnostic.read().decode("utf-8", errors="replace")
                if re.search(r"(?:loss|rf|dur)=(?:nan|-?inf)(?:\s|$)", tail, re.IGNORECASE):
                    raise RuntimeError("non-finite training loss detected")
                if shutil.disk_usage(log.parent).free < 30 * 1024**3:
                    raise RuntimeError("less than 30 GiB disk free")
                if result is not None:
                    return result
        except BaseException:
            # Kill descendants even if the group leader has already exited.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            raise
        finally:
            if process.poll() is not None:
                # A stage owns every descendant in its process group. Do not
                # leave a codec worker behind after its Python parent fails.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def time_left(deadline: float) -> float:
    return max(0.0, deadline - time.time())
