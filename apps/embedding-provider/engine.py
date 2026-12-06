"""Offline CPU inference; model and tokenizer identity are checked before readiness."""
import json
from pathlib import Path
import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer
from contract import DIMENSION, MAX_TOKENS, PREFIXES, digest, embedding_space


class Engine:
    def __init__(self, root, manifest):
        root = Path(root)
        assets = json.loads(Path(manifest).read_text())
        files = assets["files"]
        if [item["path"] for item in files] != sorted({item["path"] for item in files}):
            raise ValueError("artifact manifest paths must be unique and sorted")
        for item in files:
            if Path(item["path"]).name != item["path"] or item["path"] in (".", ".."):
                raise ValueError("unsafe artifact path")
            path = root / item["path"]
            if path.is_symlink() or path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]:
                raise ValueError("artifact checksum mismatch")
        if not {"model.onnx", "tokenizer.json"}.issubset({item["path"] for item in files}):
            raise ValueError("required model/tokenizer missing")
        self.space = embedding_space(files)
        if self.space != assets["embeddingSpace"]:
            raise ValueError("embedding contract mismatch")
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS, direction="right")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(root / "model.onnx"), options, providers=["CPUExecutionProvider"])
        if self.session.get_providers() != ["CPUExecutionProvider"]:
            raise ValueError("unexpected execution provider")
        for kind in PREFIXES:
            self.embed(["起動時の意味空間検証"], kind)

    def embed(self, texts, kind):
        vectors = []
        for text in texts:
            # Callers send plain text. Prefixes are added exactly once here, outside the graph.
            ids = self.tokenizer.encode(PREFIXES[kind] + text).ids
            vector = self.session.run(["embedding"], {
                "input_ids": np.asarray([ids], dtype=np.int64),
                "attention_mask": np.ones((1, len(ids)), dtype=np.int64),
            })[0]
            if vector.shape != (1, DIMENSION) or not np.isfinite(vector).all():
                raise ValueError("invalid embedding output")
            if abs(float(np.linalg.norm(vector[0])) - 1) > 0.001:
                raise ValueError("embedding is not L2 normalized")
            vectors.append(vector[0].tolist())
        return vectors
