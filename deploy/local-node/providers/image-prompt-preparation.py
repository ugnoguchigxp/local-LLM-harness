"""Translate image instructions with a configured, temporary CPU-only backend."""
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path


SYSTEM = """Translate the user's image-generation request into a faithful English image description.
Preserve the subject, number of objects, identities, composition, colors and requested style.
Do not invent extra people, objects, slogans, labels or a different framing. Do not add text unless requested.
Do not explain or answer the request.
Return only a JSON object with exactly one key, prompt, whose value is the translated image description."""
LITERAL_SYSTEM = """ Preserve each LARM_LITERAL_ placeholder from the user input exactly once.
They stand for quoted user wording or code; retain their role, and do not assume they are text to draw
unless the user says so. Do not invent any other placeholder tokens."""
SCHEMA = {"type": "object", "properties": {"prompt": {"type": "string"}},
          "required": ["prompt"], "additionalProperties": False}
LITERALS = re.compile(r'```[\s\S]*?```|"(?:\\.|[^"\\])*"|「[^」]*」|『[^』]*』')


def needs_translation(prompt):
    # Detailed English captions may contain Japanese UI labels. Keep these intact.
    letters = [c for c in prompt if c.isalpha()]
    non_latin = sum(not c.isascii() for c in letters)
    return bool(non_latin and non_latin * 4 > len(letters))


def protect_literals(prompt):
    literals = {}
    # Do not allow input to impersonate our generated placeholder names.
    prefix = "LARM_LITERAL_"
    while prefix in prompt:
        prefix += "X_"
    def replace(match):
        key = f"{prefix}{len(literals):04d}"
        literals[key] = match.group()
        return key
    return LITERALS.sub(replace, prompt), literals


def decode_caption(response, literals):
    choices = response.get("choices", [])
    if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
        raise RuntimeError("image prompt translation was incomplete")
    try:
        result = json.loads(choices[0]["message"]["content"])
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("image prompt translation was invalid") from error
    if not isinstance(result, dict) or set(result) != {"prompt"} or not isinstance(result["prompt"], str):
        raise RuntimeError("image prompt translation was invalid")
    prompt = result["prompt"].strip()
    if needs_translation(prompt):
        raise RuntimeError("image prompt preparation did not produce English instructions")
    remaining = prompt
    for key in literals:
        remaining = remaining.replace(key, "")
    if "LARM_LITERAL_" in remaining:
        raise RuntimeError("image prompt translation invented literal placeholders")
    for key, value in literals.items():
        if prompt.count(key) != 1:
            raise RuntimeError("image prompt translation lost literal text")
        prompt = prompt.replace(key, value)
    if not 1 <= len(prompt) <= 8192 or "\x00" in prompt:
        raise RuntimeError("image prompt translation exceeded its limits")
    return prompt


class PromptPreparer:
    def __init__(self, config, closed, available_bytes):
        self.config, self.closed, self.available_bytes = config, closed, available_bytes
        self.child = None

    def close(self):
        child = self.child
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def prepare(self, prompt):
        if not needs_translation(prompt):
            return prompt
        for field in ("engine", "model"):
            if not Path(self.config[field]).is_file():
                raise RuntimeError("configured image prompt preparation assets are unavailable")
        protected, literals = protect_literals(prompt)
        with tempfile.TemporaryDirectory(prefix="larm-image-prompt-") as temporary:
            # Prompt-bearing diagnostics never enter the service journal.
            with (Path(temporary) / "engine.log").open("wb") as diagnostics:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                command = [self.config["engine"], "-m", self.config["model"], "-dev", "none", "-ngl", "0",
                    "--no-op-offload", "--fit", "off", "-c", "32768", "-t", "8", "--parallel", "1",
                    "--host", "127.0.0.1", "--port", str(port), "--no-webui", "--jinja", "--reasoning", "off", "--no-warmup"]
                if self.closed.is_set():
                    raise RuntimeError("image prompt preparation cancelled")
                self.child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=diagnostics,
                    stderr=subprocess.STDOUT, env={**os.environ, "HIP_VISIBLE_DEVICES": "-1", "ROCR_VISIBLE_DEVICES": "-1"})
                deadline = time.monotonic() + self.config["timeoutSeconds"]
                origin = f"http://127.0.0.1:{port}"
                try:
                    while True:
                        if self.closed.is_set() or self.child.poll() is not None:
                            raise RuntimeError("image prompt preparation cancelled or unavailable")
                        if self.available_bytes() < 16 * 1024**3 or time.monotonic() >= deadline:
                            raise RuntimeError("image prompt preparation resource or time limit")
                        try:
                            with urllib.request.urlopen(origin + "/health", timeout=1) as response:
                                if response.status == 200:
                                    break
                        except OSError:
                            time.sleep(0.1)
                    payload = {"messages": [{"role": "system", "content": SYSTEM + (LITERAL_SYSTEM if literals else "")},
                        {"role": "user", "content": protected}], "temperature": 0, "max_tokens": 3072,
                        "stream": False, "response_format": {"type": "json_schema", "json_schema": {
                            "name": "image_caption", "strict": True, "schema": SCHEMA}}}
                    request = urllib.request.Request(origin + "/v1/chat/completions", data=json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(request, timeout=max(0.1, deadline - time.monotonic())) as response:
                        encoded = response.read(65537)
                    if len(encoded) > 65536 or self.closed.is_set() or time.monotonic() > deadline:
                        raise RuntimeError("image prompt preparation exceeded its limits")
                    return decode_caption(json.loads(encoded), literals)
                finally:
                    self.close()
