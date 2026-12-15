"""Compare complete and incremental ASR hypotheses at the fixed 1.4 s cutoff."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path

import numpy as np

from asr_numbers import quantities
from qwen17_deadline import at_deadline
from qwen17_preempt import displayed
from qwen17_score import dev, score
from qwen_report import lines
from score import distance


def ending(text):
    return "".join(c for c in quantities(text)[0] if c.isalnum())[-3:]


def errors(ref, hyp):
    return distance(quantities(ref)[0], quantities(hyp)[0])


def quality(refs, rows, key, baseline):
    predictions = {r["name"]: r[key] for r in rows}
    result = score(refs, predictions)
    result["ending"] = sum(ending(ref) == ending(predictions[n]) for n, ref in refs.items())
    result["empty"] = sum(not text for text in predictions.values())
    # Keep all readings of the same original sentence together in each draw.
    groups = {s: i for i, s in enumerate(sorted(set(refs.values())))}
    counts = np.zeros((len(groups), 2))
    delta = []
    for n, ref in refs.items():
        delta.append(errors(ref, baseline[n]) - errors(ref, predictions[n]))
        counts[groups[ref]] += len(quantities(ref)[0]), delta[-1]
    rng = np.random.default_rng(42)
    draw = rng.integers(len(groups), size=(10000, len(groups)))
    total, saved = counts[draw].sum(axis=1).T
    result.update(improved=sum(d > 0 for d in delta), worse=sum(d < 0 for d in delta),
                  gain=100*sum(delta)/result["canonical_chars"],
                  gain_ci=np.percentile(100*saved/total, [2.5, 97.5]).tolist())
    return result


def elapsed(row):
    return row["start"] + row["result"]["ms"] - row["voice"]


def stats(values):
    return dict(zip(("p50", "p95", "max"), np.percentile(values, [50, 95, 100]).tolist()))


def validate(names, rows, first):
    if names != [r["name"] for r in rows]:
        raise ValueError("Panel mismatch")
    for row, old in zip(rows, first, strict=True):
        if row["voice"] != old["voice"] or row["deadline"] != row["voice"] + 1400:
            raise ValueError("Deadline changed")
        if not row["voice"] <= row["request"] <= row["start"]:
            raise ValueError("Invalid schedule")
        used = row["result"]["ended"] and row["start"] + row["result"]["ms"] <= row["deadline"]
        if used != row["used"] or row["text"] != (row["result"]["text"] if used else row["fallback"]):
            raise ValueError("Complete output disagrees with deadline")
        if "shown" in row:
            progress = row["progress"]
            ms = [0., *(t for t, _ in progress), row["result"]["ms"]]
            if ms != sorted(ms):
                raise ValueError("Nonmonotonic partial timing")
            source, shown = displayed(row, row["result"], progress, row["interrupted"], row["deadline"])
            if (row["source"], row["shown"]) != (source, shown):
                raise ValueError("Displayed text disagrees with deadline")


def margin_score(refs, rows, margin):
    """Allow for an assumed delivery cost. Only replay if fallback is already available."""
    done, incremental = {}, {}
    n = 0
    for row in rows:
        deadline = row["deadline"]-margin
        if row["start"] > deadline:
            # The worker can still be occupied at the cutoff. Check that no
            # fallback became available in the time we are subtracting.
            if "trace" not in row or any(
                    e["status"] in ("normal", "early") and deadline < e["finish"] <= row["deadline"]
                    for e in row["trace"]):
                return None
        used, done[row["name"]] = at_deadline(row, row["result"], deadline)
        _, incremental[row["name"]] = displayed(row, row["result"], row["progress"],
                                                row["interrupted"], deadline)
        n += used
    return dict(on_time=n, complete=score(refs, done)["canonical"],
                incremental=score(refs, incremental)["canonical"])


def report(refs, runs):
    first = next(iter(runs.values()))
    baseline = {r["name"]: r["text"] for r in first}
    output = {}
    for name, rows in runs.items():
        validate(list(refs), rows, first)
        wait = [r["start"]-r["request"] for r in rows]
        entry = dict(n=len(rows), on_time=sum(r["used"] for r in rows),
                     waiting=sum(w > 0 for w in wait), wait_ms=stats(wait),
                     total_wait_ms=sum(wait), correction_ms=stats([r["result"]["ms"] for r in rows]),
                     latency_ms=stats([elapsed(r) for r in rows]),
                     complete=quality(refs, rows, "text", baseline))
        if rows is first:
            entry["periodic"] = quality(refs, rows, "control", baseline)
        if "shown" in rows[0]:
            entry["incremental"] = quality(refs, rows, "shown", baseline)
            entry["sources"] = {k: sum(r["source"] == k for r in rows)
                                for k in ("correction", "partial", "interrupted", "fallback")}
            entry["delivery_margin_ms"] = {m: margin_score(refs, rows, m) for m in (20, 50, 100)}
        if "proposed" in rows[0]["result"]:
            entry["lookahead"] = {k: sum(r["result"][k] for r in rows) for k in ("hits", "proposed")}
        if "trace" in rows[0]:
            trace = [event for row in rows for event in row["trace"]]
            entry["trace"] = Counter(e["status"] for e in trace)
            entry["resumed_clips"] = sum(any(e["voice"] is not None for e in r["trace"]) for r in rows)
            entry["cancelled_ms"] = sum(e["finish"]-e["start"] for e in trace if e["status"] == "cancelled")
            entry["reused"] = sum("reused" in r for r in rows)
        output[name] = entry
    return output


def export(path, refs, runs):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        cols = ["先行待ちms", "補正完了ms", "期限内完了", "完了分のみ", "編集距離",
                "逐次表示の出所", "1.4秒時点の表示", "表示の編集距離", "語尾3文字一致"]
        out.writerow(["録音", "原文", "2秒更新のみ"] + [f"{k} {c}" for k in runs for c in cols])
        for i, (name, ref) in enumerate(refs.items()):
            values = [name, ref, next(iter(runs.values()))[i]["control"]]
            for rows in runs.values():
                r = rows[i]
                shown = r.get("shown", r["text"])
                values.extend([round(r["start"]-r["request"], 2), round(elapsed(r), 2),
                               int(r["used"]), r["text"], errors(ref, r["text"]),
                               r.get("source", "correction" if r["used"] else "fallback"), shown,
                               errors(ref, shown), int(ending(ref) == ending(shown))])
            out.writerow(values)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("runs", nargs="+", type=Path, help="Original correction run first")
    a = p.parse_args()
    refs = dev(a.data, 100)
    runs = {path.stem: lines(path) for path in a.runs}
    if len(runs) != len(a.runs) or len(refs) != 100:
        p.error("Need unique run labels and the original 100 recordings")
    summary = report(refs, runs)
    with a.output.with_suffix(".json").open("x") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    export(a.output.with_suffix(".csv"), refs, runs)


if __name__ == "__main__":
    main()
