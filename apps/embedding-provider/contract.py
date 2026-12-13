"""Shared, explicit retrieval contract for export and serving."""
import hashlib

MODEL_ID = "cl-nagoya/ruri-v3-130m"
REVISION = "e3114c6ee10dbab8b4b235fbc6dcf9dd4d5ac1a6"
DIMENSION = 512
MAX_TOKENS = 8192
PREFIXES = {"query": "検索クエリ: ", "passage": "検索文書: "}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_digest(files):
    hasher = hashlib.sha256()
    for item in files:
        hasher.update(f'{item["path"]}\0{item["bytes"]}\0{item["sha256"]}\n'.encode())
    return hasher.hexdigest()


def embedding_space(files):
    tokenizer = next(item for item in files if item["path"] == "tokenizer.json")
    return {
        "contractVersion": "larm-embedding.v1", "workload": "embedding",
        "model": {"id": MODEL_ID, "revision": REVISION, "artifactDigest": snapshot_digest(files)},
        "dimension": DIMENSION, "inputTypes": ["query", "passage"], "prefixes": PREFIXES,
        "normalization": "l2",
        "tokenization": {"kind": "sentencepiece-unigram", "tokenizerDigest": tokenizer["sha256"],
                         "maxTokens": MAX_TOKENS, "truncation": "end", "pooling": "mean"},
    }
