"""Generate a portable, local A/B listening form from the paired panel."""
from __future__ import annotations

import argparse
import json
import random
import shutil
from pathlib import Path

from common import atomic_json, sha
from revision_corpus import PANEL


def listening_form(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    audio = output / "audio"
    audio.mkdir(exist_ok=True)
    pairs = []
    rng = random.Random(20261213)

    def clip(name, path, expected=None):
        digest = sha(path)
        if expected and expected != digest:
            raise ValueError(f"changed recording {path}")
        target = audio / f"{digest[:20]}.wav"
        if not target.exists() or sha(target) != digest:
            shutil.copyfile(path, target)
        return {"label": name, "file": target.relative_to(output).as_posix()}

    def group(title, examples):
        flips = [True, False] * ((len(examples) + 1) // 2)
        rng.shuffle(flips)
        rng.shuffle(examples)
        for (text, voice, a, b), flip in zip(examples, flips):
            pairs.append(dict(group=title, text=text, voice=voice, clips=[b, a] if flip else [a, b]))

    return pairs, clip, group


def build_pairs(directory: Path, output: Path) -> list[dict]:
    source = json.loads((directory / "summary.json").read_text())
    if not source["complete"]:
        raise ValueError("incomplete listening panel")
    recordings = {(r["model"], r["steps"], r["key"], r["voice"]): r for r in source["results"]}
    pairs, clip, group = listening_form(output)
    for title, left, right in [
        ("元モデルと追加学習後 · 4ステップ", ("original", 4), ("candidate", 4)),
        ("追加学習後 · 4と2ステップ", ("candidate", 4), ("candidate", 2)),
        ("追加学習後 · 2と1ステップ", ("candidate", 2), ("candidate", 1)),
    ]:
        examples = []
        for key, text, _ in PANEL:
            for voice in ("female", "male"):
                sides = []
                for model, count in (left, right):
                    row = recordings[model, count, key, voice]
                    label = ("元モデル" if model == "original" else "追加学習後") + f" · {count}ステップ"
                    sides.append(clip(label, Path(row["audio"]), row["audio_sha256"]))
                examples.append((text, voice, *sides))
        group(title, examples)
    examples = []
    for voice in ("female", "male"):
        raw, kana = [recordings["candidate", 4, mode, voice] for mode in ("raw", "kana")]
        examples.append((raw["text"], voice, clip("漢字", Path(raw["audio"]), raw["audio_sha256"]),
                         clip("かな指定", Path(kana["audio"]), kana["audio_sha256"])))
    group("読みの指定 · 漸進的（ぜんしんてき）", examples)
    streams = directory / "stream"
    if (streams / "summary.json").exists():
        stream_rows = json.loads((streams / "summary.json").read_text())
        examples = []
        for tag, row in stream_rows.items():
            if "-original-" not in tag:
                continue
            other = tag.replace("-original-", "-candidate-")
            if stream_rows[other]["text"] != row["text"]:
                raise ValueError("stream scripts differ")
            examples.append((row["text"], row["voice"], clip("元モデル", streams / tag / "stream.wav"),
                             clip("追加学習後", streams / other / "stream.wav")))
        group("文字ストリーム · 間とつなぎ目", examples)
    if (streams / "soft.json").exists():
        pair = json.loads((streams / "soft.json").read_text())
        first = pair["flow-0-0"]
        group("句読点のない文 · 区切り方", [
            (first["text"], first["voice"], clip("終端で確定", streams / "flow-0-0/stream.wav"),
             clip("接続表現で確定", streams / "flow-1-0/stream.wav"))])
    return pairs


def write_form(output: Path, pairs: list[dict], conditions: dict):
    data = json.dumps(pairs, ensure_ascii=False).replace("<", "\\u003c")
    template = Path(__file__).with_name("listen.html").read_text()
    (output / "index.html").write_text(template.replace("/*PAIRS*/[]", data))
    atomic_json(output / "conditions.json", conditions)
    shutil.make_archive(str(output), "zip", output)


def review_form(root: Path, stream_dir: Path):
    from run import check_pair
    output = stream_dir / "listening"
    pairs, clip, group = listening_form(output)
    streams = json.loads((stream_dir / "summary.json").read_text())
    rows = {row["tag"]: row for row in streams["records"]}
    examples = []
    for tag, row in rows.items():
        if tag.endswith("-raw") and row["case"] != "stall":
            other = tag.removesuffix("-raw") + "-paced"
            if rows[other]["text"] != row["text"] or rows[other]["voice"] != row["voice"]:
                raise ValueError("stream controls differ")
            examples.append((row["text"], row["voice"], clip("通常", stream_dir / tag / "stream.wav"),
                             clip("句間調整・接続表現で分割", stream_dir / other / "stream.wav")))
    group("文字ストリーム · 語頭と句間の自然さ", examples)
    conditions = {"stream_model": streams["model"], "held_out": {}}
    for seed in (42, 137):
        def path(tag):
            return root / "evaluation" / f"held-{tag}-{seed}" / "summary.json"
        if not path("candidate").exists():
            continue
        candidate = json.loads(path("candidate").read_text())
        if candidate["sha256"] != streams["model"]:
            raise ValueError("streamed and held-out candidates differ")
        for tag, label in (("reference", "保存済みの1000ステップ版"), ("original", "元モデル")):
            control = json.loads(path(tag).read_text())
            check_pair(control, candidate)
            conditions["held_out"][f"{tag}-{seed}"] = control["sha256"]
            examples = []
            for left, right in zip(control["results"], candidate["results"], strict=True):
                examples.append((left["text"], left["voice"],
                                 clip(label, Path(left["audio"]), left.get("audio_sha256")),
                                 clip("改訂版", Path(right["audio"]), right.get("audio_sha256"))))
            group(f"未知の声と文 · {label}と改訂版 · {seed}", examples)
    write_form(output, pairs, conditions)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    output = args.directory / "listening"
    pairs = build_pairs(args.directory, output)
    write_form(output, pairs, json.loads((args.directory / "conditions.json").read_text()))


if __name__ == "__main__":
    main()
