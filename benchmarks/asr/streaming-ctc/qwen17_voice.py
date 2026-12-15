"""Record contiguous Silero decisions on 20 ms packets for the serial ASR replay."""
import argparse
import json
from pathlib import Path

from qwen17_round import selected
from qwen17_stream_audit import Detector, arrivals, detector_session
from qwen_report import lines


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("data", "vad", "timings", "output"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    rows = lines(a.timings)
    session = detector_session(a.vad)
    clips = selected(a.data, a.vad, "dev", len(rows))
    with a.output.open("x") as f:
        for (name, pcm, trigger), row in zip(clips, rows, strict=True):
            d = Detector(session)
            voice = [pos for packet in arrivals(pcm) for pos, prob in d.push(packet) if prob >= .5]
            if (name != row["name"] or voice[0] != trigger or voice[-1] != row["last_voice"]
                    or len(pcm) != row["samples"]):
                raise ValueError("Panel or VAD changed")
            print(json.dumps(dict(name=name, blocks=voice)), file=f)


if __name__ == "__main__":
    main()
