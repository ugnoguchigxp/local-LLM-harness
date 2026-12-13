"""One demand-only image worker, with the primary and selected backends in configuration."""
import argparse
import importlib.util
import json
import math
import os
import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load_module("larm_native_image", Path(__file__).with_name("qwen-image21-turbo-provider.py"))
cli = load_module("larm_native_image_cli", Path(__file__).with_name("native-image-cli.py"))
preparation = load_module("larm_image_prompt_preparation", Path(__file__).with_name("image-prompt-preparation.py"))
MODELS = {"minimax-h3-image", "qwen-image-2.1-turbo"}


class ImageModelUnavailableError(RuntimeError):
    code = "image_model_unavailable"


class ImageMemoryUnavailableError(RuntimeError):
    code = "image_resource_exhausted"


def load_config(path):
    config = json.loads(path.read_text())
    if not isinstance(config, dict) or set(config) != {"version", "defaultModel", "models"} or config["version"] != 1:
        raise ValueError("invalid image model configuration")
    models = config["models"]
    if not isinstance(models, dict) or set(models) - MODELS or config["defaultModel"] not in models:
        raise ValueError("primary image model must be configured")
    for name, model in models.items():
        if not isinstance(model, dict) or model.get("backend") not in ("sdcpp-cli", "sdcpp-http"):
            raise ValueError("invalid image backend")
        for field in ("engine", "model", "encoder", "vae"):
            if not isinstance(model.get(field), str) or not Path(model[field]).is_absolute():
                raise ValueError("image assets must use absolute paths")
        for field in ("modelRevision", "engineRevision", "encoderRevision", "vaeRevision"):
            if (field in model or field in ("modelRevision", "engineRevision")) and not re.fullmatch(r"[a-f0-9]{40}", model.get(field, "")):
                raise ValueError("image assets must pin source revisions")
        if not isinstance(model.get("modelSource"), str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", model["modelSource"]):
            raise ValueError("invalid image model source")
        steps, alignment = model.get("steps"), model.get("alignment")
        if type(steps) is not int or steps not in (6, 8) or type(alignment) is not int or not 8 <= alignment <= 256 or alignment & (alignment - 1):
            raise ValueError("invalid native image dimensions or schedule")
        for field in ("cfgScale", "minimumAvailableMemoryGiB"):
            value = model.get(field)
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise ValueError("invalid image resource or guidance configuration")
        sigmas = model.get("sigmas")
        if not isinstance(sigmas, list) or len(sigmas) != steps + 1 or any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in sigmas):
            raise ValueError("invalid image sigma schedule")
        arguments = model.get("engineArguments")
        area, edge = model.get("minimumGenerationArea", 0), model.get("maximumGenerationEdge", 2048)
        if (type(area) is not int or not 0 <= area <= 2048**2 or type(edge) is not int
                or not 1280 <= edge <= 2048 or edge % alignment):
            raise ValueError("invalid image generation resolution policy")
        prompt = model.get("promptPreparation")
        if prompt is not None:
            if (not isinstance(prompt, dict) or set(prompt) != {"engine", "model", "engineRevision", "modelSha256", "timeoutSeconds"}
                    or any(not isinstance(prompt.get(f), str) or not Path(prompt[f]).is_absolute() for f in ("engine", "model"))
                    or not re.fullmatch(r"[a-f0-9]{40}", prompt.get("engineRevision", ""))
                    or not re.fullmatch(r"[a-f0-9]{64}", prompt.get("modelSha256", ""))
                    or type(prompt.get("timeoutSeconds")) is not int or not 1 <= prompt["timeoutSeconds"] <= 120):
                raise ValueError("invalid image prompt preparation configuration")
        if not isinstance(arguments, list) or len(arguments) > 32 or any(not isinstance(v, str) or len(v) > 1024 for v in arguments):
            raise ValueError("invalid image engine arguments")
        index = 0
        while index < len(arguments):
            flag = arguments[index]
            if flag in ("--diffusion-fa", "--mmap", "--offload-to-cpu"):
                index += 1
            elif flag in ("--flash-attn", "--auto-fit", "--max-vram") and index + 1 < len(arguments) and not arguments[index + 1].startswith("--"):
                index += 2
            else:
                raise ValueError("unsupported image engine argument")
    return config


