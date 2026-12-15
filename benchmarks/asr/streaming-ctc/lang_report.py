"""Japanese prefix language decisions and a held-out Mandarin control."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re

import torch
from safetensors.torch import load_file

from accuracy_report import normalize
from asr_numbers import quantities
from compare_asr_bases import paired
from fleurs_data import references
from lang_update import adjustment, CHINESE, LANGUAGE
from qwen_ja_report import cell
from qwen_report import character, lines


def predictions(path, refs):
    dataset = lines(path)
    items = {r["name"]: r for r in dataset}
    if set(items) != set(refs) or len(items) != len(dataset):
        raise ValueError(f"Panel mismatch in {path}")
    return items


def classify(items, refs):
    labels = Counter(r["detected"] for r in items.values())
    hits = {k: character(v["text"]) == character(refs[k]) for k, v in items.items()}
    if None in labels and len(labels) != 1:
        raise ValueError("Do not mix forced and detected languages")
    return dict(labels=None if None in labels else dict(labels), n=len(items), first=sum(hits.values()),
                empty=sum(not character(r["text"]) for r in items.values()),
                kana=sum(bool(re.search("[ぁ-ゖァ-ヺ]", r["text"])) for r in items.values())), hits


def matched_language(root, out, lang, wait):
    path = root / f"dev-{lang}-{wait}"
    data = load_file(path.with_suffix(".safetensors"))
    keys = json.loads(path.with_suffix(".json").read_text())
    if len(set(keys)) != 266 or len(keys) != 266 or not (data["language"] == LANGUAGE).all():
        raise ValueError("Unexpected size or first token")
    adjustments = {"base": 0., "constant_two": 2.}
    for weight in ((1, 4, "ja") if lang == "ja" else (1, 4)):
        for seed in (42, 73, 2026):
            state = load_file(root / f"boost-{weight}-{seed}.safetensors")
            adjustments[f"w{weight}-{seed}"] = adjustment(data["h"], state)
    counts = {}
    for name, boost in adjustments.items():
        ja = (data["margin"] + boost > 0)
        counts[name] = dict(ja=ja.sum().item(), chinese=((~ja) & (data["alternative"] == CHINESE)).sum().item())
        if lang == "ja" and (name == "base" or (name in ("w4-42", "wja-42") and wait == 320)):
            path = {"base": out / f"lang-big/prefix-{wait}.jsonl",
                    "w4-42": root / "verified-320.jsonl", "wja-42": root / "japanese-320.jsonl"}[name]
            actual = predictions(path, keys)
            counts[name]["native_mismatch"] = sum((actual[k]["detected"] == "Japanese") != guess
                                                   for k, guess in zip(keys, ja.tolist(), strict=True))
    return counts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("data", "japanese", "out"):
        p.add_argument(arg, type=Path)
    args = p.parse_args()
    refs = references(args.data)
    short = {r["name"]: r["text"] for r in json.loads((args.japanese / "clips.json").read_text())
             if r["panel"] == "miyabi"}
    report = dict(auto={}, miyabi={}, update={}, replay={})
    for size, wait in (("big", 80), ("small", 128)):
        folder = args.out / f"lang-{size}"
        report["auto"][size] = {}
        for part in (f"prefix-{wait}", "prefix-320", "prefix-640", "prefix-1280", "full-auto"):
            dataset = predictions(folder / f"{part}.jsonl", refs)
            report["auto"][size][part] = classify(dataset, refs)[0]
        paths = {mode: folder / f"miyabi-{mode}.jsonl" for mode in ("auto", "ja")}
        if size == "big":
            paths["trained"] = args.out / "lang-tuned/japanese-miyabi.jsonl"
        for mode, source in paths.items():
            dataset = predictions(source, short)
            stats = classify(dataset, short)[0]
            stats["exact"] = sum(normalize(quantities(short[k])[0], True).casefold() ==
                                 normalize(quantities(v["text"])[0], True).casefold() for k, v in dataset.items())
            report["miyabi"][f"{size}-{mode}"] = stats
    tuned = args.out / "lang-tuned"
    early = predictions(tuned / "japanese-80.jsonl", refs)
    fixed = predictions(tuned / "forced-80.jsonl", refs)
    report["early"] = dict(trained=classify(early, refs)[0], forced=classify(fixed, refs)[0],
                           same_as_ja=sum(early[k]["text"] == fixed[k]["text"] for k in refs))
    for lang in ("ja", "cmn"):
        for wait in (320, 640):
            report["update"][f"{lang}-{wait}"] = matched_language(tuned, args.out, lang, wait)
    series = {"auto": predictions(args.out / "lang-big/prefix-320.jsonl", refs),
              "tuned": predictions(tuned / "verified-320.jsonl", refs),
              "japanese_train": predictions(tuned / "japanese-320.jsonl", refs),
              "ja": predictions(tuned / "forced-320.jsonl", refs)}
    scores = {}
    for key, items in series.items():
        report["replay"][key], scores[key] = classify(items, refs)
    for mode in ("tuned", "japanese_train", "ja"):
        report["replay"][mode]["gain"] = paired({k: dict(text=v) for k, v in refs.items()}, scores[mode], scores["auto"])
        report["replay"][mode]["same_as_ja"] = sum(series[mode][k]["text"] == series["ja"][k]["text"] for k in refs)
    for label in ("Chinese", "Cantonese"):
        keys = [k for k, v in series["auto"].items() if v["detected"] == label]
        report["replay"][label] = {m: dict(n=len(keys), correct=sum(scores[m][k] for k in keys),
            detected_ja=sum(items[k]["detected"] == "Japanese" for k in keys)) for m, items in series.items()}
    with (args.out / "language.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["録音", "日本語原文", "自動判定", "自動の出力", "日本語学習後の判定", "日本語学習後の出力",
                    "日本語指定の出力", "2言語学習後の判定", "2言語学習後の出力"])
        for k, ref in refs.items():
            a, b, c, d = (series[m][k] for m in ("auto", "japanese_train", "ja", "tuned"))
            w.writerow([k, cell(ref), a["detected"], cell(a["text"]), b["detected"], cell(b["text"]),
                        cell(c["text"]), d["detected"], cell(d["text"])])
    (args.out / "language.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
