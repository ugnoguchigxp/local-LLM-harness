"""Use the pinned speech.cpp converter for a local derivative without Hub upload."""
from __future__ import annotations

import argparse
import hashlib
import json
import runpy
import sys
import types
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    import gguf
    checkpoint = args.checkpoint_dir / "model.safetensors"
    with checkpoint.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    from safetensors import safe_open
    with safe_open(checkpoint, framework="np") as handle:
        flow = json.loads(handle.metadata()["config_json"]).get("flow_parameterization", "rf_velocity")
    mode = {"meanflow": "mf", "rf_velocity": "rf"}[flow]
    parent = ({"repository": "Aratako/Irodori-TTS-v4.1-Small-MF",
               "revision": "ccc78f5d480b6e51b69b2d5042a14c4da04fea6e"} if mode == "mf" else
              {"repository": "Aratako/Irodori-TTS-v4.1-Small",
               "revision": "2b28324dc263ed5e6638b3cf3dd94c82ead07b4b"})
    codec = {"repository": "Aratako/Semantic-DACVAE-Japanese-32dim",
             "revision": "47376ee24834d7a05a48ebabfe3cde29b3c5e214"}
    pins = types.ModuleType("pins")
    pins.MODELS = {mode: parent}
    pins.CODEC = codec
    pins.snapshot = lambda pin: str(args.checkpoint_dir if pin is parent else
                                     Path("/srv/ai/models/Aratako/Semantic-DACVAE-Japanese-32dim"))
    sys.modules["pins"] = pins
    original = gguf.GGUFWriter
    naming_convention = gguf.naming_convention

    def local_filename(model_name, _base_name, *args, **kwargs):
        return naming_convention(model_name, "Miyabi", *args, **kwargs)

    class LocalWriter(original):
        def __init__(self, *values, **kwargs):
            super().__init__(*values, **kwargs)
            self.add_string("larm.experiment", args.root.resolve().name)
            self.add_string("larm.checkpoint_sha256", digest)
            self.add_string("larm.checkpoint_path", str(checkpoint.resolve()))
            self.add_string("larm.source_url_role", "upstream-parent; local derivative identified by larm.checkpoint_sha256")

        def add_name(self, _name):
            return super().add_name("LARM-Miyabi-Daytrial-" + args.checkpoint_dir.name)

        def add_basename(self, _name):
            return super().add_basename("Miyabi")

        def add_organization(self, _name):
            return super().add_organization("local-experiment")

    gguf.GGUFWriter = LocalWriter
    gguf.naming_convention = local_filename
    readme = args.checkpoint_dir / "README.md"
    if not readme.exists():
        readme.write_text("---\nlicense: mit\nlanguage:\n- ja\n---\nLocal experimental derivative; human review pending. See the experiment provenance and upstream model restrictions.\n")
    sys.argv = ["convert.py", mode, str(args.out)]
    runpy.run_path(str(args.root / "converter/upstream_convert.py"), run_name="__main__")


if __name__ == "__main__":
    main()
