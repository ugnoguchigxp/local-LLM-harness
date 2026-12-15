"""Re-propose remaining draft tokens after a mismatch, with exact greedy verification."""
import argparse
import json
from pathlib import Path
import time

import torch

from qwen_prefix import Recognizer
from qwen_stream import accepted_count, finish_time


def resume_at(draft, start, token):
    # Japanese punctuation, number notation and short substitutions can change
    # the token offset. A false match only proposes tokens, never accepts them.
    for i in range(start, min(len(draft), start+12)):
        if draft[i] == token:
            return i+1
    return None


def generate_resync(asr, pcm, draft, limit=192, *, fixed=(), on_progress=None, lookahead=None,
                    stop_ms=None):
    start = time.perf_counter()
    if limit <= len(fixed):
        raise ValueError("Expected room for another token")
    # A capped or repeating partial must not discard the recording. Leave
    # room for the next greedy token and verify from the start as usual.
    draft = draft[:limit-len(fixed)-1]
    data = asr.inputs(pcm)
    prompt = data.input_ids.size(1)
    if fixed or draft:
        tail = data.input_ids.new_tensor([[*fixed, *draft]])
        data["input_ids"] = torch.cat([data.input_ids, tail], -1)
    scores, _, kv = asr.prefill(data, cache=True, keep=len(draft)+1)
    ids = list(fixed)
    first = None
    proposal = draft
    accepted = pos = retries = 0
    speculative = False
    proposed = hits = 0
    ended = False
    while len(ids) < limit:
        choices = scores.reshape(-1, scores.size(-1)).argmax(-1).tolist()
        k = accepted_count(proposal, choices)
        ids.extend(proposal[:k])
        if speculative:
            hits += k
        else:
            pos += k
        accepted += k
        if k < len(proposal):
            kv.crop(prompt+len(ids))
        token = choices[k]
        if token in (151643, 151645):
            ended = True
        else:
            ids.append(token)
        if first is None and any(c.isalnum() for c in asr.decode(ids[len(fixed):])):
            first = (time.perf_counter()-start)*1000
        if on_progress is not None and not ended:
            text = asr.decode(ids)
            on_progress((time.perf_counter()-start)*1000, text)
        if ended or len(ids) >= limit:
            break
        if stop_ms is not None and (time.perf_counter()-start)*1000 >= stop_ms:
            break
        # The cache ends just before the new greedy token, never past a rejected ID.
        proposal = []
        speculative = False
        match = resume_at(draft, pos, token)
        if match is not None:
            pos = match
            proposal = draft[pos:pos+limit-len(ids)-1]
            retries += bool(proposal)
        if not proposal and lookahead is not None:
            # There is no more matching draft. Check training-text suggestions
            # in the same forward pass as the new token, including the next
            # greedy choice. A wrong guess is cropped like any other mismatch.
            proposal = lookahead(ids)[:limit-len(ids)-1]
            speculative = bool(proposal)
            proposed += len(proposal)
        tail = data.input_ids.new_tensor([[token, *proposal]])
        out = asr.net.model(input_ids=tail, past_key_values=kv, use_cache=True)
        kv = out.past_key_values
        scores = asr.net.lm_head(out.last_hidden_state)
    text = asr.decode(ids)
    extra = dict(proposed=proposed, hits=hits) if lookahead is not None else {}
    return ids, dict(ms=(time.perf_counter()-start)*1000, first_ms=first, text=text, retries=retries,
                     fixed=len(fixed), tokens=len(ids), accepted=accepted, ended=ended, **extra)


@torch.inference_mode()
def main():
    from qwen17_round import selected
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "vad", "weights", "stream", "output"):
        p.add_argument(name, type=Path)
    a = p.parse_args()
    rows = [json.loads(line) for line in a.stream.read_text().splitlines()]
    clips = selected(a.data, a.vad, "dev", len(rows))
    asr = Recognizer(a.weights)
    with a.output.open("x") as f:
        for i, ((name, pcm, end), row) in enumerate(zip(clips, rows, strict=True)):
            if name != row["name"]:
                raise ValueError("Different panel")
            before = row["events"][:-1]
            draft = before[-1]["ids"] if before else []
            busy = before[-1]["finish"] if before else row["early"][-1]["finish"]
            raw = pcm[max(0, end-4096):]
            if not i:
                generate_resync(asr, raw, draft)
            ids, event = generate_resync(asr, raw, draft)
            last = (len(pcm)-end)/16
            finish = finish_time(busy, last, event["ms"])
            same = ids == row["events"][-1]["ids"]
            final = dict(ids=ids, available=last, finish=finish, draft=len(draft), **event)
            result = dict(name=name, early=row["early"], events=[*before, final], after_eof=finish-last,
                          same=same, skipped=row["skipped"])
            print(json.dumps(result, ensure_ascii=False), file=f, flush=True)
            print(i+1, same, round(finish-last), event["retries"], flush=True)


if __name__ == "__main__":
    main()
