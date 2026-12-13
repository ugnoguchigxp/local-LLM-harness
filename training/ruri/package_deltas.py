"""Package and round-trip verify lossless, per-seed Ruri model deltas."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import numpy as np
from safetensors import safe_open

from restore_delta import restore, sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure-v1", action="store_true", help="Package only the retrained seed-0 structure network")
    args = parser.parse_args()
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    source = Path(__file__).resolve().parent
    config = json.loads((source / "model.json").read_text())
    base = root / "models" / f"{config['model_id'].split('/')[-1]}-{config['revision']}"
    base_hash = sha256(base / "model.safetensors")
    condition = "conversation20-structure-v1" if args.structure_v1 else "conversation20"
    output = root / "outputs" / f"delivery-{condition}-deltas-20261103"
    output.mkdir(parents=True, exist_ok=True)
    reports = []
    for seed in ([0] if args.structure_v1 else range(3)):
        name = "ruri-conv20-structure-v1-s0-fp32-v1" if args.structure_v1 else f"k10-real-conv20-s{seed}"
        trained = root / ("outputs/kit-top6-structure-v1" if args.structure_v1 else "outputs/kit-top6-conversation20/runs") / name
        if args.structure_v1:
            meta = json.loads((trained / "meta.json").read_text())
            expected = {"seed": 0, "full": False, "layers": 6, "epochs": 2, "lr": 2e-5,
                        "bs": 16, "max_length": 256, "precision": "fp32", "device": "cuda",
                        "data_condition": condition, "trainable_params": 57224449,
                        "base_model": config["model_id"], "revision": config["revision"], "attention": "sdpa-math"}
            if (any(meta.get(key) != value for key, value in expected.items())
                    or len(meta["loss"]) != 2 or not np.isfinite(meta["loss"]).all()):
                raise ValueError("Unexpected structure training recipe or nonfinite loss")
            preparation = json.loads((root / "data/structure-v1/manifest.json").read_text())
            if sha256(Path(meta["pairs"])) != preparation["combined_pairs_sha256"]:
                raise ValueError("Structure dataset changed after preparation")
        directory = output / f"seed{seed}"
        (directory / "deltas").mkdir(parents=True, exist_ok=True)
        (directory / "assets").mkdir(exist_ok=True)
        path = trained / "model.safetensors"
        if args.structure_v1 and sha256(path) == sha256(root / "outputs/kit-top6-conversation20/runs/k10-real-conv20-s0/model.safetensors"):
            raise ValueError("Retrained checkpoint equals the previous checkpoint")
        with path.open("rb") as handle:
            prefix = handle.read(8)
            header = prefix + handle.read(struct.unpack("<Q", prefix)[0])
        (directory / "trained-header.bin").write_bytes(header)
        records = {}
        with safe_open(base / "model.safetensors", framework="numpy") as before, safe_open(path, framework="numpy") as after:
            assert set(before.keys()) == set(after.keys())
            for key in before.keys():
                a, b = before.get_tensor(key), after.get_tensor(key)
                assert a.dtype == b.dtype == np.float32 and a.shape == b.shape
                if not np.isfinite(b).all():
                    raise ValueError(f"Nonfinite weights: {key}")
                if a.tobytes() == b.tobytes():
                    continue
                allowed = (key.startswith("model.layers.") and 19 <= int(key.split(".")[2]) <= 24
                           or key.startswith("model.final_norm.") or not key.startswith("model."))
                if not allowed:
                    raise ValueError(f"Frozen weights changed: {key}")
                delta = np.bitwise_xor(a.view("<u4"), b.view("<u4"))
                payload = delta.view(np.uint8).reshape(-1, 4).T.copy().tobytes()
                relative = f"deltas/{len(records):03d}.bin"
                (directory / relative).write_bytes(payload)
                records[key] = {"file": relative, "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
        assert len(records) == 41
        assert all(any(key.startswith(f"model.layers.{layer}.") for key in records) for layer in range(19, 25))
        assert any(not key.startswith("model.") for key in records)
        assets = {}
        for asset in trained.iterdir():
            if asset.is_file() and asset.name != "model.safetensors":
                shutil.copy2(asset, directory / "assets" / asset.name)
                assets[asset.name] = sha256(asset)
        if args.structure_v1:
            for filename, asset in {
                "training-manifest.json": root / "data/structure-v1/manifest.json",
                "training-fit.json": root / "reports/structure-v1/training-fit.json",
                "tokenization-preflight.json": root / "reports/structure-v1/tokenization-preflight.json",
            }.items():
                shutil.copy2(asset, directory / "assets" / filename)
                assets[filename] = sha256(asset)
        manifest = {"format": "ruri-xor-byteplanes-v1", "model_id": config["model_id"], "revision": config["revision"],
                    "base_sha256": base_hash, "trained_sha256": sha256(path), "header_sha256": sha256(directory / "trained-header.bin"),
                    "seed": seed, "condition": condition, "tensors": records, "assets": assets}
        if args.structure_v1:
            manifest["network"] = name
            manifest["training_data_sha256"] = preparation["combined_pairs_sha256"]
        (directory / "delta.json").write_text(json.dumps(manifest, indent=2) + "\n")
        shutil.copy2(source / "restore_delta.py", directory / "restore.py")
        (directory / "requirements.txt").write_text("numpy>=1.26\nsafetensors>=0.4\n")
        (directory / "README.html").write_text(f'''<article lang="ja">
<h1>Ruri {condition} seed {seed} の変更部分だけの配布</h1>
<p>元モデル {config['model_id']}、revision {config['revision']} のmodel.safetensorsが必要。
LoRAではなく、変更された41テンソルのFP32ビット差分を可逆圧縮したもの。精度を落とす変換はしていない。</p>
<p>Python 3.11以上とnumpy・safetensorsを使用する。元モデルを保存したディレクトリを--baseに指定する。</p>
<pre><code>python -m pip install -r requirements.txt
python restore.py --base /path/to/original-model --out /path/to/restored-seed{seed}</code></pre>
<p>出力は通常のTransformers用の完全なモデル。復元時には元モデルと復元後のSHA-256を検査する。
元モデルの別revisionや、前回の学習済みモデルを--baseに指定してはいけない。</p>
<p>学習条件は{condition}、上位6層などを元モデルから2 epoch学習したもの。
未見データでの精度は未検証。学習設定はassetsに含む。</p>
</article>\n''')
        archive_path = output / f"ruri-{condition}-s{seed}-delta.zip"
        temporary = archive_path.with_suffix(".zip.tmp")
        with ZipFile(temporary, "w", ZIP_DEFLATED, compresslevel=6) as archive:
            for member in sorted(directory.rglob("*")):
                if member.is_file():
                    archive.write(member, str(member.relative_to(directory)))
        # Restore from the actual ZIP rather than the packaging directory.
        verification = output / f"verify-seed{seed}"
        verification.mkdir(exist_ok=True)
        extracted, restored = verification / "delta", verification / "restored"
        with ZipFile(temporary) as archive:
            assert archive.testzip() is None
            archive.extractall(extracted)
        restore(extracted, base, restored)
        assert sha256(restored / "model.safetensors") == manifest["trained_sha256"]
        for asset in assets:
            assert sha256(restored / asset) == assets[asset]
        temporary.replace(archive_path)
        report = {"seed": seed, "path": str(archive_path), "bytes": archive_path.stat().st_size,
                  "sha256": sha256(archive_path), "changed_tensors": len(records),
                  "exact_checkpoint_sha256": manifest["trained_sha256"], "zip_restore_verified": True}
        reports.append(report)
        print(json.dumps(report), flush=True)
        shutil.rmtree(verification)
    if args.structure_v1:
        result = {"status": "passed", "per_seed": reports, "condition": condition}
        report_path = root / "reports/structure-v1/delivery.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, indent=2) + "\n")
        return
    combined = output / "ruri-conversation20-all-deltas.zip"
    with ZipFile(combined, "w", ZIP_STORED) as archive:
        for report in reports:
            archive.write(report["path"], Path(report["path"]).name)
    with ZipFile(combined) as archive:
        assert archive.testzip() is None
    result = {"status": "passed", "per_seed": reports,
              "combined": {"path": str(combined), "bytes": combined.stat().st_size, "sha256": sha256(combined)}}
    (root / "reports/conversation20-deltas.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["combined"]), flush=True)


if __name__ == "__main__":
    main()
