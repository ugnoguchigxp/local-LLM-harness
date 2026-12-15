"""Report every recording, including empty and late outputs, on the same dev panel."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import numpy as np

from accuracy_report import normalize
from asr_numbers import quantities
from fleurs_data import references
from qwen_report import character, lines, timing
from score import distance


def score(refs, predictions):
    if refs.keys() != predictions.keys():
        raise ValueError("Missing predictions")
    counts = dict(chars=0, errors=0, canonical_chars=0, canonical_errors=0,
                  numbers=0, matched=0, extra=0, exact=0)
    for name, ref in refs.items():
        hyp = predictions[name]
        a, b = normalize(ref), normalize(hyp)
        x, m = quantities(ref)
        y, n = quantities(hyp)
        counts["chars"] += len(a)
        counts["errors"] += distance(a, b)
        counts["canonical_chars"] += len(x)
        counts["canonical_errors"] += distance(x, y)
        counts["numbers"] += bool(m)
        counts["matched"] += bool(m) and m == n
        counts["extra"] += not m and bool(n)
        counts["exact"] += x == y
    return dict(**counts, raw=100*(1-counts["errors"]/counts["chars"]),
                canonical=100*(1-counts["canonical_errors"]/counts["canonical_chars"]))


def paired_delta(refs, before, after):
    """Resample original sentences, keeping repeated readings paired."""
    names = list(refs)
    if any([r["name"] for r in run] != names for run in (before, after)):
        raise ValueError("Panel mismatch")
    groups = {s: i for i, s in enumerate(sorted(set(refs.values())))}
    counts = np.zeros((len(groups), 3))
    for name, a, b in zip(names, before, after, strict=True):
        target = quantities(refs[name])[0]
        x, y = (quantities(row["events"][-1]["text"])[0] for row in (a, b))
        counts[groups[refs[name]]] += (len(target), distance(target, x)-distance(target, y),
                                       a["after_eof"]-b["after_eof"])
    rng = np.random.default_rng(42)
    draw = rng.integers(len(groups), size=(10000, len(groups)))
    total, saved, _ = counts[draw].sum(axis=1).T
    return dict(points=100*counts[:, 1].sum()/counts[:, 0].sum(),
                interval=np.percentile(100*saved/total, [2.5, 97.5]).tolist(),
                median_saved_ms=float(np.median([a["after_eof"]-b["after_eof"]
                                                 for a, b in zip(before, after, strict=True)])))


def lcp(a, b):
    i = 0
    for left, right in zip(a, b):
        if left != right:
            break
        i += 1
    return i


def stream(refs, rows, control=False):
    times, compute, queue, updates = [], [], [], []
    text, changes, regenerated = {}, [], []
    work = seconds = skipped = capped = aborted = overloaded = 0
    for row in rows:
        final = row["control"] if control else row["events"][-1]
        events = [*row["events"][:-1], final]
        text[row["name"]] = final["text"]
        latency = (final if control else row)["after_eof"]
        times.append(latency)
        compute.append(final["ms"])
        queue.append(latency-final["ms"])
        # Use identical lead-in probes when comparing variants in the new harness.
        total = sum(s["ms"] for s in row.get("early", [row.get("preview")]))
        total += sum(e["ms"] for e in events)
        duration = row["events"][-1]["available"]
        work += total
        seconds += duration
        overloaded += total >= duration
        skipped += row.get("skipped", 0)
        aborted += sum("aborted_tokens" in s for s in events)
        capped += sum(not s["ended"] and "aborted_tokens" not in s for s in events)
        updates.extend(e["ms"] for e in events[:-1])
        captions = [normalize(e["text"]) for e in events]
        changes.append(sum(len(x) - lcp(x, y) for x, y in zip(captions, captions[1:])))
        regenerated.append(final["tokens"] - final["accepted"] - final["fixed"])
    return dict(**score(refs, text), eof=timing(times), within=sum(t <= 200 for t in times),
                compute=timing(compute), queued=timing(queue), delayed=sum(t > .001 for t in queue),
                updates=timing(updates), retracted=sum(changes), regenerated=sum(regenerated),
                skipped=skipped, capped=capped, aborted=aborted, rtf=work/seconds, overloaded=overloaded)


def firsts(row):
    clock = 0
    for item in row["early"]:
        clock = max(clock, item["wait"]) + item["ms"]
        yield clock, character(item["text"]), item


def kana_hits(refs, rows):
    # Diagnostic only. Short isolated kanji can have multiple readings.
    from prepare import kana, reading
    total = 0
    for row in rows:
        elapsed, c, probe = next(firsts(row))
        if elapsed <= 200 and c:
            guess = kana(reading(probe["text"]))[:1]
            total += bool(guess) and guess == kana(reading(refs[row["name"]]))[:1]
    return total


def shown(row, policy, threshold):
    _, a, b = firsts(row)
    if policy == "agreement":
        if a[1] and a[1] == b[1]:
            return b[:2]
    else:
        for t, label, item in (a, b):
            if label and item[policy] >= threshold:
                return t, label
    return None


def gated(refs, rows, policy, threshold=.9):
    times, stable = [], []
    correct = early = hits = withdrawn = 0
    for row in rows:
        ref = character(refs[row["name"]])
        result = shown(row, policy, threshold)
        if result:
            t, c = result
            times.append(t)
            correct += c == ref
            early += t <= 800
            hits += t <= 800 and c == ref
        if "events" not in row:
            continue
        history = ([result] if result else []) + [
            (e["finish"], character(e["text"])) for e in row["events"]]
        if result:
            withdrawn += any(c != result[1] for _, c in history[1:])
        start = None
        for time, c in reversed(history):
            if c != ref:
                break
            start = time
        if start is not None:
            stable.append(start)
    return dict(shown=len(times), correct=correct, shown800=early, correct800=hits,
                shown_ms=timing(times), stable=timing(stable), withdrawn=withdrawn)


def coverage(refs, rows, policy, n):
    """Diagnostic operating point only. Do not tune a live threshold on dev."""
    maxima = [max((item[policy] if c else 0) for _, c, item in list(firsts(row))[1:])
              for row in rows]
    threshold = sorted(maxima, reverse=True)[n-1]
    return dict(threshold=threshold, **gated(refs, rows, policy, threshold))


def reuse_body(rows, shared):
    if [r["name"] for r in rows] != [r["name"] for r in shared]:
        raise ValueError("Shared replay does not match preview panel")
    combined = []
    for source, probe in zip(shared, rows, strict=True):
        if "events" in probe or "events" not in source:
            raise ValueError("Only attach an existing stream to preview-only runs")
        if any(a["token"] != b["token"] for a, b in
               zip(source["early"][1:], probe["early"][1:], strict=True)):
            raise ValueError("Later probes changed. Verify backbone identity")
        if list(firsts(probe))[-1][0] > source["events"][0]["available"]:
            raise ValueError("Probe would have delayed the first update")
        combined.append(dict(probe, events=source["events"], after_eof=source["after_eof"],
                             skipped=source["skipped"]))
    return combined


def report(refs, rows):
    if list(refs) != [r["name"] for r in rows]:
        raise ValueError("Unexpected selection, count or order")
    out = dict(n=len(refs), sentences=len(set(refs.values())))
    if "event" in rows[0]:
        out["window"] = dict(
            **score(refs, {r["name"]: r["event"]["text"] for r in rows}),
            eof=timing([r["after_eof"] for r in rows]),
            within=sum(r["after_eof"] <= 200 for r in rows),
            prefill={m: timing([r["prefill"][m] for r in rows]) for m in rows[0]["prefill"]},
            certified=sum(r["proof"]["exact"] for r in rows),
            reused=sum(bool(r["reused"]) for r in rows))
    if "peak" in rows[0]:
        for key in ("peak", "raw"):
            out[key] = score(refs, {r["name"]: r[key] for r in rows})
    if "events" in rows[0]:
        out["stream"] = stream(refs, rows)
    if rows[0].get("control"):
        out["s0"] = stream(refs, rows, True)
        out["certified"] = sum(r["proof"]["exact"] for r in rows)
        out["changed"] = sum(r["control"]["text"] != r["events"][-1]["text"] for r in rows)
        windows = [w for r in rows for w in r["windows"]]
        equal = [w for w in windows if w["mel"] == 0]
        out["reuse"] = dict(total=len(windows), same_mel=len(equal),
                            same_encoded=sum(w["encoded"] <= 1e-6 for w in equal),
                            max_delta=max((w["encoded"] for w in equal), default=None))
    if rows[0].get("early"):
        early = [next(firsts(r)) for r in rows]
        good = [(t, c == character(refs[n])) for (t, c, _), n in zip(early, refs) if c]
        out["preview"] = dict(readable=len(good), ms=timing([t for t, _ in good]),
                              all_ms=timing([t for t, _, _ in early]),
                              correct=sum(h for _, h in good),
                              within=sum(t <= 200 for t, _ in good),
                              correct200=sum(t <= 200 and h for t, h in good))
        for rule in ("confidence", "agreement"):
            out[rule] = gated(refs, rows, rule)
        if "emit" in early[0][2]:
            out["emit"] = gated(refs, rows, "emit", .5)
        if len(rows) == 100:
            for rule in ("confidence", "emit"):
                if rule in out:
                    out[rule+"_coverage"] = {n: coverage(refs, rows, rule, n) for n in (83, 85)}
    return out


def dev(data, limit):
    refs = references(data)
    return {n: refs[n] for n in sorted(refs, key=lambda n: hashlib.sha256(n.encode()).digest())[:limit]}


def export_pairs(path, refs, runs):
    """One row per recording. No transcription or timing is inferred from the reference."""
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        headers = ["末尾ms", "正解文字数", "編集距離", "文字精度%", "初文字", "初文字ms",
                   "200ms内正解", "確定文"]
        out.writerow(["録音", "原文"] + [f"{name} {title}" for name in runs for title in headers])
        for i, (key, ref) in enumerate(refs.items()):
            data = [key, ref]
            for rows in runs.values():
                row = rows[i]
                if key != row["name"]:
                    raise ValueError("CSV panel mismatch")
                last = row["event"] if "event" in row else row["events"][-1]
                s = score({key: ref}, {key: last["text"]})
                probe = ["", "", ""]
                if "early" in row:
                    t, c, _ = next(firsts(row))
                    probe = [c, round(t, 3), int(t <= 200 and bool(c) and c == character(ref))]
                data.extend([round(row["after_eof"], 3), s["canonical_chars"], s["canonical_errors"],
                             round(s["canonical"], 3), *probe, last["text"]])
            out.writerow(data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("results", type=Path, nargs="+")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--shared-body", type=Path, help="Full replay with exactly the same body weights")
    p.add_argument("--kana", action="store_true")
    p.add_argument("--csv", type=Path, help="Side-by-side CSV for runs with final transcripts")
    args = p.parse_args()
    panel = dev(args.data, args.limit)
    runs = {}
    previous = None
    for path in args.results:
        rows = lines(path)
        if args.shared_body:
            rows = reuse_body(rows, lines(args.shared_body))
        if args.csv:
            if path.stem in runs or not ("event" in rows[0] or "events" in rows[0]):
                raise ValueError("CSV requires unique names and full results")
            runs[path.stem] = rows
        metrics = report(panel, rows)
        if args.kana and "preview" in metrics:
            metrics["preview"]["kana200"] = kana_hits(panel, rows)
        if args.shared_body:
            metrics["shared_body"] = args.shared_body.name
        if "events" in rows[0]:
            if previous:
                metrics["delta"] = paired_delta(panel, previous, rows)
            previous = rows
        print(path.name, json.dumps(metrics, ensure_ascii=False))
    if args.csv:
        export_pairs(args.csv, panel, runs)
