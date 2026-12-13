"""Local integration: pinned model, portable paths, explicit ROCm execution."""

import json
import os
from pathlib import Path

import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

CONFIG = json.loads(Path(__file__).resolve().parents[1].joinpath("model.json").read_text())
ROOT = Path(os.environ["RURI_TRAIN_ROOT"])
BASE = ROOT / "models" / f"{CONFIG['model_id'].split('/')[-1]}-{CONFIG['revision']}"
DATA = ROOT / "received" / "ruri_finetune_kit"


def output_path(value):
    path = Path(value).resolve()
    if not path.is_relative_to(ROOT) or path == ROOT:
        raise ValueError(f"Output must be inside the external training directory: {ROOT}")
    return path


def load_model(path, device):
    if device.startswith("cuda") and (not torch.version.hip or not torch.cuda.is_available()):
        raise RuntimeError("ROCm GPU required; use --device cpu explicitly for CPU execution")
    # Use native SDPA math kernels; no FlashAttention extension or torch.compile.
    torch.backends.cuda.enable_flash_sdp(False)
    torch.backends.cuda.enable_mem_efficient_sdp(False)
    torch.backends.cuda.enable_math_sdp(True)
    # Transformers 4.57 misidentifies saved large-vocabulary ModernBERT tokenizers
    # as Mistral. Preserve Ruri's original SentencePiece pre-tokenizer explicitly.
    tokenizer = AutoTokenizer.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, fix_mistral_regex=False,
    )
    model = AutoModelForSequenceClassification.from_pretrained(
        path, local_files_only=True, trust_remote_code=False,
        attn_implementation="sdpa", reference_compile=False,
    ).to(device)
    return tokenizer, model


def configure_trainable(model, layers=6, full=False):
    if not 1 <= layers <= len(model.model.layers):
        raise ValueError("layers must be between 1 and the encoder depth")
    for parameter in model.parameters():
        parameter.requires_grad = full
    if not full:
        modules = list(model.model.layers[-layers:]) + [model.model.final_norm]
        modules += [module for name, module in model.named_children() if name != model.base_model_prefix]
        for module in modules:
            for parameter in module.parameters():
                parameter.requires_grad = True
    return [parameter for parameter in model.parameters() if parameter.requires_grad]
