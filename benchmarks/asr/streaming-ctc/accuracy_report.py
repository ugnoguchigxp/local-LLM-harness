"""Compare written Japanese and phonetic streaming results on separate scales."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import unicodedata

import numpy as np

from fleurs_data import references
from punctuate import format_counts
from score import distance, edits
from summarize100 import SEEDS, delta_interval, stats


def normalize(text, strip_punctuation=False):
    return "".join(c for c in unicodedata.normalize("NFKC", text)
                   if not c.isspace() and not (strip_punctuation and unicodedata.category(c).startswith("P")))


def digit_score(rows, hypotheses):
    """Literal written digit spans in order. Kanji readings are not normalized."""
    def spans(text):
        return re.findall("[0-9]+", normalize(text))

    expected = {r["name"]: spans(r["text"]) for r in rows}
    present = {k: v for k, v in expected.items() if v}
    return dict(clips=len(present),
                exact=[sum(spans(h[k]) == v for k, v in present.items()) for h in hypotheses],
                spurious=[sum(bool(spans(h[k])) for k, v in expected.items() if not v) for h in hypotheses])


def comparison_csv(root, rows, series):
    """One row per recording. Show the first training seed, retaining all runs in JSONL."""
    def cell(s):
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s

    with (root / "japanese-comparison.csv").open("w", newline="", encoding="utf-8-sig") as f:
        out = csv.writer(f)
        out.writerow(["音声ID", "参照原文", "参照文字数", "Qwen3-ASR", "誤り数 Qwen",
                      "ReazonSpeech 候補4", "誤り数 整形前", "候補4＋句読点・数字（シード42）", "誤り数 整形後"])
        for r in rows:
            ref = normalize(r["text"])
            fields = [r["name"], cell(r["text"]), len(ref)]
            for model in ("qwen-rocm", "beam", "beam-counts"):
                text = series[model][0][r["name"]]
                fields.extend([cell(text), distance(ref, normalize(text))])
            out.writerow(fields)


def written_score(rows, hypotheses, strip_punctuation=False):
    """Average edits over training seeds before resampling distinct source texts."""
    correct, passed, totals = [], [], []
    keys = sorted({r["group"] for r in rows})
    idx = {h: i for i, h in enumerate(keys)}
    values = np.zeros((len(keys), 2))
    refs = [normalize(r["text"], strip_punctuation) for r in rows]
    for hyp in hypotheses:
        if set(hyp) != {r["name"] for r in rows}:
            raise ValueError("Mismatched Japanese evaluation set")
        errors = []
        for r, ref in zip(rows, refs, strict=True):
            n = distance(ref, normalize(hyp[r["name"]], strip_punctuation))
            values[idx[r["group"]]] += (n, len(ref))
            errors.append(n)
        correct.append(errors.count(0))
        passed.append(sum(10 * e <= len(t) for e, t in zip(errors, refs, strict=True)))
        totals.append(sum(errors))
    choices = np.random.default_rng(42).integers(len(keys), size=(10000, len(keys)))
    errors, chars = values[choices].sum(1).T
    interval = np.percentile(100 * (1 - errors / chars), [2.5, 97.5])
    chars = sum(map(len, refs))
    return dict(clips=len(rows), groups=len(keys), chars=chars, errors=totals,
                accuracy_pct=100 * (1 - sum(totals) / len(totals) / chars),
                accuracy_95_pct=interval.tolist(), exact=correct, at_least_90=passed)


def written(root, rows):
    refs = {"fleurs-" + k: v for k, v in references(root).items()}
    rows = [dict(r, text=refs[r["name"]]) for r in rows]
    if len(rows) != len(refs) or any(hashlib.sha256(r["text"].encode()).hexdigest() != r["group"]
                                     for r in rows):
        raise ValueError("Different references from the streaming panel")

    def read(name):
        lines = [json.loads(line) for line in (root / f"{name}.jsonl").read_text().splitlines()]
        result = {r["name"]: r["text"] for r in lines}
        if len(lines) != len(result):
            raise ValueError(f"Duplicate hypothesis in {name}")
        return result

    series = {}
    for model in ("reazon", "beam", "padded", "paddedbeam", "qwen-rocm"):
        raw = read(model)
        series[model] = [raw]
        if model != "qwen-rocm":
            series[model + "-stop"] = [{k: text + "。" if text else text for k, text in raw.items()}]
            series[model + "-punct"] = [read(f"{model}-punct-{seed}") for seed in SEEDS]
            series[model + "-counts"] = [{k: format_counts(text) for k, text in run.items()}
                                         for run in series[model + "-punct"]]
    table = {}
    for name, runs in series.items():
        table[name] = dict(written=written_score(rows, runs), no_punct=written_score(rows, runs, True),
                           digits=digit_score(rows, runs))
        if name.endswith(("-stop", "-punct")):
            base = series[name.split("-")[0]][0]
            for run in runs:
                if any(normalize(text, True) != normalize(base[k], True) for k, text in run.items()):
                    raise ValueError("Punctuation changed content")
    comparison_csv(root, rows, series)
    with (root / "japanese-comparison.jsonl").open("w") as f:
        for r in rows:
            name = r["name"]
            hyps = {key: [arm[name] for arm in runs] for key, runs in series.items()}
            item = dict(name=name, reference=r["text"], transcripts=hyps)
            print(json.dumps(item, ensure_ascii=False), file=f)
    return table


def diagnosis(rows, predictions):
    substitutions = Counter()
    for r in rows:
        pred = predictions[r["name"]]
        changes = list(edits(r["ref"], pred["text"]))
        if len(changes) != pred["edits"]:
            raise ValueError("Edit alignment disagrees with CER")
        substitutions.update(changes)
    return dict(substitutions=sum(n for (r, h), n in substitutions.items() if r and h),
                deletions=sum(n for (r, h), n in substitutions.items() if not h),
                insertions=sum(n for (r, h), n in substitutions.items() if not r),
                frequent=substitutions.most_common(12))


def streaming(root, records):
    table = {}
    controls = []
    for name in ("mtp0-0", "mtp1-0.1", "mtp2-0.1", "mtp2-0.3", "real50", "real100"):
        arms = []
        for seed in SEEDS:
            key = f"{name}-{seed}"
            predictions = json.loads((root / f"{key}.results.json").read_text())["predictions"]
            if set(predictions) != {r["name"] for r in records}:
                raise ValueError(f"Missing recordings for {key}")
            if name.startswith("mtp"):
                def order(run):
                    return json.loads((root / run / "config.json").read_text())["order_sha256"]
                if order(key) != order(f"mtp0-0-{seed}"):
                    raise ValueError(f"Training order mismatch for {key}")
            arms.append(predictions)
        if not controls:
            controls = arms
        result = {}
        for panel in ("train", "held", "miyabi", "fleurs"):
            rows = [r for r in records if r["panel"] == panel]
            metrics = stats(rows, arms, controls)
            if panel == "fleurs":
                metrics["cer_delta_95_pp"] = delta_interval(rows, arms, controls)
                metrics["errors_seed42"] = diagnosis(rows, arms[0])
            result[panel] = metrics
        table[name] = result
    return table


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    root = p.parse_args().root
    records = json.loads((root / "windows.json").read_text())
    final = written(root, [r for r in records if r["panel"] == "fleurs"])
    results = dict(seeds=SEEDS, final=final, kana=streaming(root, records))
    (root / "accuracy.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
