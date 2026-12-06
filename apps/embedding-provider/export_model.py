"""Export the immutable upstream FP32 encoder and verify the serving implementation."""
import argparse
import importlib.metadata
import json
from pathlib import Path
import shutil

from contract import MODEL_ID, REVISION, MAX_TOKENS, PREFIXES, digest, embedding_space


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    repository = Path(__file__).resolve().parents[2]
    for path in (args.source, args.output):
        resolved = path.resolve()
        if resolved == repository or repository in resolved.parents or resolved == Path("/"):
            raise ValueError("model files must be outside the source repository")
    if args.output.exists():
        raise ValueError("output already exists; use a new immutable snapshot directory")

    import numpy as np
    import onnx
    import onnxruntime as ort
    import torch
    from huggingface_hub import snapshot_download
    from transformers import AutoConfig, AutoModel, AutoTokenizer
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    snapshot_download(MODEL_ID, revision=REVISION, local_dir=str(args.source),
                      allow_patterns=["config.json", "tokenizer.json", "tokenizer.model", "tokenizer_config.json",
                                      "special_tokens_map.json", "1_Pooling/config.json", "model.safetensors"])
    config = AutoConfig.from_pretrained(args.source, local_files_only=True)
    config.reference_compile = False
    model = AutoModel.from_pretrained(args.source, config=config, local_files_only=True,
                                     dtype=torch.float32, attn_implementation="sdpa").eval().cpu()
    tokenizer = AutoTokenizer.from_pretrained(args.source, local_files_only=True)
    tokenizer.truncation_side = "right"
    tokenizer.padding_side = "right"
    pooling = json.loads((args.source / "1_Pooling/config.json").read_text())
    if config.hidden_size != 512 or not pooling["pooling_mode_mean_tokens"] or pooling["pooling_mode_cls_token"]:
        raise ValueError("upstream architecture/pooling changed")
    if json.loads((args.source / "tokenizer.json").read_text())["model"]["type"] != "Unigram":
        raise ValueError("upstream tokenizer kind changed")

    class Pooled(torch.nn.Module):
        def __init__(self, encoder):
            super().__init__()
            self.encoder = encoder

        def forward(self, input_ids, attention_mask):
            states = self.encoder(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
            mask = attention_mask.unsqueeze(-1).float()
            pooled = (states * mask).sum(1) / mask.sum(1).clamp_min(1)
            return torch.nn.functional.normalize(pooled, dim=-1)

    args.output.mkdir(parents=True)
    wrapper = Pooled(model).eval()
    sample = tokenizer([PREFIXES["query"] + "日本語の検索を確認する", PREFIXES["passage"] + "短文"],
                       return_tensors="pt", padding=True)
    with torch.inference_mode():
        torch.onnx.export(wrapper, (sample["input_ids"], sample["attention_mask"]),
                          str(args.output / "model.onnx"), input_names=["input_ids", "attention_mask"],
                          output_names=["embedding"], opset_version=18, dynamo=False,
                          dynamic_axes={"input_ids": {0: "batch", 1: "sequence"},
                                        "attention_mask": {0: "batch", 1: "sequence"}, "embedding": {0: "batch"}})
    onnx.checker.check_model(str(args.output / "model.onnx"))
    for name in ("config.json", "tokenizer.json", "tokenizer.model", "special_tokens_map.json", "tokenizer_config.json"):
        shutil.copyfile(args.source / name, args.output / name)

    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(args.output / "model.onnx"), options, providers=["CPUExecutionProvider"])
    from tokenizers import Tokenizer
    raw = Tokenizer.from_file(str(args.output / "tokenizer.json"))
    raw.enable_truncation(max_length=MAX_TOKENS, direction="right")
    checks = []
    batches = [["日本語の短文です。"], ["", "English retrieval", "改行\nと空白　emoji🌸"],
               ["長い入力を確認します。" * 100], ["境界の検証。" * 4000]]
    for kind, prefix in PREFIXES.items():
        for batch in batches:
            texts = [prefix + text for text in batch]
            inputs = tokenizer(texts, truncation=True, max_length=MAX_TOKENS, padding=True, return_tensors="pt")
            for text in texts:
                if raw.encode(text).ids != tokenizer(text, truncation=True, max_length=MAX_TOKENS)["input_ids"]:
                    raise ValueError("standalone tokenizer differs from Transformers")
            feed = {item.name: inputs[item.name].numpy() for item in session.get_inputs()}
            with torch.inference_mode():
                expected = wrapper(inputs["input_ids"], inputs["attention_mask"]).numpy()
            actual = session.run(None, feed)[0]
            if not np.allclose(expected, actual, rtol=1e-3, atol=5e-5):
                raise ValueError(f"ONNX differs from PyTorch: {np.max(np.abs(expected - actual))}")
            # The production engine runs each text independently, so check padded batch equivalence too.
            for index, text in enumerate(texts):
                ids = raw.encode(text).ids
                single = session.run(None, {"input_ids": np.asarray([ids], dtype=np.int64),
                                            "attention_mask": np.ones((1, len(ids)), dtype=np.int64)})[0][0]
                if not np.allclose(single, actual[index], rtol=1e-3, atol=5e-5):
                    raise ValueError("batch padding changes embeddings")
            checks.append({"type": kind, "batch": len(batch), "tokens": int(inputs["input_ids"].shape[1]),
                           "maxAbsDiff": float(np.max(np.abs(expected - actual)))})
            print(json.dumps(checks[-1]), flush=True)
    report = {"model": MODEL_ID, "revision": REVISION, "precision": "FP32", "opset": 18,
              "sourceWeightsSha256": digest(args.source / "model.safetensors"),
              "exporterSha256": digest(Path(__file__)),
              "uvLockSha256": digest(Path(__file__).with_name("uv.lock")),
              "toolchain": {name: importlib.metadata.version(name) for name in
                            ("torch", "transformers", "onnx", "onnxruntime", "tokenizers", "numpy", "huggingface-hub")},
              "checks": checks, "executionProviders": session.get_providers()}
    (args.output / "export.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    files = [{"path": p.name, "bytes": p.stat().st_size, "sha256": digest(p)} for p in sorted(args.output.iterdir())]
    assets = {"files": files, "embeddingSpace": embedding_space(files)}
    (args.output / "assets.json").write_text(json.dumps(assets, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(assets, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