def make_provider(name, manifest, artifact_root, engine_port):
    for field in ("engine", "model", "encoder", "vae"):
        path = Path(manifest[field])
        if not path.is_file() or (field == "engine" and not os.access(path, os.X_OK)):
            raise ImageModelUnavailableError("selected image runtime assets are unavailable")
    command = [manifest["engine"], "--diffusion-model", manifest["model"], "--llm", manifest["encoder"],
        "--vae", manifest["vae"], "--rng", "cpu", "-t", "16", "--cfg-scale", str(manifest["cfgScale"]),
        "--steps", str(manifest["steps"]), "--sampling-method", "euler", "--sigmas", ",".join(map(str, manifest["sigmas"])),
        *manifest["engineArguments"]]
    provider_class = native.Provider
    if manifest["backend"] == "sdcpp-cli":
        provider_class = cli.provider_type(native.Provider, native.available_bytes)
    else:
        command += ["--listen-ip", "127.0.0.1", "--listen-port", str(engine_port)]
    provider = provider_class(command, f"http://127.0.0.1:{engine_port}", artifact_root)
    provider.minimum_generation_area = manifest.get("minimumGenerationArea", 0)
    provider.maximum_generation_edge = manifest.get("maximumGenerationEdge", 2048)
    if manifest.get("promptPreparation") is not None:
        provider.prompt_preparer = preparation.PromptPreparer(manifest["promptPreparation"], provider.closed, native.available_bytes)
    for field, value in {"model_name": name, "model_source": manifest["modelSource"],
            "model_revision": manifest["modelRevision"], "steps": manifest["steps"],
            "alignment": manifest["alignment"], "sigmas": manifest["sigmas"], "cfg_scale": manifest["cfgScale"]}.items():
        setattr(provider, field, value)
    return provider


class ImageModelRouter:
    model_name = "image-model-router"

    def __init__(self, config: Path, artifact_root: Path, engine_port: int, factory=make_provider):
        self.config = load_config(config)
        self.artifact_root, self.engine_port, self.factory = artifact_root, engine_port, factory
        self.generation_lock = threading.Lock()
        self.selected = None
        self.accepting = False
        self.closed = threading.Event()

    def start(self):
        # Health means acceptance. No native model starts until a generation request.
        self.closed.clear()
        self.accepting = True

    def ready(self):
        return self.accepting

    def close(self):
        self.closed.set()
        self.accepting = False
        if self.selected is not None:
            self.selected.close()

    def generate(self, request):
        name = request.get("model", self.config["defaultModel"])
        if not isinstance(name, str) or name not in MODELS:
            raise ValueError("unknown or retired image model")
        if not self.generation_lock.acquire(blocking=False):
            raise RuntimeError("image provider is busy")
        try:
            if not self.accepting:
                raise RuntimeError("image worker accepts only one generation before shutdown")
            manifest = self.config["models"].get(name)
            if manifest is None:
                raise ImageModelUnavailableError("selected image model is not configured")
            # Validate before touching weights or launching any native process.
            validator = native.Provider([], "", self.artifact_root)
            validator.model_name, validator.steps = name, manifest["steps"]
            validator.validate_request(request)
            if native.available_bytes() < manifest["minimumAvailableMemoryGiB"] * 1024**3:
                raise ImageMemoryUnavailableError("insufficient available memory for selected image model")
            self.accepting = False
            self.selected = self.factory(name, manifest, self.artifact_root, self.engine_port)
            if self.closed.is_set():
                raise RuntimeError("image worker is closing")
            self.selected.start()
            if self.closed.is_set():
                raise RuntimeError("image worker is closing")
            return self.selected.generate(request)
        finally:
            try:
                self.close()
            finally:
                self.generation_lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--engine-port", type=int, default=8092)
    parser.add_argument("--models-config", type=Path, default=Path(__file__).resolve().parents[3] / "config/local-node/image-models.json")
    parser.add_argument("--artifact-root", type=Path, required=True)
    args = parser.parse_args()
    if not args.artifact_root.is_absolute() or not 1 <= args.port <= 65535 or not 1 <= args.engine_port <= 65535 or args.port == args.engine_port:
        parser.error("invalid artifact root or ports")
    args.artifact_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    provider = ImageModelRouter(args.models_config, args.artifact_root, args.engine_port)
    handler = type("ImageHandler", (native.Handler,), {"provider": provider})
    server = ThreadingHTTPServer((args.host, args.port), handler)
    try:
        provider.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        provider.close()
        server.server_close()


if __name__ == "__main__":
    main()
