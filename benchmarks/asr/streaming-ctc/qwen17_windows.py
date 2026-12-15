"""Isolate audio windows explicitly and test cache safety at identical draft IDs.

This is an EOF ablation. The penultimate draft and the service queue come from
the unmodified S1 stream. No future text or human transcript enters generation.
"""
import argparse
import json
from pathlib import Path
import time

import torch

from qwen17_round import certify, selected
from qwen17_resync import generate_resync
from qwen_prefix import Recognizer
from qwen_stream import finish_time, generate


def reusable(old, new, width):
    """Drop the final two frames and stop at the first changed complete window."""
    count = max(0, (min(old.size(-1), new.size(-1))-2)//width)
    for i in range(count):
        block = slice(i*width, (i+1)*width)
        if not torch.equal(old[..., block], new[..., block]):
            return i
    return count


class Windowed:
    def __init__(self, asr, seconds, mode="fresh", previous=None):
        self.asr = asr
        self.net = asr.net
        self.device = asr.device
        self.decode = asr.decode
        self.width = seconds*100
        self.mode = mode
        self.previous = previous
        self.reused = 0

    def inputs(self, pcm):
        self.start = time.perf_counter()
        return self.asr.inputs(pcm)

    def prefill(self, data, cache=False, keep=1):
        mel = data.input_features
        ids = data.input_ids
        saved = self.previous
        n = 0
        if self.mode != "fresh" and saved is not None:
            if self.width != saved.width or self.net is not saved.net:
                raise ValueError("Changed encoder")
            n = reusable(saved.mel, mel, self.width)
        self.reused = n
        self.mel = mel
        self.parts = saved.parts[:n] if n else []
        # Each attention call receives exactly one window. A short final window
        # keeps the stock short-input convolution and is always recomputed.
        for chunk in mel[0, :, n*self.width:].split(self.width, dim=-1):
            lengths = ids.new_tensor([chunk.shape[-1]])
            self.parts.append(self.net.audio_tower(chunk, feature_lens=lengths).last_hidden_state)
        audio = torch.cat(self.parts)
        mask = ids == self.net.config.audio_token_id
        if mask.sum().item() != len(audio):
            raise ValueError("Audio token count changed")
        x = self.net.get_input_embeddings()(ids).masked_scatter(mask.unsqueeze(-1), audio)
        self.prompt = ids
        kv = None
        if n and self.mode == "kv":
            count = int(mask[0].nonzero()[0].item()) + n*(self.width//100)*13
            if not torch.equal(saved.prompt[:, :count], ids[:, :count]):
                raise ValueError("Changed prefix")
            kv = saved.kv
            kv.crop(count)
            x = x[:, count:]
        out = self.net.model(inputs_embeds=x, past_key_values=kv, use_cache=cache)
        self.kv = out.past_key_values
        h = out.last_hidden_state[:, -1] if keep == 1 else out.last_hidden_state[:, -keep:]
        scores = self.net.lm_head(h)
        torch.cuda.synchronize()
        self.elapsed = (time.perf_counter()-self.start)*1000
        return scores, h, self.kv


def check_draft(model, wav, draft):
    data = model.inputs(wav)
    data["input_ids"] = torch.cat([data.input_ids, data.input_ids.new_tensor([draft])], -1)
    scores, _, _ = model.prefill(data, cache=True, keep=len(draft)+1)
    return scores.reshape(-1, scores.size(-1)).argmax(-1).tolist()


def measure(asr, row, pcm, end, seconds, index, resync=False):
    raw = pcm[max(0, end-4096):]
    before = row["events"][:-1]
    draft = before[-1]["ids"] if before else []
    busy = before[-1]["finish"] if before else row["early"][-1]["finish"]
    last = row["events"][-1]["available"]
    if last != (len(pcm)-end)/16:
        raise ValueError("Input changed")
    saved = None
    if before:
        saved = Windowed(asr, seconds)
        prev = pcm[max(0, end-4096):end+round(before[-1]["available"]*16)]
        saved.prefill(saved.inputs(prev), cache=True)
    ms, predictions = {}, {}
    modes = ["kv"] if resync else ["fresh", "audio", "kv"]
    for mode in modes[index%3:] + modes[:index%3]:
        model = Windowed(asr, seconds, mode, saved)
        if mode == "kv":
            if resync:
                ids, event = generate_resync(model, raw, draft)
            else:
                ids, event = generate(model, raw, [], 192, draft)
            reused = model.reused
        else:
            predictions[mode] = check_draft(model, raw, draft)
        ms[mode] = model.elapsed
    proof = certify(Windowed(asr, seconds), raw, ids)
    elapsed = finish_time(busy, last, event["ms"]) - last
    return dict(name=row["name"], prefill=ms, proof=proof, after_eof=elapsed,
                audio_same=None if resync else predictions["fresh"] == predictions["audio"], reused=reused,
                event=event)


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "vad", "weights", "stream", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--seconds", type=int, choices=(8, 4, 2, 1), default=8)
    p.add_argument("--resync", action="store_true", help="KV mode with verified suffix re-proposal")
    a = p.parse_args()
    rows = [json.loads(s) for s in a.stream.read_text().splitlines()]
    clips = selected(a.data, a.vad, "dev", len(rows))
    asr = Recognizer(a.weights)
    _, pcm, end = clips[0]
    generate(Windowed(asr, a.seconds), pcm[max(0, end-4096):end+32000], [], 8)
    with a.output.open("x") as f:
        for i, ((name, pcm, end), row) in enumerate(zip(clips, rows, strict=True)):
            if row["name"] != name:
                raise ValueError("Order changed")
            result = measure(asr, row, pcm, end, a.seconds, i, a.resync)
            print(json.dumps(result, ensure_ascii=False), file=f, flush=True)
            print(i+1, result["reused"], result["proof"]["exact"], result["audio_same"],
                  [round(v) for v in result["prefill"].values()],
                  round(result["after_eof"]), flush=True)


if __name__ == "__main__":
    main()
