"""Render saved model answers, separate quality scores and latency measurements."""
import argparse
from collections import defaultdict
import html
import json
from pathlib import Path

from benchmark import stats


def wilson(correct, n):
    if not n:
        return None
    z = 1.96
    p = correct/n
    center = (p+z*z/(2*n))/(1+z*z/n)
    half = z*((p*(1-p)/n+z*z/(4*n*n))**.5)/(1+z*z/n)
    return [100*(center-half), 100*(center+half)]


def summarize(work):
    results = [json.loads(path.read_text()) for path in sorted(work.glob("*-*-*/results.json"))]
    quality, latency = [], []
    for run in results:
        base = {key: run.get(key) for key in ("name", "backend", "phase", "startup_ms", "peak_rss_mib", "weight_bytes")}
        if run["phase"] == "quality":
            groups = defaultdict(list)
            for row in run["rows"]:
                groups[row["group"]].append(row)
                if row["group"].startswith("rwqa_"):
                    groups["rwqa_all"].append(row)
            for group, rows in groups.items():
                n = len(rows)
                correct = sum(row.get("correct") is True for row in rows)
                quality.append({**base, "group": group, "n": n, "correct": correct,
                                "score_percent": 100*correct/n if group != "caption" else None,
                                "wilson95_percent": wilson(correct, n) if group != "caption" else None,
                                "truncated": sum(row.get("truncated", False) for row in rows),
                                "errors": sum(bool(row.get("error")) for row in rows),
                                "ttft_ms": stats([r["ttft_ms"] for r in rows if r.get("ttft_ms") is not None]),
                                "e2e_ms": stats([r["e2e_ms"] for r in rows if "e2e_ms" in r])})
        else:
            groups = defaultdict(list)
            for row in run["rows"]:
                groups[(row["id"], row["edge"])].append(row)
            for (case, edge), rows in groups.items():
                latency.append({**base, "case": case, "edge": edge, "n": len(rows),
                                "ttft_ms": stats([r["ttft_ms"] for r in rows if r.get("ttft_ms") is not None]),
                                "e2e_ms": stats([r["e2e_ms"] for r in rows if "e2e_ms" in r]),
                                "tokens_per_second": stats([r["timings"]["predicted_per_second"] for r in rows if r.get("timings", {}).get("predicted_per_second")]),
                                "completion_tokens": [r.get("usage", {}).get("completion_tokens") for r in rows],
                                "truncated": sum(row.get("truncated", False) for row in rows),
                                "errors": sum(bool(row.get("error")) for row in rows),
                                "correct": sum(r.get("correct") is True for r in rows)})
    paired = []
    by_name = {r["name"]: {row["id"]: row for row in r["rows"] if row["group"].startswith("rwqa_")}
               for r in results if r["phase"] == "quality" and r["backend"] == "vulkan"}
    for baseline in ("lfm3-q4", "lfm3-q8"):
        if baseline not in by_name:
            continue
        for candidate in ("850-q8", "490-q8", "850-q4"):
            if candidate not in by_name:
                continue
            shared = by_name[baseline].keys() & by_name[candidate].keys()
            paired.append({"baseline": baseline, "candidate": candidate, "n": len(shared),
                           "candidate_only_correct": sum(by_name[candidate][i].get("correct") is True and by_name[baseline][i].get("correct") is not True for i in shared),
                           "baseline_only_correct": sum(by_name[baseline][i].get("correct") is True and by_name[candidate][i].get("correct") is not True for i in shared)})
    summary = {"quality": quality, "latency": latency, "paired_rwqa": paired}
    (work/"summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2)+"\n")
    def table(headers, rows):
        return "<table><thead><tr>"+"".join("<th>"+html.escape(h)+"</th>" for h in headers)+"</tr></thead><tbody>"+"".join("<tr>"+"".join("<td>"+html.escape(str(v))+"</td>" for v in row)+"</tr>" for row in rows)+"</tbody></table>"
    def p50(row, key):
        return round(row[key]["p50"], 1) if row.get(key) else "error"
    body = "<h1>VisionPsy2 comparison, 2026-12-06</h1><p>Exploratory local test. Seeded RealWorldQA 64/765, normalized exact match; no LLM judge. Japanese screens are synthetic. Shared host; CPU and Vulkan are separate measurements. Captions are unscored.</p>"
    body += table(["Model", "Backend", "Task", "Correct/n", "95% Wilson interval", "TTFT p50 ms", "E2E p50 ms", "Truncated", "Errors"],
                  [(r["name"], r["backend"], r["group"], f'{r["correct"]}/{r["n"]}' if r["group"] != "caption" else "manual", [round(v, 1) for v in r["wilson95_percent"]] if r["wilson95_percent"] else "", p50(r,"ttft_ms"), p50(r,"e2e_ms"), r["truncated"], r["errors"]) for r in quality])
    body += "<h2>Latency: repeated same two tasks, no prompt reuse</h2>"
    body += table(["Model", "Backend", "Task", "Max edge", "n", "TTFT p50 ms", "E2E p50 ms", "tokens/s p50", "Output tokens", "RSS peak MiB"],
                  [(r["name"], r["backend"], r["case"], r["edge"], r["n"], p50(r,"ttft_ms"), p50(r,"e2e_ms"), p50(r,"tokens_per_second"),r["completion_tokens"],round(r["peak_rss_mib"],1) if r["peak_rss_mib"] is not None else "running") for r in latency])
    body += "<h2>All quality answers</h2>"
    for run in results:
        if run["phase"] != "quality":
            continue
        body += "<h3>"+html.escape(run["name"]+" / "+run["backend"])+"</h3>"
        for row in run["rows"]:
            body += "<details><summary>"+html.escape(f'{row["id"]}: {row.get("correct")}')+"</summary><p>"+html.escape(row["question"])+"</p><p>Expected: "+html.escape(str(row.get("expected")))+"</p><pre>"+html.escape(row.get("answer",row.get("error","")))+"</pre></details>"
    (work/"report.html").write_text('<!doctype html><html lang="en"><meta charset="utf-8"><title>VisionPsy2 comparison</title><style>body{font:16px system-ui;max-width:1500px;margin:24px auto;padding:20px}table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:6px}pre{white-space:pre-wrap}details{margin:10px 0}</style>'+body+'</html>')
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    summarize(parser.parse_args().work)
