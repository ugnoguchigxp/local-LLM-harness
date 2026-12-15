"""Single-stream FP32 replay. Re-decode growing audio and roll back text tails."""
import argparse
import hashlib
import json
from pathlib import Path
import time

import torch

from qwen_panel import panel, prefix
from qwen_prefix import Recognizer


def rollback(ids, decode, count=5):
    keep = ids[:max(0, len(ids) - count)]
    while keep and "\ufffd" in decode(keep):
        keep = keep[:-1]
    return keep


def finish_time(previous, available, compute):
    """Serial service clock, in ms, for recorded arrivals without sleeping."""
    return max(previous, available) + compute


def accepted_count(draft, predictions):
    """Only the prefix up to the first disagreement is valid causally."""
    for i, token in enumerate(draft):
        if token != predictions[i]:
            return i
    return len(draft)


def repeating(ids):
    return any(ids[-size:] * 4 == ids[-4*size:] for size in range(1, min(5, len(ids)//4)+1))


def generate(asr, pcm, fixed, limit, draft=(), *, stop_repetition=False, stop_ms=None):
    start = time.perf_counter()
    data = asr.inputs(pcm)
    prompt_size = data.input_ids.size(1)
    if len(draft) >= limit:
        raise ValueError("Leave room for the token following the draft")
    if fixed or draft:
        tail = torch.tensor([[*fixed, *draft]], device=asr.device)
        data["input_ids"] = torch.cat([data.input_ids, tail], -1)
    logits, _, kv = asr.prefill(data, cache=True, keep=len(draft) + 1)
    ids = list(fixed)
    first_ms = None
    accepted = 0
    if draft:
        accepted = accepted_count(draft, logits[0].argmax(-1).tolist())
        ids.extend(draft[:accepted])
        if accepted < len(draft):
            kv.crop(prompt_size + len(ids))
        logits = logits[:, accepted]
        if any(c.isalnum() for c in asr.decode(ids[len(fixed):])):
            first_ms = (time.perf_counter() - start) * 1000
    ended = False
    for i in range(limit - accepted):
        if i:
            out = asr.net.model(input_ids=token[:, None], past_key_values=kv, use_cache=True)
            kv = out.past_key_values
            logits = asr.net.lm_head(out.last_hidden_state[:, -1])
        token = logits.argmax(-1)
        idx = token.item()
        if idx in (151643, 151645):
            ended = True
            break
        ids.append(idx)
        # item() above has synchronized the GPU. Do not submit another decode
        # step when the correction request arrived during this step.
        if stop_ms is not None and (time.perf_counter() - start) * 1000 >= stop_ms:
            break
        if stop_repetition and repeating(ids):
            break
        if first_ms is None and any(c.isalnum() for c in asr.decode(ids[len(fixed):])):
            first_ms = (time.perf_counter() - start) * 1000
    text = asr.decode(ids)
    return ids, dict(ms=(time.perf_counter() - start) * 1000, first_ms=first_ms, text=text,
                     fixed=len(fixed), tokens=len(ids), ended=ended, accepted=accepted)


def replay(asr, pcm, end, verify_last=False, verify_all=False):
    # First preview is disposable. Prefix text is carried only between the
    # later 2 s updates, matching the rollback idea used by the vLLM examples.
    preview, _ = asr.first(prefix(pcm, end, 0))
    busy = preview["ms"]
    ids, events = [], []
    remaining = len(pcm) - end
    for i, stop in enumerate([*range(32000, remaining, 32000), remaining]):
        window = pcm[max(0, end - 4096):end + stop]
        fixed = rollback(ids, asr.decode) if i >= 2 else []
        draft = ids[len(fixed):] if verify_all or (verify_last and stop == remaining) else []
        ids, row = generate(asr, window, fixed, 192, draft)
        available = stop / 16
        busy = finish_time(busy, available, row["ms"])
        row.update(available=available, finish=busy)
        events.append(row)
    return dict(preview=preview, events=events, after_eof=busy - remaining / 16)


def key(clip):
    return hashlib.sha256(clip[0].encode()).digest()


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--limit", type=int, default=8)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--verify-last", action="store_true")
    mode.add_argument("--verify-all", action="store_true",
                      help="Check the previous provisional suffix on every update, including EOF")
    p.add_argument("--update", type=Path)
    args = p.parse_args()
    asr = Recognizer(args.weights, update=args.update)
    clips = sorted(panel(args.data, args.root), key=key)[:args.limit]
    with args.output.open("x") as f:
        for i, (name, pcm, end) in enumerate(clips):
            if end is None:
                raise ValueError("No VAD trigger")
            if not i:
                warm = prefix(pcm, end, 2000)
                ids, _ = generate(asr, warm, [], 8)
                data = asr.inputs(warm)
                output = asr.model.generate(**data, max_new_tokens=8, pad_token_id=151643)
                stock = output.sequences[0, data.input_ids.size(1):].tolist()
                if stock and stock[-1] in (151643, 151645):
                    stock.pop()
                if ids != stock:
                    raise ValueError((ids, stock))
                print("Matched stock warmup", stock, flush=True)
                asr.first(prefix(pcm, end, 0))
            result = replay(asr, pcm, end, args.verify_last, args.verify_all)
            print(json.dumps(dict(name=name, **result), ensure_ascii=False), file=f, flush=True)
            print(i, len(result["events"]), round(result["after_eof"]), result["events"][-1]["text"][:20], flush=True)


if __name__ == "__main__":
    main()
