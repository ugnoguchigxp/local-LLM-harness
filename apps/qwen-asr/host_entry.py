"""Compatibility entry for existing local-node units whose working directory is outside LARM."""
import importlib.util
import os
from pathlib import Path
import sys

# Resolve once. All imports for this process belong to the same activated
# release, even if the release symlink moves during inference.
directory = (Path("/srv/ai/apps/larm-current") / "apps/qwen-asr").resolve(strict=True)
if (directory / "stream_decoder.py").is_file():
    os.environ.update(QWEN_ASR_DTYPE="float32", TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL="0",
                      QWEN_ASR_STREAM_ASSETS="/srv/ai/models/qwen-asr/stream-ja-v1")
sys.path.insert(0, str(directory))
spec = importlib.util.spec_from_file_location("qwen_provider", directory / "api.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
app = module.app
