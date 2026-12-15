"""Compare the first kana delivered by each deadline on the same raw speech."""
import argparse
import csv
import json
from pathlib import Path
import unicodedata

import numpy as np

from fleurs_data import references
from prepare import kana
from qwen_ja_report import cell, phonetic
from qwen_report import character, lines, timing, to_rows
from qwen_stream import finish_time
from score import distance


# Independent probes. The serial preview below omits the competing 144 ms start.
WINDOWS = {128: 200, 144: 200, 224: 300, 320: 400, 416: 500, 544: 600,
           640: 700, 896: 1000, 1280: 1400}
SERIAL = (128, 224, 320, 416, 544, 640, 896, 1280)
DEADLINES = (200, 300, 400, 500, 600, 700, 1000)


def checked(rows, triggers):
    data = {row["name"]: row for row in rows}
    if len(data) != len(rows) or {k: r["trigger"] for k, r in data.items()} != triggers:
        raise ValueError("Incomplete or duplicate panel, or changed VAD trigger")
    return data


def queries(folder, refs, triggers):
    data = checked(list(to_rows(folder, refs).values()), triggers)
    result = {}
    for name, row in data.items():
        for x in row["results"]:
            if "stock_token" in x and x["token"] != x["stock_token"]:
                raise ValueError("Unexpected custom first-token prediction")
            first = character(x["text"])
            result.setdefault(x["wait"], {})[name] = dict(
                token=x["text"], first=first, kana=phonetic(x["text"])[:1] if first else "",
                elapsed=x["wait"] + x["ms"], ms=x["ms"], confidence=x.get("confidence"))
    return result


def hits(items, rows, limit, field="kana"):
    return {name: bool((p := items.get(name)) and p["elapsed"] <= limit and
                       p[field] and p[field] == ref[field]) for name, ref in rows.items()}


def script(c):
    if "ぁ" <= c <= "ゖ":
        return "hiragana"
    if "ァ" <= c <= "ヺ":
        return "katakana"
    if c and unicodedata.name(c, "").startswith("CJK"):
        return "kanji"
    return "other"


def direct_kana(items, rows, limit, written):
    # Sensitivity check: never infer a reading from a kanji in this comparison.
    subset = {k: r for k, r in rows.items() if kana(r["first"]) == r["kana"]}
    n = 0
    for k, r in subset.items():
        v = items.get(k)
        if v and v["elapsed"] <= limit:
            first = kana(v["first"]) if written else v["kana"]
            n += first == r["kana"]
    return dict(n=len(subset), correct=n)


def summary(items, rows, limit, written):
    returned = [p for p in items.values() if p is not None and p["elapsed"] <= limit]
    count = sum(bool(p["kana"]) for p in returned)
    out = dict(limit=limit, returned=len(returned), kana_readable=count,
               kana_correct=sum(hits(items, rows, limit).values()),
               direct=direct_kana(items, rows, limit, written),
               timing=timing([p["elapsed"] for p in items.values() if p]))
    if written:
        valid = {k: p for k, p in items.items() if p and p["first"] and p["elapsed"] <= limit}
        correct = hits(items, rows, limit, "first")
        out["scripts"] = {}
        for group in ("hiragana", "katakana", "kanji", "other"):
            part = [k for k, r in rows.items() if script(r["first"]) == group]
            out["scripts"][group] = dict(n=len(part), correct=sum(correct[k] for k in part))
        out.update(readable=len(valid), correct=sum(correct.values()))
        if all(v["confidence"] is not None for v in items.values() if v):
            precise = {k: p for k, p in valid.items() if p["confidence"] >= .9}
            out.update(shown_90=len(precise), text_90=sum(hits(precise, rows, limit, "first").values()),
                       kana_90=sum(hits(precise, rows, limit).values()))
    return out


def paired(rows, left, right):
    """Paired percentage-point change, sampling original sentences, not recordings."""
    groups = {v: i for i, v in enumerate(sorted({r["text"] for r in rows.values()}))}
    counts = np.zeros((len(groups), 2))
    for name, r in rows.items():
        counts[groups[r["text"]]] += (int(left[name])-int(right[name]), 1)
    draw = np.random.default_rng(42).integers(len(groups), size=(10000, len(groups)))
    diff, size = counts[draw].sum(1).T
    return dict(pp=100 * (sum(left.values()) - sum(right.values())) / len(rows),
                ci95=np.percentile(100 * diff / size, [2.5, 97.5]).tolist())


def serial(arms, rows, final):
    """Play snapshots in wall-clock order. No reference text controls a release."""
    series = {}
    for name in rows:
        events, busy = [], 0.
        for wait in SERIAL:
            value = arms[wait][name]
            busy = finish_time(busy, wait, value["ms"])
            events.append(dict(value, elapsed=busy))
        series[name] = events
    report = {}
    for i, wait in enumerate(SERIAL):
        cutoff = WINDOWS[wait]
        displayed = {k: next((v for v in items if v["first"] and v["confidence"] >= .9
                              and v["elapsed"] <= cutoff), None) for k, items in series.items()}
        metrics = summary(displayed, rows, cutoff, True)
        for field in ("first", "kana"):
            stable = revised = 0
            for k, values in series.items():
                early = values[i]
                if not early[field] or early["elapsed"] > cutoff:
                    continue
                later = [v[field] for v in values[i+1:]] + [final[k][field]]
                if any(v != early[field] for v in later):
                    revised += 1
                elif early[field] == rows[k][field]:
                    stable += 1
            metrics[field + "_stable_correct"] = stable
            metrics[field + "_revised"] = revised
        report[wait] = metrics
    return report


