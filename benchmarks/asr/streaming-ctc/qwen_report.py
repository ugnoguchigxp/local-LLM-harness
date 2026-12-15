"""Score first-character timing, held-out text and revisions independently."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np

from accuracy_report import normalize
from fleurs_data import references
from qwen_adapter import leading
from score import distance


def timing(values):
    if not values:
        return None
    p50, p95 = np.percentile(values, [50, 95])
    return dict(n=len(values), p50=float(p50), p95=float(p95))


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def character(text):
    return leading(text)[:1]


def to_rows(folder, refs):
    items = lines(folder / "first.jsonl")
    if len(items) != len(refs) or set(r["name"] for r in items) != set(refs):
        raise ValueError("Check panel coverage and duplicates")
    expected = json.loads((folder / "config.json").read_text())["wait"]
    for r in items:
        if [s["wait"] for s in r["results"]] != expected:
            raise ValueError("Missing VAD or first-token result")
    return {r["name"]: r for r in items}


def compare(rows, refs, final):
    """Hold the trigger fixed for each file. Each wait is an independent start."""
    series = {}
    for key, row in rows.items():
        ref = character(refs[key])
        stable = character(final[key]) == ref
        for v in sorted(row["results"], key=lambda x: x["wait"], reverse=True):
            got = character(v["text"])
            correct = ref == got and bool(got)
            stable = stable and correct
            series.setdefault(v["wait"], []).append(dict(
                name=key, first=got, ref=ref, correct=correct, stable=stable,
                elapsed=v["wait"] + v["ms"], **v))
    return {wait: series[wait] for wait in sorted(series)}


def metrics(items):
    stock = [i for i in items if "stock_token" in i]
    return dict(n=len(items), processing=timing([i["ms"] for i in items]),
                after_trigger=timing([i["elapsed"] for i in items]),
                readable=sum(bool(i["first"]) for i in items),
                correct=sum(i["correct"] for i in items), stable=sum(i["stable"] for i in items),
                cutoff={offset: dict(arrived=sum(i["elapsed"]+offset <= 200 for i in items),
                                     readable=sum(i["elapsed"]+offset <= 200 and bool(i["first"]) for i in items),
                                     correct=sum(i["elapsed"]+offset <= 200 and i["correct"] for i in items),
                                     stable=sum(i["elapsed"]+offset <= 200 and i["stable"] for i in items))
                        for offset in (0, 32, 64, 96, 128)},
                threshold={q: dict(accepted=sum(i["confidence"] >= q and bool(i["first"]) for i in items),
                                   correct=sum(i["confidence"] >= q and i["correct"] for i in items))
                           for q in (.90, .99)},
                stock_ms=timing([i["stock_ms"] for i in stock]),
                reduction=timing([i["stock_ms"] - i["ms"] for i in stock]),
                mismatches=sum(i["token"] != i["stock_token"] for i in stock))


def gated_preview(groups, refs=None):
    """Simulate two sequential queries. Never use references to decide when to emit."""
    shown = []
    for a, b in zip(groups[320], groups[640], strict=True):
        if a["name"] != b["name"]:
            raise ValueError("Mismatched replay order")
        for v in (a, b):
            if v["first"] and v["confidence"] >= .9:
                finish = a["elapsed"] if v is a else max(a["elapsed"], b["wait"]) + b["ms"]
                shown.append((v, finish))
                break
    interval = None
    if refs:
        # Sample texts rather than treating recordings of the same sentence as independent.
        by_text = dict.fromkeys(refs.values(), 0)
        index = {t: i for i, t in enumerate(sorted(by_text))}
        counts = np.zeros((len(index), 2))
        for v, _ in shown:
            counts[index[refs[v["name"]]]] += (v["correct"], 1)
        sample = np.random.default_rng(42).integers(len(index), size=(10000, len(index)))
        correct, total = counts[sample].sum(1).T
        if total.any():
            interval = np.percentile(100 * correct[total > 0] / total[total > 0], [2.5, 97.5]).tolist()
    return dict(shown=len(shown), withheld=len(groups[320]) - len(shown), precision_95_pct=interval,
                first_pass=sum(v["wait"] == 320 for v, _ in shown),
                correct=sum(v["correct"] for v, _ in shown),
                stable=sum(v["stable"] for v, _ in shown),
                trigger_to_display=timing([t for _, t in shown]))


def replay_metrics(rows, refs, final):
    chars = errors = offline = 0
    details = []
    for row in rows:
        name = row["name"]
        text = row["events"][-1]["text"]
        ref = normalize(refs[name])
        chars += len(ref)
        errors += distance(ref, normalize(text))
        offline += distance(ref, normalize(final[name]))
        details.append(dict(name=name, reference=refs[name], stream=text, offline=final[name],
                            after_eof=row["after_eof"]))
    return dict(clips=len(rows), chars=chars, errors=errors, offline_errors=offline,
                accuracy=100 * (1 - errors / chars), offline_accuracy=100 * (1 - offline / chars),
                capped=sum(not p["ended"] for row in rows for p in row["events"]),
                after_eof=timing([row["after_eof"] for row in rows]),
                within_200=sum(row["after_eof"] <= 200 for row in rows),
                partial_first=timing([row["events"][0]["first_ms"] for row in rows
                                       if row["events"][0]["first_ms"] is not None]), items=details)


def verification(rows, stream, refs, final):
    if [r["name"] for r in rows] != [r["name"] for r in stream]:
        raise ValueError("Draft evaluation requires the same clips in the same order")
    report = {}
    for mode in ("serial", "verify", "full"):
        changes = sum(distance(normalize(refs[r["name"]]), normalize(r[mode]["text"])) for r in rows)
        size = sum(len(normalize(refs[r["name"]])) for r in rows)
        report[mode] = dict(processing=timing([r[mode]["ms"] for r in rows]),
                            within_200=sum(r[mode]["ms"] <= 200 for r in rows),
                            errors=changes, accuracy=100 * (1 - changes / size),
                            same_as_serial=sum(r["serial"]["text"] == r[mode]["text"] for r in rows),
                            same_as_offline=sum(final[r["name"]] == r[mode]["text"] for r in rows),
                            accepted=sum(r[mode]["accepted"] for r in rows),
                            capped=sum(not r[mode]["ended"] for r in rows))
    return report


def miyabi_metrics(rows, kana_refs):
    from prepare import kana, reading

    if len({r["name"] for r in rows}) != 32 or len(rows) != 32:
        raise ValueError("Incomplete Miyabi panel")
    kana_hits = [r for r in rows if r["readable"] and
                 kana(reading(r["text"]))[:1] == kana_refs["miyabi-" + r["name"]][:1]]
    return dict(ttft=timing([r["ttft"] for r in rows if r["readable"]]),
                within_200=sum(r["ttft"] <= 200 and r["readable"] for r in rows),
                kana_200=sum(r["ttft"] <= 200 for r in kana_hits),
                correct=sum(r["correct"] for r in rows),
                correct_200=sum(r["ttft"] <= 200 and r["correct"] for r in rows))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("root", type=Path)
    args = p.parse_args()
    refs = references(args.data)
    final = {r["name"].removeprefix("fleurs-"): r["text"] for r in lines(args.data / "qwen-rocm.jsonl")}
    report = {"clips": len(refs), "first_final": sum(character(final[k]) == character(t) for k, t in refs.items())}
    if set(final) != set(refs):
        raise ValueError("Unmatched final reference set")
    with (args.root / "prefix.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["モデル", "録音", "検出後待ちms", "初文字の正解", "最初のトークン",
                      "推論ms", "検出からの合計ms", "正解", "後続の観測と確定文でも正解"])
        for model in ("small", "big"):
            rows = to_rows(args.root / f"{model}-dev", refs)
            if model == "big":
                extra = to_rows(args.root / "big-extra", refs)
                for k, row in rows.items():
                    if row["trigger"] != extra[k]["trigger"]:
                        raise ValueError("Changed VAD trigger")
                    row["results"].extend(extra[k]["results"])
            groups = compare(rows, refs, final)
            report[model] = {k: metrics(group) for k, group in groups.items()}
            report[model + "_gate"] = gated_preview(groups, refs)
            for wait, group in groups.items():
                for v in group:
                    token = v["text"]
                    if token.lstrip().startswith(("=", "-", "+", "@")):
                        token = "'" + token
                    out.writerow(["0.6B" if model == "small" else "1.7B", v["name"], wait,
                                  v["ref"], token, v["ms"], v["elapsed"], v["correct"], v["stable"]])
    stream = lines(args.root / "stream-big.jsonl")
    report["stream"] = replay_metrics(stream, refs, final)
    report["eof"] = verification(lines(args.root / "verify.jsonl"), stream, refs, final)
    small = lines(args.root / "stream-small.jsonl")
    verified = lines(args.root / "stream-big-verified.jsonl")
    for other in (small, verified):
        if len(stream) != 8 or [r["name"] for r in stream] != [r["name"] for r in other]:
            raise ValueError("Different streaming panels")
    report["stream_verified"] = replay_metrics(verified, refs, final)
    report["verified_same"] = sum(a["events"][-1]["text"] == b["events"][-1]["text"]
                                  for a, b in zip(stream, verified, strict=True))
    report["stream_small"] = replay_metrics(small, refs, final)
    report["eof_small"] = verification(lines(args.root / "verify-small.jsonl"), small, refs, final)
    kana_refs = {r["name"]: r["ref"] for r in json.loads((args.data / "windows.json").read_text())
                 if r["panel"] == "miyabi"}
    for model, prefix, n in (("small", "", 2292), ("big", "big-", 500)):
        report[model + "_paced"] = miyabi_metrics(lines(args.root / f"miyabi-{model}.jsonl"), kana_refs)
        tuned = to_rows(args.root / (model + "-tuned"), refs)
        group, = compare(tuned, refs, final).values()
        report[model + "_tuned"] = metrics(group)
        for size in (100, n):
            info = json.loads((args.root / f"{prefix}tuning-{size}.json").read_text())
            for row in info["runs"]:
                tokens = row.pop("dev_tokens")
                if size == n and row["seed"] == 42:
                    row["cpu_gpu_differences"] = sum(v["token"] != t for v, t in zip(group, tokens, strict=True))
            report[f"{model}_adapter_{size}"] = info
    (args.root / "qwen200.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
