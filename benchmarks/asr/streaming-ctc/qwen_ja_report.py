"""Matched full transcripts, first characters and single-model streaming scores."""
import argparse
import csv
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from accuracy_report import diagnosis, digit_score, normalize, written_score
from prepare import kana, reading
from qwen_report import (character, compare, gated_preview, lines, metrics, miyabi_metrics,
                         replay_metrics, to_rows, verification)
from score import distance
from summarize100 import delta_interval


@lru_cache(maxsize=8192)
def phonetic(text):
    return kana(reading(text)) if character(text) else ""


def read_transcripts(root, label, rows):
    reports = [item for part in ("synthetic", "fleurs") for item in lines(root / f"{label}-{part}.jsonl")]
    items = {r["name"]: r for r in reports}
    if len(items) != len(rows) or len(reports) != len(rows) or set(items) != {r["name"] for r in rows}:
        raise ValueError(f"Missing or duplicate transcript in {label}")
    if any(abs(items[r["name"]]["seconds"] - r["seconds"]) > 1e-5 for r in rows):
        raise ValueError(f"Recording duration changed in {label}")
    return {name: item["text"] for name, item in items.items()}


def full(rows, transcripts, base):
    names = [r["name"] for r in rows]
    pred = [{k: t[k] for k in names} for t in transcripts]
    scores = written_score(rows, pred)
    readings = [{k: phonetic(t[k]) for k in names} for t in pred]
    reference = [dict(r, ref=normalize(r["text"])) for r in rows]

    def counts(t):
        outputs = {}
        for r in reference:
            text = normalize(t[r["name"]])
            outputs[r["name"]] = dict(edits=distance(r["ref"], text), text=text)
        return outputs

    errors = [counts(t) for t in pred]
    control = counts(base)
    pairs = []
    for arm, hypothesis in zip(errors, pred, strict=True):
        diff = [arm[k]["edits"] - control[k]["edits"] for k in names]
        pairs.append(dict(**diagnosis(reference, arm),
                          better=sum(e < 0 for e in diff), same=diff.count(0), worse=sum(e > 0 for e in diff),
                          short=sum(2 * len(normalize(hypothesis[r["name"]])) < len(r["ref"]) for r in reference)))
    interval = delta_interval(reference, errors, [control] * len(pred))
    chars = sum(len(r["kana"]) for r in rows)
    changes = [sum(distance(r["kana"], t[r["name"]]) for r in rows) for t in readings]
    kana_scores = dict(chars=chars, errors=changes, cer_pct=100 * sum(changes) / len(pred) / chars,
                       exact=[sum(r["kana"] == t[r["name"]] for r in rows) for t in readings])
    return dict(written=scores, no_punctuation=written_score(rows, pred, True),
                digits=digit_score(rows, pred), kana=kana_scores, comparison=pairs,
                accuracy_gain_95_pp=[-float(v) for v in reversed(interval)])


def probes(path, rows, baseline):
    groups = {}
    for v in lines(path):
        wait, name = v["wait"], v["name"]
        block = groups.setdefault(wait, {})
        if name in block:
            raise ValueError("Duplicate prefix")
        block[name] = v
    result = {}
    for wait, block in groups.items():
        if set(block) != {r["name"] for r in rows}:
            raise ValueError("Incomplete probe")
        result[wait] = {}
        for panel in ("train", "held", "miyabi", "fleurs"):
            subset = [r for r in rows if r["panel"] == panel]
            hits = sounds = readable = 0
            for r in subset:
                v = block[r["name"]]
                c = character(v["text"])
                readable += bool(c)
                hits += bool(c) and c == character(r["text"])
                sounds += bool(c) and phonetic(v["text"])[:1] == r["kana"][:1]
            result[wait][panel] = dict(n=len(subset), readable=readable, correct=hits, kana=sounds)
        if baseline:
            result[wait]["gpu_differences"] = sum(
                block["fleurs-" + i["name"]]["token"] != i["token"] for i in baseline[wait])
    return result


