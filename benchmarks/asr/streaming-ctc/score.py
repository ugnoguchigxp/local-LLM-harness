"""Score cached CTC predictions against a matched control and paired 40 ms replays."""
import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np


def edit_rows(a, b):
    prev = list(range(len(b) + 1))
    yield prev
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + (x != y)))
        prev = cur
        yield prev


def distance(a, b):
    for row in edit_rows(a, b):
        last = row[-1]
    return last


def edits(ref, text):
    """One minimum-cost alignment. Prefer diagonal, then deletion on ties."""
    costs = list(edit_rows(ref, text))
    i, j = len(ref), len(text)
    while i or j:
        if i and j and costs[i][j] == costs[i-1][j-1] + (ref[i-1] != text[j-1]):
            i -= 1
            j -= 1
            if ref[i] != text[j]:
                yield ref[i], text[j]
        elif i and costs[i][j] == costs[i-1][j] + 1:
            i -= 1
            yield ref[i], ""
        else:
            j -= 1
            yield "", text[j]


def summary(values):
    if not values:
        return None
    median, p95 = np.percentile(values, [50, 95])
    return dict(n=len(values), mean=float(np.mean(values)), p50=float(median), p95=float(p95))


def changes(values):
    return dict(delta_ms=summary(values), earlier=sum(v < 0 for v in values),
                same=values.count(0), later=sum(v > 0 for v in values))


def decode(seq, row):
    events = [(t, c) for t, c in enumerate(seq) if c and (t == 0 or c != seq[t - 1])]
    ids = [c for _, c in events]
    need = (events[0][0] + 2) * 40 - row["onset"] if events else None
    return ids, need


def score(rows, predictions, control):
    errors = total = first_correct = 0
    needs, paired, correct = [], [], []
    for r in rows:
        name = r["name"]
        if not len(predictions[name]) == len(control[name]) == len(r["base"]):
            raise ValueError(f"Mismatched number of frames for {name}")
        ids, need = decode(predictions[name], r)
        prior, old = decode(control[name], r)
        labels = r["target"]
        errors += distance(ids, labels)
        total += len(labels)
        first_correct += ids[:1] == labels[:1]
        if need is not None:
            needs.append(need)
            if old is not None:
                paired.append(need - old)
                if ids[:1] == prior[:1] == labels[:1]:
                    correct.append(need - old)
    return dict(n=len(rows), errors=errors, chars=total, cer=errors / total, first_correct=first_correct,
                missing=len(rows) - len(needs), need_ms=summary(needs),
                paired=changes(paired), both_correct=changes(correct))


def score_replays(rows, files):
    records = [json.loads(line) for f in files for line in f.read_text().splitlines()]
    if Counter(rec["name"] for rec in records) != Counter(row["name"] for row in rows):
        raise ValueError("Expected one complete pair per clip")
    by_name = {r["name"]: r for r in rows}
    pairs, correct, ttft, first_changes, text_changes = [], [], [], [], []
    result = dict(n=len(records))
    for rec in records:
        name = rec["name"]
        a, b = (rec[k]["first"] for k in ("original", "early"))
        if rec["onset"] != by_name[name]["onset"]:
            raise ValueError(f"Inconsistent speech start for {name}")
        if (a and a["prefix"]) != (b and b["prefix"]):
            first_changes.append(name)
        if rec["original"]["text"] != rec["early"]["text"]:
            text_changes.append(name)
        if a and b:
            pairs.append(b["need"] - a["need"])
            if a["prefix"][0] == b["prefix"][0] == by_name[name]["ref"][0]:
                correct.append(b["need"] - a["need"])
            if a["ttft"] is not None and b["ttft"] is not None:
                ttft.append(b["ttft"] - a["ttft"])
    for arm in ("original", "early"):
        found = [r[arm]["first"] for r in records if r[arm]["first"]]
        errors = sum(distance(r[arm]["text"], by_name[r["name"]]["ref"]) for r in records)
        wall = [v["ttft"] for v in found if v["ttft"] is not None]
        result[arm] = dict(missing=len(records) - len(found),
                           revised_initial=sum(bool(r[arm]["first"]) and
                                               not r[arm]["text"].startswith(r[arm]["first"]["prefix"][0])
                                               for r in records),
                           first_correct=sum(bool(r[arm]["first"]) and r[arm]["first"]["prefix"][0]
                                             == by_name[r["name"]]["ref"][0] for r in records),
                           cer=errors / sum(len(r["ref"]) for r in rows),
                           ttft_ms=summary(wall),
                           within_50=sum(0 <= t <= 50 for t in wall) if wall else None,
                           call_ms=summary([v["call"] for v in found]))
    return dict(**result, paired_need=changes(pairs), paired_correct_need=changes(correct),
                paired_ttft=changes(ttft),
                need_histogram=dict(Counter(pairs)), prefix_changes=first_changes, text_changes=text_changes)


