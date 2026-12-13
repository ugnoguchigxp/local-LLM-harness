"""Short ROCm training checks; synthetic inputs, no checkpoint or dataset fit."""

import argparse
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import time

import torch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-only", action="store_true", help="Skip loading the real Ruri model")
    args = parser.parse_args()
    if not torch.version.hip or not torch.cuda.is_available():
        raise RuntimeError("A working ROCm GPU is required; CPU fallback is disabled")
    properties = torch.cuda.get_device_properties(0)
    if properties.gcnArchName.split(":")[0] != "gfx1151":
        raise RuntimeError(f"Expected gfx1151, got {properties.gcnArchName}")
    torch.manual_seed(1729)
    torch.set_num_threads(4)
    torch.cuda.reset_peak_memory_stats()
    started = time.monotonic()
    report = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "torch": torch.__version__, "hip": torch.version.hip,
        "gpu": properties.name, "architecture": properties.gcnArchName,
        "gpu_total_bytes": properties.total_memory,
        "packages": {name: importlib.metadata.version(name) for name in (
            "transformers", "sentence-transformers", "datasets", "accelerate", "peft",
        )},
    }

    # Exercise mixed precision GEMM, backward, and the real AdamW implementation.
    linear = torch.nn.Linear(64, 8, device="cuda")
    optimizer = torch.optim.AdamW(linear.parameters(), lr=1e-3, foreach=False)
    before = linear.weight.detach().clone()
    with torch.autocast("cuda", dtype=torch.bfloat16):
        output = linear(torch.randn(4, 64, device="cuda"))
        assert output.dtype == torch.bfloat16
        loss = output.float().square().mean()
    loss.backward()
    torch.nn.utils.clip_grad_norm_(linear.parameters(), 1.0, error_if_nonfinite=True)
    optimizer.step()
    assert torch.isfinite(loss) and not torch.equal(before, linear.weight)
    report["bf16_adamw"] = "passed"
    del linear, optimizer, before, loss, output
    torch.cuda.empty_cache()

    if not args.runtime_only:
        from kit.runtime import BASE, CONFIG, configure_trainable, load_model
        import accelerate  # noqa: F401
        import datasets  # noqa: F401
        import peft  # noqa: F401
        import sentence_transformers  # noqa: F401

        tokenizer, model = load_model(BASE, "cuda")
        parameters = configure_trainable(model, layers=6)
        model.train()
        optimizer = torch.optim.AdamW(parameters, lr=2e-5, weight_decay=0.01, foreach=False)
        tracked_name, tracked = next(
            (name, parameter) for name, parameter in model.named_parameters()
            if parameter.requires_grad and parameter.ndim == 2 and ".layers." in name
        )
        before = tracked.detach().clone()
        frozen = model.model.layers[0].attn.Wqkv.weight
        frozen_before = frozen.detach().clone()
        # Synthetic inputs only; neither dev nor test data participate in setup.
        tokens = tokenizer(
            ["明日の天気を知りたい", "今日はよい天気ですね"] * 8,
            ["天気予報を調べる", "音楽を再生する"] * 8,
            padding="max_length", truncation=True, max_length=256, return_tensors="pt",
        ).to("cuda")
        labels = torch.tensor([1.0, 0.0] * 8, device="cuda")
        losses = []
        # Test the kit's FP32 recipe and a separate BF16 autocast capability check.
        for precision in ("fp32", "bf16"):
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast("cuda", dtype=torch.bfloat16, enabled=precision == "bf16"):
                logits = model(**tokens).logits[:, 0]
                loss = torch.nn.functional.binary_cross_entropy_with_logits(logits.float(), labels)
            assert torch.isfinite(loss)
            loss.backward()
            assert tracked.grad is not None and tracked.grad.abs().max() > 0
            torch.nn.utils.clip_grad_norm_(parameters, 1.0, error_if_nonfinite=True)
            optimizer.step()
            losses.append({"precision": precision, "loss": loss.item()})
        assert not torch.equal(before, tracked)
        assert frozen.grad is None and torch.equal(frozen_before, frozen)
        model.eval()
        with torch.inference_mode():
            scores = model(**tokens).logits.sigmoid()
        assert scores.shape == (16, 1) and torch.isfinite(scores).all()
        report["ruri"] = {
            **CONFIG, "parameters": sum(p.numel() for p in model.parameters()),
            "trainable_parameters": sum(p.numel() for p in parameters),
            "batch_size": 16, "sequence_length": 256, "steps": 2, "losses": losses,
            "encoder_parameter_updated": tracked_name,
            "frozen_first_layer": "unchanged, no gradient",
            "inference_scores": "passed (16, 1)", "sdpa_backend": "math",
        }

    torch.cuda.synchronize()
    report["peak_allocated_bytes"] = torch.cuda.max_memory_allocated()
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["status"] = "passed"
    root = Path(os.environ["RURI_TRAIN_ROOT"]) / "reports"
    root.mkdir(parents=True, exist_ok=True)
    path = root / ("runtime-smoke.json" if args.runtime_only else "ruri-smoke.json")
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"Report: {path}")


if __name__ == "__main__":
    main()