def stream_stats(root, previous, rows, label, predictions):
    refs = {r["name"][7:]: r["text"] for r in rows if r["panel"] == "fleurs"}
    final = {k: predictions["fleurs-" + k] for k in refs}
    kana_refs = {r["name"]: r["kana"] for r in rows if r["panel"] == "miyabi"}
    base = label == "base"
    path = previous / "small-dev" if base else root / f"{label}-prefix"
    paced = previous / "miyabi-small.jsonl" if base else root / f"{label}-paced.jsonl"
    stream = previous / "stream-small.jsonl" if base else root / f"{label}-stream.jsonl"
    verify = previous / "verify-small.jsonl" if base else root / f"{label}-verify.jsonl"
    output = {}
    groups = {}
    if path.exists():
        attempts = to_rows(path, refs)
        if not base:
            control = to_rows(previous / "small-dev", refs)
            for k in refs:
                if control[k]["trigger"] != attempts[k]["trigger"]:
                    raise ValueError("Different VAD time")
        groups = compare(attempts, refs, final)
        output["prefix"] = {wait: metrics(items) for wait, items in groups.items()}
        if 320 in groups and 640 in groups:
            output["gate"] = gated_preview(groups, refs)
    if paced.exists():
        output["paced"] = miyabi_metrics(lines(paced), kana_refs)
    if stream.exists():
        items = lines(stream)
        if len(items) != 8 or [i["name"] for i in items] != [
                i["name"] for i in lines(previous / "stream-small.jsonl")]:
            raise ValueError("Different stream panel")
        output["stream"] = replay_metrics(items, refs, final)
        if verify.exists():
            output["eof"] = verification(lines(verify), items, refs, final)
    return output, groups


def cell(s):
    return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s


def write_csv(path, rows, series):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["区分", "音声ID", "参照原文", "文字数"] +
                     [s for label in series for s in (label, f"{label} 誤り数")])
        for row in rows:
            ref = normalize(row["text"])
            values = [row["panel"], row["name"], cell(row["text"]), len(ref)]
            for pred in series.values():
                text = pred[row["name"]]
                values.extend([cell(text), distance(ref, normalize(text))])
            out.writerow(values)


def prefix_csv(path, rows, timed):
    by_name = {r["name"][7:]: r["text"] for r in rows if r["panel"] == "fleurs"}
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["条件", "音声ID", "追加待ちms", "参照先頭", "先頭トークン", "処理ms",
                      "VAD後ms", "初文字正解", "200ms以内かつ正解", "以後の全観測と確定文でも正解"])
        for label, groups in timed.items():
            for wait, items in groups.items():
                for v in items:
                    out.writerow([label, v["name"], wait, character(by_name[v["name"]]), cell(v["text"]),
                                  v["ms"], v["elapsed"], int(v["correct"]),
                                  int(v["correct"] and v["elapsed"] <= 200), int(v["stable"])])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("previous", type=Path)
    p.add_argument("labels", nargs="+")
    args = p.parse_args()
    rows = json.loads((args.root / "clips.json").read_text())
    for row in rows:
        row["group"] = hashlib.sha256(row["text"].encode()).hexdigest()
    panels = {k: [r for r in rows if r["panel"] == k] for k in ("train", "held", "miyabi", "fleurs")}
    if [len(v) for v in panels.values()] != [100, 100, 32, 266]:
        raise ValueError("Unexpected panel sizes")
    predictions = {label: read_transcripts(args.root, label, rows) for label in ["base", *args.labels]}
    summary = {}
    families = {}
    timed = {}
    for label, prediction in predictions.items():
        result, groups = stream_stats(args.root, args.previous, rows, label, prediction)
        if groups:
            timed[label] = groups
        if label != "base":
            info = json.loads((args.root / label / "config.json").read_text())
            family, seed = label.rsplit("-", 1)
            if info["seed"] != int(seed) or seed in families.setdefault(family, {}):
                raise ValueError("Training seed mismatch")
            families[family][seed] = prediction
            result["training"] = info
        probe = args.root / f"{label}-probe.jsonl"
        if probe.exists():
            result["probe"] = probes(probe, rows, groups)
        result["full"] = {k: full(v, [prediction], predictions["base"]) for k, v in panels.items()}
        summary[label] = result
        print(label, [(k, round(s["written"]["accuracy_pct"], 3)) for k, s in result["full"].items()])
    for name, runs in families.items():
        if len(runs) > 1:
            summary[name + "-mean"] = dict(seeds=list(runs), full={
                k: full(v, runs.values(), predictions["base"]) for k, v in panels.items()})
    write_csv(args.root / "comparison.csv", rows, predictions)
    prefix_csv(args.root / "first-character.csv", rows, timed)
    (args.root / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
