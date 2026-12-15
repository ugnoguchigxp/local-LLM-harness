"""Aggregate repeated training runs without counting seeds as independent recordings."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path

import numpy as np

from score import changes, summary


SEEDS = (42, 73, 2026)


def stats(rows, arms, controls):
    names = [r["name"] for r in rows]
    combined = [(r, arm[r["name"]], control[r["name"]])
                for arm, control in zip(arms, controls, strict=True) for r in rows]
    n = len(combined)
    chars = sum(len(r["ref"]) for r, _, _ in combined)
    first = [p["need"] - q["need"] for r, p, q in combined if p["first"] == q["first"] == r["ref"][0]]
    last = [p["last"] - q["last"] for r, p, q in combined if p["text"][-1:] == q["text"][-1:] == r["ref"][-1]]
    unchanged = [p["last"] - q["last"] for _, p, q in combined if p["text"] and p["text"] == q["text"]]
    return dict(clips=len(names), chars=chars // len(arms),
                exact_pct=100 * sum(p["text"] == r["ref"] for r, p, _ in combined) / n,
                exact_counts=[sum(a[r["name"]]["text"] == r["ref"] for r in rows) for a in arms],
                first_pct=100 * sum(p["first"] == r["ref"][0] for r, p, _ in combined) / n,
                last_pct=100 * sum(p["text"][-1:] == r["ref"][-1:] for r, p, _ in combined) / n,
                cer_pct=100 * sum(p["edits"] for _, p, _ in combined) / chars,
                missing=sum(p["need"] is None for _, p, _ in combined),
                first_correct=changes(first), last_correct=changes(last), last_same_text=changes(unchanged))


def delta_interval(rows, arms, controls):
    idx = {h: i for i, h in enumerate(sorted({r["group"] for r in rows}))}
    values = np.zeros((len(idx), 2))
    for row in rows:
        name, ref = row["name"], row["ref"]
        for arm, ctrl in zip(arms, controls, strict=True):
            p, q = arm[name], ctrl[name]
            values[idx[row["group"]]] += (p["edits"] - q["edits"], len(ref))
    choices = np.random.default_rng(42).integers(len(idx), size=(10000, len(idx)))
    errors, chars = values[choices].sum(1).T
    return np.percentile(100 * errors / chars, [2.5, 97.5]).tolist()


def runs(root, records):
    series = {}
    for file in sorted(root.glob("*.results.json")):
        name = file.name.removesuffix(".results.json")
        method, seed = name.rsplit("-", 1) if name != "base" else ("base", "0")
        output = json.loads(file.read_text())["predictions"]
        if set(output) != {r["name"] for r in records}:
            raise ValueError(f"Panel differs in {name}")
        if method != "base":
            source = f"ctc-{seed}" if method.startswith(("blank", "skip")) else name
            def config(run):
                return json.loads((root / run / "config.json").read_text())
            if config(source)["order_sha256"] != config(f"ctc-{seed}")["order_sha256"]:
                raise ValueError(f"Different training order in {name}")
        series.setdefault(method, {})[int(seed)] = output
    return {k: [v[i] for i in ((0,) if k == "base" else SEEDS)] for k, v in series.items()}


def compare(records, series):
    report = {}
    for method, arms in series.items():
        ctrl = "ctc"
        if method in ("base", "ctc"):
            ctrl = "base"
        elif method in ("trim300", "trim500"):
            ctrl = "trim0"
        elif method.startswith("rnnt"):
            ctrl = "rnnt0"
        controls = series[ctrl] if ctrl != "base" else series["base"] * len(arms)
        result = dict(relative_to=ctrl)
        for panel in ("train", "held", "miyabi", "fleurs"):
            rows = [r for r in records if r["panel"] == panel]
            result[panel] = stats(rows, arms, controls)
            if method in ("ctc", "keep160", "keep240", "keep80") and panel in ("held", "fleurs"):
                result[panel]["cer_delta_95_pp"] = delta_interval(rows, arms, controls)
        report[method] = result
    return report


def summarize_live(root, records):
    def read(path):
        return [json.loads(line) for line in path.read_text().splitlines()]

    def collect(prefix, ms):
        rows = [v for path in sorted(root.glob(f"{prefix}-*.jsonl")) for v in read(path)]
        if Counter(p["name"] for p in rows) != Counter(r["name"] for r in records):
            raise ValueError(f"Expected one {ms} ms replay per recording")
        if any(p["ms"] != ms or p["run"] != "ctc-42" for p in rows):
            raise ValueError("Mismatched model or input interval")
        return {p["name"]: p for p in rows}

    preview, control = collect("preview", 20), collect("control", 40)
    panels = {r["name"]: r["panel"] for r in records}
    result = {}
    for key in ("train", "held", "miyabi", "fleurs"):
        pairs = [(preview[k], control[k]) for k in panels if panels[k] == key]
        diffs = [p["first"]["need"] - q["first"]["need"] for p, q in pairs if p["first"] and q["first"]]
        result[key] = dict(deltas=dict(Counter(diffs)), unpaired=len(pairs) - len(diffs),
                           first_changed=sum((p["first"] or {}).get("char") != (q["first"] or {}).get("char")
                                             for p, q in pairs),
                           text_changed=sum(p["text"] != q["text"] for p, q in pairs),
                           control_mismatch=sum(not q["same_first"] or not q["same_final"] or q["delta"] != 0
                                                for _, q in pairs))
    pair = read(root / "pair.jsonl")
    clips = {k for k, v in panels.items() if v == "miyabi"}
    for ms in (20, 40):
        part = [p for p in pair if p["ms"] == ms]
        if Counter(p["name"] for p in part) != Counter(clips):
            raise ValueError("Incomplete real-time pair")
        result[str(ms)] = dict(ttft=summary([v["first"]["ttft"] for v in part if v["first"]]),
                               missing=sum(not v["first"] for v in part),
                               same=sum(v["same_first"] and v["same_final"] for v in part),
                               within_50=sum(bool(v["first"]) and 0 <= v["first"]["ttft"] <= 50 for v in part))
    for log in ("gate-live", "paced"):
        rows = read(root / (log + ".jsonl"))
        for name in {v["run"] for v in rows}:
            panel = [v for v in rows if v["run"] == name]
            if Counter(v["name"] for v in panel) != Counter(clips):
                raise ValueError(f"Incomplete live check for {name}")
            result[log + "/" + name] = dict(matches=sum(v["matches"] for v in panel),
                                            process_ms=sum(v["process_ms"] or 0 for v in panel),
                                            ttft=summary([v["first"]["ttft"] for v in panel
                                                          if v["first"] and v["first"]["ttft"] is not None]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root
    records = json.loads((root / "windows.json").read_text())
    series = runs(root, records)
    results = dict(seeds=SEEDS, comparison=compare(records, series), replay=summarize_live(root, records))
    (root / "summary.json").write_text(json.dumps(results, indent=2, sort_keys=True))
    with (root / "kana100.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["用途", "音声ID", "参照かな", "公開重み", "通常CTC", "初文字正解", "全文一致", "誤り数", "無音160ms"])
        for row in records:
            if row["panel"] not in ("train", "held"):
                continue
            name, ref = row["name"], row["ref"]
            pred = series["ctc"][0][name]
            writer.writerow(["学習" if row["panel"] == "train" else "学習外", name, ref,
                             series["base"][0][name]["text"], pred["text"], int(pred["first"] == ref[0]),
                             int(pred["text"] == ref), pred["edits"], series["keep160"][0][name]["text"]])


if __name__ == "__main__":
    main()
