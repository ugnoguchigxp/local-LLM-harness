"""Qwen3-ASR FP32 single-stream first-token benchmark on growing PCM prefixes."""
import argparse
import json
from pathlib import Path
import time

import torch
from torch.nn import functional as F
from safetensors.torch import load_file, save_file

from qwen_panel import panel, prefix


class Recognizer:
    def __init__(self, folder, device="cuda:0", threads=2, adapter=None, update=None):
        from qwen_asr import Qwen3ASRModel

        # The preview adapter expects the original hidden states. A punctuation
        # update only touches output rows, so both can share one model and pass.
        if adapter and update:
            config = json.loads((update / "config.json").read_text())
            if not (config.get("output_only") and config.get("marks_only")):
                raise ValueError("Preview adapter requires the original decoder and punctuation-only update")
        torch.set_num_threads(threads)
        torch.set_float32_matmul_precision("highest")
        torch.backends.cudnn.allow_tf32 = False
        self.backend = Qwen3ASRModel.from_pretrained(
            str(folder), device_map=device, dtype=torch.float32,
            attn_implementation="sdpa", max_inference_batch_size=1, max_new_tokens=192)
        self.model = self.backend.model.eval()
        self.net = self.model.thinker
        if {p.dtype for p in self.model.parameters()} != {torch.float32}:
            raise ValueError("Expected FP32 model")
        self.processor = self.backend.processor
        self.prompt = self.backend._build_text_prompt("", "Japanese")
        self.device = self.model.device
        self.adapter = load_file(adapter, device=device) if adapter else None
        if update:
            from qwen_ja_train import apply_update
            apply_update(self, update)

    def inputs(self, pcm):
        data = self.processor(text=[self.prompt], audio=[pcm], return_tensors="pt", padding=True)
        return data.to(self.device).to(torch.float32)

    def decode(self, ids):
        return self.processor.tokenizer.decode(ids, skip_special_tokens=True,
                                               clean_up_tokenization_spaces=False)

    def prefill(self, inputs, cache=False, keep=1):
        # One unpadded item. The Japanese language tag is already in the prompt.
        # Project only the positions needed for the first token or draft check.
        ids = inputs.input_ids
        audio = self.net.get_audio_features(inputs.input_features, inputs.feature_attention_mask)
        embeddings = self.net.get_input_embeddings()(ids)
        mask = (ids == self.net.config.audio_token_id).unsqueeze(-1)
        x = embeddings.masked_scatter(mask, audio)
        out = self.net.model(inputs_embeds=x, use_cache=cache)
        hidden = out.last_hidden_state[:, -1] if keep == 1 else out.last_hidden_state[:, -keep:]
        return self.net.lm_head(hidden), hidden, out.past_key_values

    def first(self, pcm, stock=False):
        start = time.perf_counter()
        data = self.inputs(pcm)
        if stock:
            result = self.model.generate(**data, max_new_tokens=1, pad_token_id=151643)
            token = result.sequences[0, -1].item()
            hidden = None
            prob = None
        else:
            logits, hidden, _ = self.prefill(data)
            if self.adapter is not None:
                h = F.layer_norm(hidden, hidden.shape[-1:])
                delta = F.linear(F.linear(h, self.adapter["0.weight"]), self.adapter["1.weight"])
                logits.index_add_(1, self.adapter["tokens"], delta)
            score, idx = logits.float().softmax(-1).max(-1)
            token, prob = idx.item(), score.item()
        text = self.decode([token])
        ms = (time.perf_counter() - start) * 1000
        return dict(ms=ms, text=text, token=token, confidence=prob), hidden


@torch.inference_mode()
def run(args):
    if args.save is None:
        args.save = 32 if 32 in args.wait else args.wait[0]
    if args.save not in args.wait or len(set(args.wait)) != len(args.wait):
        raise ValueError("The saved prefix must be measured exactly once")
    if args.adapter and args.check:
        raise ValueError("Only the unchanged first-token scores can be compared to stock generate()")
    asr = Recognizer(args.weights, args.device, args.threads, args.adapter, args.update)
    if args.depth:
        if not 0 < args.depth <= len(asr.net.model.layers) or args.check:
            raise ValueError("Expected a valid preview depth without stock comparison")
        # This process only measures one-token previews. No checkpoint changes.
        asr.net.model.layers = asr.net.model.layers[:args.depth]
    clips = panel(args.data, args.root, args.split)
    path = args.root / args.label
    path.mkdir()
    (path / "config.json").write_text(json.dumps(vars(args), default=str, indent=2))
    features = []
    with (path / "first.jsonl").open("x") as f:
        for i, (name, pcm, end) in enumerate(clips):
            if args.limit and i >= args.limit:
                break
            if end is None:
                print(json.dumps(dict(name=name, trigger=None, results=[])), file=f, flush=True)
                continue
            results = []
            for wait in args.wait:
                audio = prefix(pcm, end, wait)
                if i == 0:
                    for _ in range(3):
                        asr.first(audio)
                    if args.check:
                        asr.first(audio, stock=True)
                result, hidden = asr.first(audio)
                result["wait"] = wait
                if i < args.check:
                    stock, _ = asr.first(audio, stock=True)
                    result["stock_ms"] = stock["ms"]
                    result["stock_token"] = stock["token"]
                results.append(result)
                if wait == args.save:
                    features.append(hidden[0].cpu())
            row = dict(name=name, trigger=end, results=results)
            print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
            if i % 25 == 0:
                print(i, [(v["wait"], round(v["ms"], 1), v["text"]) for v in results], flush=True)
    if features:
        save_file({"hidden": torch.stack(features)}, path / "hidden.safetensors")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("label")
    p.add_argument("--device", choices=("cpu", "cuda:0"), default="cuda:0")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--adapter", type=Path)
    p.add_argument("--update", type=Path)
    p.add_argument("--depth", type=int, default=0, help="Stop the preview decoder after this many layers")
    p.add_argument("--wait", nargs="+", type=int, required=True)
    p.add_argument("--save", type=int, help="Wait to cache, default 32 ms if measured, otherwise the first")
    p.add_argument("--split", choices=("train", "dev"), default="dev")
    p.add_argument("--check", type=int, default=0)
    p.add_argument("--limit", type=int, default=0)
    run(p.parse_args())
