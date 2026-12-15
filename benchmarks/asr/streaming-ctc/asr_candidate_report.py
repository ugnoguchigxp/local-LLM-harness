"""Single-recognizer selection on Japanese dev. Keep probe and final CER separate."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

from accuracy_report import digit_score, normalize, written_score
from asr_numbers import number_status, quantities
from compare_asr_bases import checked, hits, paired, queries, summary
from fleurs_data import references
from punctuate import format_counts
from qwen_ja_report import cell, full
from qwen_report import character, lines, replay_metrics, timing
from score import distance


def fits_api(samples):
    return samples <= 12 * 16000


def read_final(path, lengths):
    dataset = lines(path)
    result = {r["name"].removeprefix("fleurs-"): r for r in dataset}
    if set(lengths) != set(result) or len(result) != len(dataset):
        raise ValueError(f"Final transcripts do not match dev in {path}")
    for name, r in result.items():
        if round(r["seconds"] * 16000) != lengths[name]:
            raise ValueError(f"Different recording duration for {name}")
    return {name: r["text"] for name, r in result.items()}


def probes(root, vad, japanese, rows, triggers):
    refs = {k: r["text"] for k, r in rows.items()}
    sources = {
        "small_marks": (japanese / "marks-42-prefix", {128: 200, 320: 400}),
        "small_extra": (root / "marks-extra", {144: 200, 224: 300}),
        "big": (root / "big-probe", {80: 200, 176: 300, 272: 400, 368: 500}),
        "big_later": (vad / "big-dev", {320: 500, 640: 800}),
        "small_tuned": (root / "timed-small128-d28", {128: 200}),
        "big_tuned": (root / "timed-big80-d28", {80: 200}),
        "big_d20": (root / "timed-big128-d20", {128: 200}),
        "big_d24": (root / "timed-big128-d24", {128: 200}),
        "granite": (root / "granite", {96: 200, 128: 200, 224: 300, 320: 400}),
    }
    table, predictions = {}, {}
    for key, (folder, windows) in sources.items():
        values = queries(folder, refs, triggers)
        for wait, limit in windows.items():
            arm = f"{key}_{wait}"
            items = predictions[arm] = values[wait]
            record = table[arm] = summary(items, rows, limit, True)
            record["correct_without_deadline"] = sum(hits(items, rows, float("inf"), "first").values())
            if wait == 320:
                record["correct_by_500"] = sum(hits(items, rows, 500, "first").values())
            if key == "granite":
                record["errors"] = sum("error" in v for r in lines(folder / "first.jsonl")
                                       for v in r["results"] if v["wait"] == wait)
            record["same_as_final"] = sum(bool(r["first"]) and r["elapsed"] <= limit and
                r["first"] == character(rows[name]["final"][key.split("_")[0]]) for name, r in items.items())
    delta = {}
    for left, right in [("small_tuned_128", "big_tuned_80"), ("small_tuned_128", "small_marks_128"),
                        ("big_tuned_80", "big_80"), ("small_tuned_128", "granite_96")]:
        delta[left + "_minus_" + right] = {
            field: paired(rows, hits(predictions[left], rows, 200, field),
                          hits(predictions[right], rows, 200, field)) for field in ("first", "kana")}
    return table, predictions, delta


def stream_results(root, vad, japanese, rows, triggers, lengths):
    expected = sorted(rows, key=lambda k: hashlib.sha256(k.encode()).digest())[:8]
    refs = {k: rows[k]["text"] for k in expected}
    sources = {"small_last": japanese / "marks-42-stream.jsonl", "big_last": vad / "stream-big-verified.jsonl",
               "small_all": root / "small-stream-all.jsonl", "big_all": root / "big-stream-all.jsonl"}
    result = {}
    for label, path in sources.items():
        events = lines(path)
        if [r["name"] for r in events] != expected:
            raise ValueError("Mismatched replays")
        final = {k: rows[k]["final"][label.split("_")[0]] for k in expected}
        result[label] = replay_metrics(events, refs, final)
        result[label]["accepted"] = sum(e["accepted"] for row in events for e in row["events"])
    raw = checked(lines(root / "granite/raw.jsonl"), {k: triggers[k] for k in expected})
    for k, r in raw.items():
        if r["samples"] != lengths[k] - max(0, triggers[k] - 4096):
            raise ValueError("Granite received a different raw segment")
    # Native Granite provides one final result after EOF, no partial callbacks.
    chars = sum(len(normalize(ref)) for ref in refs.values())
    errors = sum(distance(normalize(refs[k]), normalize(r["text"])) for k, r in raw.items())
    result["granite"] = dict(clips=len(raw), chars=chars, errors=errors, accuracy=100 * (1 - errors/chars),
                             within_200=sum(r["ms"] <= 200 for r in raw.values()),
                             after_eof=timing([r["ms"] for r in raw.values()]))
    return result


def score_equivalents(subset, final):
    # Apply an identical, reference-independent transform to both sides.
    refs = {r["name"]: quantities(r["text"]) for r in subset}
    canonical = [dict(r, text=refs[r["name"]][0]) for r in subset]
    normalized = {model: {k: quantities(pred[k]) for k in refs} for model, pred in final.items()}
    projections = {model: {k: v[0] for k, v in pred.items()} for model, pred in normalized.items()}
    scores = {}
    for model, pred in normalized.items():
        # Retain the exact same 75 recordings as the previous literal-digit evaluation.
        statuses = [number_status(refs[r["name"]][1], pred[r["name"]][1]) for r in subset
                    if any("0" <= c <= "9" for c in normalize(r["text"]))]
        if "" in statuses:
            raise ValueError("Unparsed reference quantity")
        score = full(canonical, [projections[model]], projections["granite"])
        scores[model] = dict(written=score["written"], no_punctuation=score["no_punctuation"],
                             gain_vs_granite_95_pp=score["accuracy_gain_95_pp"],
                             clips=len(statuses), matched=statuses.count("一致"),
                             wrong_units=statuses.count("単位に差"), wrong_values=statuses.count("数値または個数に差"))
    return scores


def export_csv(root, rows, lengths, predictions):
    labels = [("granite", "granite_96"), ("small", "small_tuned_128"), ("big", "big_tuned_80")]
    previous = {r["name"]: r["first"] for r in lines(root / "real100-42.jsonl")}
    with (root / "candidates.csv").open("w", newline="", encoding="utf-8-sig") as f:
        out = csv.writer(f)
        header = ["録音", "長さ秒", "12秒以内", "原文", "先頭かな", "kikimimi先頭かな", "kikimimi検出後ms"]
        for label in ("Granite", "0.6B", "1.7B"):
            header.extend(label + " " + field for field in
                          ("先頭", "読み", "検出後ms", "200ms表記正解", "200msかな正解", "全文", "文字誤り",
                           "数字表記統一後の誤り", "数値と単位"))
        out.writerow(header)
        for k, ref in rows.items():
            first = previous[k] or {}
            canonical, expected = quantities(ref["text"])
            row = [k, lengths[k]/16000, int(fits_api(lengths[k])), cell(ref["text"]), ref["kana"],
                   first.get("char", ""), first.get("elapsed", "")]
            for name, arm in labels:
                early = predictions[arm][k]
                text = ref["final"][name]
                adjusted, actual = quantities(text)
                hits_200 = [int(early["elapsed"] <= 200 and early[field] == ref[field]) for field in ("first", "kana")]
                row.extend([cell(early["first"]), early["kana"], early["elapsed"], *hits_200, cell(text),
                            distance(normalize(ref["text"]), normalize(text)), distance(canonical, adjusted),
                            number_status(expected, actual) if any("0" <= c <= "9" for c in normalize(ref["text"])) else ""])
            out.writerow(row)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("data", "vad", "japanese", "out"):
        p.add_argument(arg, type=Path)
    args = p.parse_args()
    root = args.out
    refs = references(args.data)
    meta = json.loads((args.vad / "dev-vad.json").read_text())
    triggers = {r["name"]: r["trigger"] for r in meta}
    lengths = {r["name"]: r["samples"] for r in meta}
    readings = {r["name"].removeprefix("fleurs-"): r["kana"]
                for r in json.loads((args.japanese / "clips.json").read_text()) if r["panel"] == "fleurs"}
    if len(refs) != 266 or len(meta) != len(refs) or not set(refs) == set(triggers) == set(readings):
        raise ValueError("Expected Japanese FLEURS dev")
    granite = checked(lines(root / "granite/full.jsonl"), triggers)
    if lengths != {k: r["samples"] for k, r in granite.items()}:
        raise ValueError("Granite received a different utterance")
    if any(r["n_ctx"] != (512 if fits_api(r["samples"]) else 1024) for r in granite.values()):
        raise ValueError("Unexpected Granite session settings")
    final = dict(granite={k: r["text"] for k, r in granite.items()},
                 small=read_final(args.japanese / "marks-42-fleurs.jsonl", lengths),
                 big=read_final(args.data / "qwen-rocm.jsonl", lengths))
    rows = {k: dict(name=k, text=text, first=character(text), kana=readings[k][0],
                    group=hashlib.sha256(text.encode()).hexdigest(),
                    final={model: pred[k] for model, pred in final.items()}) for k, text in refs.items()}
    table, predictions, delta = probes(root, args.vad, args.japanese, rows, triggers)
    report = dict(first=table, delta=delta, full={}, equivalent={}, exits={},
                  stream=stream_results(root, args.vad, args.japanese, rows, triggers, lengths))
    for run in ("big80", "big128", "small128"):
        for path in sorted((root / run).glob("d*-tuning-2292.json")):
            data = json.loads(path.read_text())
            report["exits"][run + "-" + path.name.split("-")[0]] = dict(
                baseline=data["baseline"], by_seed={r["seed"]: r["dev_hits"] for r in data["runs"]})
    for panel, names in [("all", list(rows)), ("up_to_12s", [k for k in rows if fits_api(lengths[k])])]:
        subset = [dict(rows[k], kana=readings[k]) for k in names]
        report["equivalent"][panel] = score_equivalents(subset, final)
        scores = {model: full(subset, [pred], final["granite"]) for model, pred in final.items()}
        # Sensitivity analysis only. Use the same existing counter formatter
        # on all hypotheses, with no reference text passed to the formatter.
        for label, pred in final.items():
            formatted = {k: format_counts(normalize(pred[k])) for k in names}
            scores[label]["formatted"] = dict(written=written_score(subset, [formatted]),
                                               digits=digit_score(subset, [formatted]))
        scores["big"]["gain_vs_small_95_pp"] = full(subset, [final["big"]], final["small"])["accuracy_gain_95_pp"]
        scores["granite"]["after_eof"] = timing([granite[k]["ms"] for k in names])
        scores["granite"]["failures"] = sum("error" in granite[k] for k in names)
        report["full"][panel] = scores
    export_csv(root, rows, lengths, predictions)
    (root / "selection.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
