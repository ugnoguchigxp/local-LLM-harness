"""Low-level signal checks. RMS activity is a proxy, not a speech detector."""
from __future__ import annotations

import itertools
from dataclasses import dataclass


@dataclass
class PhrasePacing:
    """Limit doubled pauses at joins without cutting a voiced chunk or an internal pause."""
    sr: int
    previous_tail: int = 0
    minimum_gap: int = 0

    def chunks(self, source, phrase: str):
        import numpy as np
        width = 2 * (self.sr // 100)
        sentence = phrase.rstrip().endswith(("。", "！", "？", "!", "?"))
        tail_limit = 32 if sentence else 16
        pending = b""
        begun = False
        tail = 0
        for pcm in source:
            block = pending + pcm
            samples = np.frombuffer(block, dtype="<i2").astype(np.float32) / 32768
            indices = np.flatnonzero(levels(samples, self.sr) >= .001)
            if not len(indices):
                pending = block
                continue
            prefix = b""
            start = 0
            if not begun:
                head = int(indices[0])
                # Retain 100 ms of pre-roll, even before a soft initial consonant.
                start = max(0, head - 10) * width
                needed = max(0, self.minimum_gap - self.previous_tail - min(head, 10))
                prefix = bytes(needed * width)
                begun = True
            last = min((int(indices[-1]) + 1) * width, len(block))
            stop = min(len(block), last + tail_limit * width)
            tail = (stop - last) // width
            pending = block[stop:]
            # If a later chunk contains speech, its preceding quiet interval
            # is internal to the phrase and is emitted intact with that chunk.
            yield prefix + block[start:stop]
        if not begun:
            raise ValueError("no signal in generated phrase")
        if tail < tail_limit and pending:
            extra = pending[:(tail_limit - tail) * width]
            tail += len(extra) // width
            yield extra
        self.previous_tail = tail
        self.minimum_gap = 26 if sentence else 13


def playout(events: list[dict], sr: int, onset_s: float | None) -> dict:
    """Earliest output with immediate playback, including stalls before onset."""
    offset = samples = 0
    start = None
    for event in events:
        offset = max(offset, event["arrival"] - samples / sr)
        samples += event["samples"]
        if onset_s is not None and start is None and samples > round(onset_s * sr):
            start = offset + onset_s
    return {"signal_start_s": start,
            "buffer_deficit_s": offset - events[0]["arrival"] if events else 0.}


def levels(audio, sr: int):
    """Non-overlapping 10 ms RMS frames, with one partial frame at the end."""
    import numpy as np
    if sr < 100 or sr % 100 or audio.ndim != 1 or not len(audio) or not np.isfinite(audio).all():
        raise ValueError("expected finite mono audio with an integral 10 ms frame length")
    width = sr // 100
    if len(audio) % width:
        audio = np.pad(audio, (0, -len(audio) % width))
    return np.sqrt(np.mean(np.square(audio.reshape(-1, width)), axis=1))


def activity(audio, sr: int) -> dict:
    import numpy as np
    active = levels(audio, sr) >= 10 ** (-50 / 20)
    indices = np.flatnonzero(active)
    if not len(indices):
        return {"onset_s": None, "tail_s": None, "pause_s": None}
    first, last = int(indices[0]), int(indices[-1])
    gap = max((sum(1 for _ in group) for loud, group in
               itertools.groupby(active[first:last + 1]) if not loud), default=0)
    return {"onset_s": first / 100, "tail_s": (len(active) - last - 1) / 100, "pause_s": gap / 100}


def trim_quiet_edges(audio, sr: int):
    """Only remove contiguous edge frames below -60 dBFS, keeping a safety margin."""
    import numpy as np
    rms = levels(audio, sr)
    indices = np.flatnonzero(rms >= .001)
    before = activity(audio, sr)
    left = right = 0
    if len(indices):
        head, tail = int(indices[0]), len(rms) - 1 - int(indices[-1])
        left = (head - 12) * (sr // 100) if head > 25 else 0
        right = max(0, len(audio) - (int(indices[-1]) + 1 + 16) * (sr // 100)) if tail > 30 else 0
    clean = audio[left:len(audio) - right]
    after = activity(clean, sr)
    reasons = []
    if after["onset_s"] is None or len(clean) < sr:
        reasons.append("no-activity-or-too-short")
    else:
        # Trial-specific limits for short, single-sentence teacher clips only.
        for name, limit in (("onset_s", .5), ("tail_s", .6), ("pause_s", 1.)):
            if after[name] > limit:
                reasons.append(name)
    return clean, {"before": before, "after": after, "head_cut_s": left / sr,
                   "tail_cut_s": right / sr, "review": reasons}
