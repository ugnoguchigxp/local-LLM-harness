"""Cache causal LSP training features from Japanese train recordings only."""
import argparse
import json
from pathlib import Path
import time

import torch
from safetensors.torch import save_file

from fleurs_data import references
from qwen_ja_features import teacher_input
from qwen_prefix import Recognizer
from qwen17_round import selected

STOP = (151643, 151645)


def cuts(n):
    times = [80, 160, 320, 480, 640, 960, *range(1280, n//16+1, 640)]
    return [t*16 for t in times if t*16 < n] + [n]


def inspect(target, predictions):
    """Certify a whole greedy hypothesis ending in EOS, not a truncated match.

    Teacher forcing is valid up to and including the first disagreement only.
    A non-EOS disagreement proves the hypothesis cannot be a reference prefix.
    """
    if len(predictions) != len(target) + 1:
        raise ValueError("Expected an EOS position")
    for i, pred in enumerate(predictions):
        if pred in STOP or i == len(target) or target[i] != pred:
            return i, pred in STOP
    raise AssertionError("Missing end")


def labels(samples, target, decode):
    # The human transcription is the anchor. Reject any partial beyond the
    # common prefix of that anchor and the frozen model's full-wave answer.
    cap = samples[-1]["matched"]
    best = 0
    for row in samples[:-1]:
        k = row["matched"]
        ok = (row["complete"] and 0 < k <= cap and "\ufffd" not in decode(target[:k]))
        if ok:
            best = max(best, k)
        row.update(k=best, group="stable" if ok and k == best else "hold")
    samples[-1].update(k=len(target), group="full")


@torch.inference_mode()
def prepare(data, vad, weights, output, n):
    output.mkdir()
    clips = selected(data, vad, "train", n)
    refs = references(data, "train")
    asr = Recognizer(weights)
    net = asr.net
    tok = asr.processor.tokenizer
    if len(net.model.layers) != 28 or net.lm_head.in_features != 2048 or tok.eos_token_id != STOP[1]:
        raise ValueError("Expected 1.7B")
    captured = []
    hook = net.model.layers[-4].register_forward_pre_hook(lambda _, a: captured.append(a[0]))
    start = time.perf_counter()
    for i, (name, pcm, end) in enumerate(clips):
        target = tok.encode(refs[name], add_special_tokens=False)
        if not target or asr.decode(target) != refs[name]:
            raise ValueError("Reference does not round-trip")
        samples, tensors = [], {}
        for j, stop in enumerate(cuts(len(pcm)-end)):
            x = asr.inputs(pcm[max(0, end-4096):end+stop])
            emb = teacher_input(net, x, target + [STOP[1]])
            result = net.model(inputs_embeds=emb, use_cache=False)
            hidden = result.last_hidden_state[0, -len(target)-1:]
            scores = net.lm_head(hidden)
            pred = scores.argmax(-1).tolist()
            matched, complete = inspect(target, pred)
            confidence = scores[0].softmax(-1).max().item()
            row = dict(name=name, j=j, stop=stop, prompt=x.input_ids.size(1), matched=matched,
                       complete=complete, verified=pred[:matched+1], confidence=confidence)
            samples.append(row)
            tensors[f"x{j}"] = captured.pop()[0].cpu().contiguous()
            tensors[f"h{j}"] = hidden.cpu().contiguous()
        labels(samples, target, asr.decode)
        for row in samples:
            j = row["j"]
            keep = row["k"]
            # Remove every unseen teacher token and its hidden state.
            tensors[f"x{j}"] = tensors[f"x{j}"][:row["prompt"]+keep].clone()
            tensors[f"h{j}"] = tensors[f"h{j}"][:keep+1].clone()
        save_file(tensors, output / f"{i:03d}.safetensors")
        (output / f"{i:03d}.json").write_text(json.dumps(dict(target=target, samples=samples)))
        print(i+1, name, len(samples), sum(r["group"] == "stable" for r in samples),
              samples[-2]["k"], len(target), round(time.perf_counter()-start, 1),
              round(torch.cuda.max_memory_allocated()/2**20), flush=True)
    hook.remove()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "vad", "weights", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--limit", type=int, default=100)
    a = p.parse_args()
    prepare(a.data, a.vad, a.weights, a.output, a.limit)
