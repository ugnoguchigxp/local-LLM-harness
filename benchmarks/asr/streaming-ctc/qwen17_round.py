"""Matched, one-model FP32 Japanese streaming trials. All outputs go outside the tree."""
import argparse
import json
from pathlib import Path
import time

import numpy as np
import torch
from torch.nn import functional as F

from fleurs_data import references
from qwen_panel import panel, prefix
from qwen_prefix import Recognizer
from qwen17_resync import generate_resync
from qwen_stream import accepted_count, finish_time, generate, key, rollback


def selected(data, vad, split, n):
    refs = references(data, split)
    if set(refs.values()) & set(references(data, "train" if split == "dev" else "dev").values()):
        raise ValueError("Shared transcript")
    seen = set()
    chosen = []
    for clip in sorted(panel(data, vad, split), key=key):
        name, _, end = clip
        if split == "train" and refs[name] in seen:
            continue
        if end is None:
            raise ValueError("No VAD trigger")
        seen.add(refs[name])
        chosen.append(clip)
        if len(chosen) == n:
            return chosen
    raise ValueError("Incomplete panel")


def stops(remaining, interval):
    return [*range(interval * 16, remaining, interval * 16), remaining]


def newest(arrivals, index, busy):
    """Pending updates may be dropped, audio is always kept. EOF has priority."""
    while index + 1 < len(arrivals) and arrivals[index + 1] / 16 <= busy:
        index += 1
    return index


def compare_audio(previous, current):
    # A nominal attention window does not imply the execution backend respects it.
    mel, encoded = previous
    new_mel, new_encoded = current
    n = max(0, (mel.shape[-1] - 2) // 800)
    if not n:
        return None
    diff = (mel[:, :800*n] - new_mel[:, :800*n]).abs().amax().item()
    delta = (encoded[:104*n] - new_encoded[:104*n]).abs().amax().item()
    return dict(windows=n, mel=diff, encoded=delta)


def preview(asr, wav, gate, wait):
    start = time.perf_counter()
    adapter = asr.adapter
    try:
        if wait != 80:
            asr.adapter = None
        row, hidden = asr.first(wav)
    finally:
        asr.adapter = adapter
    if gate is not None:
        h = F.layer_norm(hidden, hidden.shape[-1:])
        row["emit"] = F.linear(h, gate["weight"], gate["bias"]).sigmoid().item()
        row["ms"] = (time.perf_counter() - start) * 1000
    return row


def certify(asr, wav, ids):
    # Independent uncached forward. Check the greedy choice on every step,
    # including the stop token. This never provides drafts to the timed path.
    x = asr.inputs(wav)
    x["input_ids"] = torch.cat([x.input_ids, x.input_ids.new_tensor([ids])], -1)
    logits, _, _ = asr.prefill(x, keep=len(ids)+1)
    predictions = logits.reshape(-1, logits.size(-1)).argmax(-1).tolist()
    k = accepted_count(ids, predictions)
    return dict(matched=k, exact=k == len(ids) and predictions[-1] in (151643, 151645))


def replay(asr, pcm, end, interval, paired=False, gate=None, reverse=False, resync=False,
           guard=False):
    early = []
    busy = 0
    for wait in (80, 320, 640):
        item = preview(asr, prefix(pcm, end, wait), gate, wait)
        busy = finish_time(busy, wait, item["ms"])
        early.append(dict(wait=wait, finish=busy, **item))
    remaining = len(pcm) - end
    cuts = stops(remaining, interval)
    events, ids, audio, checks = [], [], [], []
    i = skipped = 0
    control = proof = None

    def capture(_, args, output):
        audio.append((args[0], output.last_hidden_state))

    hook = asr.net.audio_tower.register_forward_hook(capture) if paired else None
    try:
        while i < len(cuts):
            j = newest(cuts, i, busy)
            skipped += j - i
            i = j + 1
            stop = cuts[j]
            last = stop == remaining
            window = pcm[max(0, end - 4096):end + stop]
            fixed = rollback(ids, asr.decode) if len(events) >= 2 else []
            modes = [reverse, not reverse] if last and paired else [False]
            for baseline in modes:
                keep = fixed if baseline or not last else []
                proposal = ids[len(keep):]
                if last and resync and not baseline:
                    result, measurement = generate_resync(asr, window, proposal)
                else:
                    result, measurement = generate(asr, window, keep, 192, proposal,
                                                   stop_repetition=guard and not last)
                if baseline:
                    control = measurement
                    control["after_eof"] = finish_time(busy, stop/16, control["ms"]) - stop/16
                    audio.pop()
                else:
                    updated, row, draft = result, measurement, proposal
            if guard and not last and not row["ended"]:
                # Keep the last usable hypothesis. The next update receives all audio.
                row.update(aborted_tokens=len(updated), text=asr.decode(ids), tokens=len(ids))
            else:
                ids = updated
            busy = finish_time(busy, stop/16, row["ms"])
            events.append(dict(available=stop/16, finish=busy, draft=len(draft), ids=ids, **row))
            if len(audio) == 2:
                check = compare_audio(*audio)
                if check is not None:
                    checks.append(check)
                audio.pop(0)
    finally:
        if hook is not None:
            hook.remove()
    if paired:
        proof = certify(asr, window, ids)
    return dict(early=early, events=events, after_eof=busy-remaining/16, skipped=skipped,
                control=control, proof=proof, windows=checks)


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "vad", "weights", "output"):
        p.add_argument(key, type=Path)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--interval", type=int, choices=(2000, 1280, 640, 320), default=2000)
    p.add_argument("--paired", action="store_true")
    p.add_argument("--offset", type=int, default=0, help="Emit a separate shard starting at this index")
    p.add_argument("--resync", action="store_true")
    p.add_argument("--guard", action="store_true", help="Discard repeating or capped partials only")
    p.add_argument("--update", type=Path)
    p.add_argument("--adapter", type=Path)
    p.add_argument("--preview-only", action="store_true")
    p.add_argument("--inputs-from", type=Path, help="Untimed whole-wave controls from a completed S1 run")
    return p.parse_args()


