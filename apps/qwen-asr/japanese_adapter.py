"""Apply the Japanese T3 checkpoint once, to the shared FP32 recognizer."""
import hashlib
from pathlib import Path

from safetensors.torch import load
import torch


ADAPTER_ID = "ja-t3-160"
SHA256 = "db9a1090aea01bd6d3e619100c053df6ee2f35bf40cbde70699377a1e0d2b40d"


@torch.no_grad()
def apply_t3(net, path: Path):
    if getattr(net, "_asr_adapter", None) is not None:
        raise RuntimeError("ASR adapter already applied")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("Unexpected Japanese T3 checkpoint")
    state = load(data)
    # The training-only emit/hold head scores the 80/320/640 ms preview.
    # It does not generate transcript tokens or control the caller's deadline.
    state.pop("gate.weight")
    state.pop("gate.bias")
    updates = []
    for i, layer in enumerate(net.model.layers[-4:]):
        for name in ("q_proj", "v_proj"):
            weight = getattr(layer.self_attn, name).weight
            a, b = (state.pop(f"{i}.{name}.{key}") for key in ("a", "b"))
            if (weight.dtype != torch.float32 or a.shape != (8, weight.shape[1])
                    or b.shape != (weight.shape[0], 8)):
                raise ValueError("T3 requires the FP32 Qwen3-ASR-1.7B projections")
            updates.append((weight, a, b))
    if state or len(updates) != 8:
        raise ValueError("Incomplete Japanese T3 projection mapping")
    # Same merge as qwen17_train.merge. Only the loaded instance is changed.
    for weight, a, b in updates:
        before = weight.clone()
        weight.addmm_(b.to(weight.device), a.to(weight.device), alpha=2)
        if torch.equal(weight, before) or not torch.isfinite(weight).all().item():
            raise RuntimeError("Invalid T3 merge")
    net._asr_adapter = ADAPTER_ID
    return {"id": ADAPTER_ID, "sha256": SHA256, "merged_projections": len(updates)}
