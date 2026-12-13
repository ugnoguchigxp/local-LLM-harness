"""Prepare a fixed small VLM evaluation outside the source repository."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import urllib.request

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[3]
RWQA_REVISION = "17e7f75e092e47169732462ea3cdfebe911105dd"
REVISIONS = {"850M": "3a168bfe746bed171d34199423356138ca6a761c",
             "490M": "d0297c2326354ebd044c1c6e0339bd5efedd7f56"}


def external(path):
    path = Path(path).resolve()
    if path == ROOT or path.is_relative_to(ROOT):
        raise ValueError("weights, images and evidence must remain outside the repository")
    path.mkdir(parents=True, exist_ok=True)
    return path


def sha(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=90) as response:
        return json.load(response)


def download(url, path, expected=None):
    if not path.exists():
        partial = path.with_name(path.name + ".part")
        urllib.request.urlretrieve(url, partial)
        partial.rename(path)
    if expected and sha(path) != expected:
        raise ValueError(f"SHA-256 mismatch: {path}")


def models(destination):
    manifest = []
    for size, quant in [("850M", "q8_0"), ("490M", "q8_0"), ("850M", "q4_k_m-imat")]:
        repo = f"qvac/VisionPsy2-{size}-GGUF"
        rev = REVISIONS[size]
        info = fetch_json(f"https://huggingface.co/api/models/{repo}/revision/{rev}?blobs=true")
        target = external(destination / f"VisionPsy2-{size}-GGUF" / rev)
        for name in [f"VisionPsy2-{size}-{quant}.gguf", f"mmproj-VisionPsy2-{size}-q8.gguf"]:
            entry = next(row for row in info["siblings"] if row["rfilename"] == name)
            path = target / name
            download(f"https://huggingface.co/{repo}/resolve/{rev}/{name}", path, entry["lfs"]["sha256"])
            row = {"repo": repo, "revision": rev, "path": str(path), "sha256": sha(path), "bytes": path.stat().st_size}
            if row not in manifest:
                manifest.append(row)
            print("verified", name, flush=True)
    return manifest


def dataset(work, natural, count):
    cases = []
    source = json.loads((natural / "manifest.json").read_text())
    choices = "Classify the visible scene. Return exactly one label from " + json.dumps(source["labels"]) + "."
    for row in source["cases"]:
        path = natural / row["image"]
        if sha(path) != row["sha256"]:
            raise ValueError(f"natural image changed: {path}")
        cases.append({"id": "scene-" + row["id"], "group": "scene10", "images": [str(path)],
                      "question": choices, "expected": row["expected"], "scoring": "exact"})

    # Fetch all question metadata before seeded sampling; no selection by model output.
    metadata = []
    for offset in range(0, 765, 100):
        data = fetch_json("https://datasets-server.huggingface.co/rows?dataset=xai-org/RealworldQA"
                          f"&config=default&split=test&offset={offset}&length={min(100, 765-offset)}")
        if data["num_rows_total"] != 765:
            raise ValueError("RealWorldQA size changed")
        metadata.extend(data["rows"])
    indices = sorted(random.Random(20261206).sample(range(765), count))
    selected = [row for row in metadata if row["row_idx"] in indices]
    images = external(work / "images")
    revisions = set()
    for entry in selected:
        index, row = entry["row_idx"], entry["row"]
        url = row["image"]["src"]
        revisions.add(url.split("/--/")[1])
        if url.split("/--/")[1] != RWQA_REVISION:
            raise ValueError("RealWorldQA revision changed; keep the saved manifest for this trial")
        path = images / f"realworldqa-{index:03}.jpg"
        download(url, path)
        group = "rwqa_mc" if row["answer"].strip() in ["A", "B", "C", "D"] else "rwqa_open"
        cases.append({"id": f"rwqa-{index:03}", "group": group, "images": [str(path)],
                      "question": row["question"], "expected": row["answer"], "scoring": "exact",
                      "source_index": index})
        print("prepared", index, flush=True)

    font_path = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
    font = ImageFont.truetype(str(font_path), 32)
    small = ImageFont.truetype(str(font_path), 25)
    def screen(name, lines):
        image = Image.new("RGB", (1024, 640), "#f4f6fa")
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 1024, 64), fill="#23354d")
        draw.text((30, 12), "LARM local console", font=font, fill="white")
        for i, line in enumerate(lines):
            draw.text((38, 100 + 65*i), line, font=font if i == 0 else small, fill="#182332")
        path = images / (name + ".png")
        image.save(path)
        return str(path)
    before = screen("console-before", ["画像認識ジョブ", "状態: 実行中", "成功: 142", "失敗: 0", "モデル: vision-local", "ジョブID: VLM-7429"])
    after = screen("console-after", ["画像認識ジョブ", "状態: 完了", "成功: 142", "失敗: 3", "モデル: vision-local", "ジョブID: VLM-7429"])
    invoice = screen("invoice", ["請求書", "品名                 数量        単価", "ケーブル              3          1200円", "アダプター            2          2500円", "合計: 8600円", "請求番号: JP-5826"])
    for name, image, question, expected in [
        ("jp-status", after, "画面に書かれた「状態」の値を、そのまま答えてください。他の説明は不要です。", "完了"),
        ("jp-failed", after, "画面に書かれた失敗件数を数字だけで答えてください。", "3"),
        ("jp-success", after, "画面に書かれた成功件数を数字だけで答えてください。", "142"),
        ("jp-id", after, "画面に書かれたジョブIDをそのまま答えてください。説明は不要です。", "VLM-7429"),
        ("jp-invoice", invoice, "請求番号をそのまま答えてください。説明は不要です。", "JP-5826"),
        ("jp-total", invoice, "請求書の合計金額を数字だけで答えてください。", "8600"),
        ("jp-table", invoice, "アダプターの数量を数字だけで答えてください。", "2"),
        ("jp-absent", invoice, "請求書に電話番号は書かれていますか。yes または no だけで答えてください。", "no"),
    ]:
        cases.append({"id": name, "group": "jp_screen", "images": [image], "question": question,
                      "expected": expected, "scoring": "exact"})
    cases.append({"id": "jp-json", "group": "jp_json", "images": [after], "scoring": "json",
                  "question": '画面から値を読み取り、JSONだけで答えてください。キーは status（状態の文字列）、passed（成功件数の整数）、failed（失敗件数の整数）です。',
                  "expected": {"status": "完了", "passed": 142, "failed": 3}})
    cases.append({"id": "jp-two-images", "group": "multi_image", "images": [before, after], "scoring": "exact",
                  "question": "1枚目から2枚目への変化を確認してください。失敗件数は何件増えましたか。数字だけで答えてください。", "expected": "3"})
    for name in ["desk-spill", "repair-workbench"]:
        cases.append({"id": "caption-"+name, "group": "caption", "images": [str(natural / (name+".png"))],
                      "question": "この画像で何が起きていますか。見える対象と人の動作を、日本語で簡潔に説明してください。見えない出来事は推測しないでください。",
                      "scoring": "manual", "max_tokens": 192})
    for case in cases:
        case["image_sha256"] = [sha(path) for path in case["images"]]
    manifest = {"rwqa_dataset": "xai-org/RealworldQA", "rwqa_revisions": sorted(revisions), "seed": 20261206,
                "rwqa_indices": indices, "font_sha256": sha(font_path), "cases": cases,
                "limitations": "Exploratory seeded subset; strict normalized exact match, no LLM judge. Synthetic Japanese screens are not a representative Japanese OCR benchmark."}
    (work / "dataset.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--models", type=Path)
    parser.add_argument("--natural", type=Path, default=Path("/srv/ai/experiments/mirage-poc/dataset"))
    parser.add_argument("--rwqa-count", type=int, default=64)
    args = parser.parse_args()
    work = external(args.work)
    if args.models:
        manifest = models(external(args.models))
        (work / "download-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    dataset(work, args.natural, args.rwqa_count)


if __name__ == "__main__":
    main()