def score_final(rows, texts, replays):
    expected = {r["name"]: r["ref"] for r in rows}
    errors = sum(distance(texts[name], ref) for name, ref in expected.items())
    chars = sum(map(len, expected.values()))
    differences = [r["name"] for r in replays if r["name"] in expected
                   and texts[r["name"]] != r["original"]["text"]]
    return dict(n=len(rows), chars=chars, errors=errors, cer=errors / chars,
                replay_differences=differences)


def bootstrap(rows, runs, texts):
    """Paired CER changes in percentage points, resampling prompts, not training seeds."""
    groups = sorted({r["group"] for r in rows})
    indices = {g: i for i, g in enumerate(groups)}
    chars = np.zeros(len(groups))
    errors = {name: np.zeros(len(groups)) for name in texts}
    for r in rows:
        i = indices[r["group"]]
        chars[i] += len(r["ref"])
        for name, predictions in texts.items():
            errors[name][i] += distance(predictions[r["name"]], r["ref"])
    arms = {}
    for name, (cfg, _) in runs.items():
        key = (cfg["penalty"], cfg.get("pfr", 0))
        match = (cfg["seed"], cfg["steps"], cfg["order_sha256"])
        arms.setdefault(key, {})[match] = errors[name]
    rng = np.random.default_rng(42)
    samples = rng.integers(len(groups), size=(10_000, len(groups)))
    denominator = chars[samples].sum(1)
    output = {}
    for (penalty, pfr), candidates in arms.items():
        control = arms[0, 0]
        if control.keys() != candidates.keys():
            raise ValueError("Unpaired training runs")
        diffs = [v - (control[m] if penalty or pfr else errors["base"]) for m, v in candidates.items()]
        delta = np.mean(diffs, axis=0)
        draws = 100 * delta[samples].sum(1) / denominator
        label = f"dp={penalty:g},pfr={pfr:g}"
        output[label] = dict(baseline="ctc" if penalty or pfr else "base", groups=len(groups),
                             mean_pp=100 * delta.sum() / chars.sum(),
                             interval_pp=np.percentile(draws, [2.5, 97.5]).tolist())
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    root = p.parse_args().root
    rows = [r for part in ("synthetic", "real")
            for r in json.loads((root / f"{part}.json").read_text()) if r["split"] != "train"]
    groups = {k: [r for r in rows if r["split"] == k] for k in ("valid", "miyabi", "fleurs")}
    runs = {}
    controls = {}
    for cfg in sorted(root.glob("run-*/config.json")):
        config = json.loads(cfg.read_text())
        predictions = json.loads((cfg.parent / "predictions.json").read_text())
        runs[cfg.parent.name] = config, predictions
        if not config["penalty"] and not config.get("pfr"):
            key = (config["seed"], config["steps"], config["order_sha256"])
            if key in controls:
                raise ValueError(f"Duplicate control {cfg.parent}")
            controls[key] = predictions
    base = {r["name"]: r["base"] for r in rows}
    results = {"base": {k: score(rs, base, base) for k, rs in groups.items()}}
    for name, (cfg, pred) in runs.items():
        ctrl = controls[cfg["seed"], cfg["steps"], cfg["order_sha256"]]
        results[name] = {k: score(rs, pred, ctrl) for k, rs in groups.items()}
    replays = {f.name: score_replays(groups["miyabi"], [f]) for f in sorted(root.glob("*-replay.jsonl"))}
    shards = sorted(root.glob("base-fleurs-*.jsonl"))
    if shards:
        replays["base-fleurs"] = score_replays(groups["fleurs"], shards)
    segmented, final_texts = {}, {}
    for f in sorted(root.glob("*-segmented.json")):
        name = f.name.removesuffix("-segmented.json")
        texts = json.loads(f.read_text())
        final_texts[name] = texts
        files = list(root.glob(f"{name}-replay.jsonl"))
        if name == "base":
            files.extend(shards)
        replay_rows = [json.loads(line) for path in files for line in path.read_text().splitlines()]
        segmented[name] = {k: score_final(groups[k], texts, replay_rows) for k in ("miyabi", "fleurs")}
    intervals = {}
    if final_texts:
        intervals = bootstrap(groups["fleurs"], runs, final_texts)
    print(json.dumps(dict(cached=results, live=replays, segmented=segmented, fleurs_bootstrap=intervals),
                     indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