def kana_transcripts(predictions, refs):
    total = sum(len(refs[k]["reading"]) for k in predictions)
    errors = sum(distance(refs[k]["reading"], v) for k, v in predictions.items())
    return dict(n=len(predictions), errors=errors, chars=total, accuracy=100 * (1 - errors/total))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("japanese", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    refs = references(args.data)
    rows = {r["name"].removeprefix("fleurs-"): dict(text=r["text"], first=character(r["text"]),
            reading=r["kana"], kana=r["kana"][0]) for r in json.loads((args.japanese / "clips.json").read_text())
            if r["panel"] == "fleurs"}
    triggers = {r["name"]: r["trigger"] for r in json.loads((args.vad / "dev-vad.json").read_text())}
    if len(refs) != 266 or {k: r["text"] for k, r in rows.items()} != refs or set(triggers) != set(refs):
        raise ValueError("FLEURS Japanese dev mismatch")
    qwen = queries(args.japanese / "marks-42-prefix", refs, triggers)
    extra = queries(args.out / "marks-extra", refs, triggers)
    if set(qwen) & set(extra):
        raise ValueError("Duplicate snapshot")
    qwen.update(extra)
    before = queries(args.vad / "small-tuned", refs, triggers)
    before.update(queries(args.out / "previous-adapter", refs, triggers))
    final = {}
    for v in lines(args.japanese / "marks-42-fleurs.jsonl"):
        final[v["name"].removeprefix("fleurs-")] = dict(
            first=character(v["text"]), kana=phonetic(v["text"])[:1])
    report = dict(qwen={w: summary(qwen[w], rows, limit, True) for w, limit in WINDOWS.items()},
                  previous={w: summary(items, rows, WINDOWS.get(w, 200), True) for w, items in before.items()},
                  serial=serial(qwen, rows, final), kikimimi={}, paired={}, stream={}, combined={})
    for seed in (42, 73, 2026):
        preview = queries(args.out / f"preview-{seed}", refs, triggers)
        report["combined"][seed] = {w: summary(preview[w], rows, 200, True) for w in (128, 144)}
        for w in (128, 144):
            for field in ("first", "kana"):
                report["combined"][seed][w][field + "_delta"] = paired(
                    rows, hits(preview[w], rows, 200, field), hits(qwen[w], rows, 200, field))
    stream = {r["name"]: phonetic(r["events"][-1]["text"]) for r in lines(args.japanese / "marks-42-stream.jsonl")}
    if len(stream) != 8:
        raise ValueError("Expected eight streaming clips")
    report["stream"]["qwen"] = kana_transcripts(stream, rows)
    runs = [f"{arm}-{seed}" for arm in ("ctc", "real100", "real50") for seed in (42, 73, 2026)]
    runs.extend(["real100-42-continuous", "real100-42-shifted"])
    kiki = {}
    for run in runs:
        records = checked(lines(args.out / f"{run}.jsonl"), triggers)
        items = {k: dict(kana=r["first"]["char"], elapsed=max(0., r["first"]["elapsed"])) if r["first"]
                 else None for k, r in records.items()}
        kiki[run] = items
        metrics = {limit: summary(items, rows, limit, False) for limit in DEADLINES}
        metrics["pre_trigger"] = sum(bool(v["first"] and v["first"]["elapsed"] < 0) for v in records.values())
        metrics["unanswered_1s"] = len(rows) - metrics[1000]["returned"]
        report["kikimimi"][run] = metrics
        if run.endswith("-42"):
            matches = {k: v["text"] for k, v in records.items() if "text" in v}
            if set(matches) != set(stream):
                raise ValueError("Streaming subset changed")
            report["stream"][run] = kana_transcripts(matches, rows)
        if run.startswith("real100-42"):
            report["paired"][run] = {
                w: paired(rows, hits(qwen[w], rows, WINDOWS[w]), hits(items, rows, WINDOWS[w]))
                for w in (128, 224, 320, 416)}
    with (args.out / "first-kana.csv").open("w", newline="", encoding="utf-8-sig") as f:
        out = csv.writer(f)
        out.writerow(["録音", "検出位置ms", "参照原文", "先頭かな", "期限ms", "Qwenの追加待ちms",
                      "Qwen先頭トークン", "Qwen読み", "検出後ms", "期限内の表記正解", "期限内のかな正解",
                      "kikimimi実声100の先頭かな", "検出後ms", "期限内のかな正解"])
        control = kiki["real100-42"]
        for w, limit in WINDOWS.items():
            if limit > max(DEADLINES):
                continue  # the CTC first-emission trial stops at one second
            text = hits(qwen[w], rows, limit, "first")
            kana = hits(qwen[w], rows, limit)
            old = hits(control, rows, limit)
            for name, ref in rows.items():
                now, prior = qwen[w][name], control[name] or {}
                out.writerow([name, triggers[name]/16, cell(ref["text"]), ref["kana"], limit, w,
                              cell(now["token"]), now["kana"], now["elapsed"], int(text[name]), int(kana[name]),
                              prior.get("kana", ""), prior.get("elapsed", ""), int(old[name])])
    (args.out / "comparison.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