@torch.inference_mode()
def main():
    a = arguments()
    clips = selected(a.data, a.vad, "dev", a.limit)
    asr = Recognizer(a.weights, adapter=a.adapter)
    if a.inputs_from:
        offline(asr, clips, a.inputs_from, a.output)
        return
    gate = None
    if a.update:
        from qwen17_train import merge
        gate = merge(asr.net, a.update)
    _, pcm, end = clips[0]
    for wait in (80, 320, 640):
        preview(asr, prefix(pcm, end, wait), gate, wait)
    generate(asr, prefix(pcm, end, 2000), [], 8)
    with a.output.open("x") as f:
        for i, (name, pcm, end) in enumerate(clips[a.offset:], a.offset):
            if a.preview_only:
                row = dict(early=[dict(wait=w, **preview(asr, prefix(pcm, end, w), gate, w))
                                  for w in (80, 320, 640)])
            else:
                row = replay(asr, pcm, end, a.interval, a.paired, gate, bool(i % 2), a.resync, a.guard)
            print(json.dumps(dict(name=name, **row), ensure_ascii=False), file=f, flush=True)
            print(i+1, round(row.get("after_eof", 0)), row.get("proof"), row.get("windows", [])[-1:],
                  flush=True)


def offline(asr, clips, path, output):
    # All inputs to this diagnostic are complete. Never use these results or
    # amplitudes for measured streaming, threshold selection or training.
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    with output.open("x") as f:
        for i, ((name, pcm, _), row) in enumerate(zip(clips, rows, strict=True)):
            if row["name"] != name:
                raise ValueError("Panel mismatch")
            draft = row["events"][-1]["ids"]
            result = dict(name=name)
            for key, x in (("raw", pcm), ("peak", pcm*(.8/max(1e-8, np.abs(pcm).max())))):
                draft, event = generate_resync(asr, x, draft)
                if not event["ended"]:
                    raise ValueError("Truncated control")
                result[key] = event["text"]
            print(json.dumps(result, ensure_ascii=False), file=f, flush=True)
            print(i+1, flush=True)


if __name__ == "__main__":
    main()
