"""Offline Miyabi name trials. Never expand bare chemical symbols in ordinary text."""
from __future__ import annotations

import json
import re
from pathlib import Path

CORPUS = Path(__file__).with_name("corpus")
NAMES = CORPUS / "ja-names-preview.jsonl"
ELEMENTS = CORPUS / "ja-elements-preview.jsonl"
PHRASES = CORPUS / "ja-phrases-preview.jsonl"
TERMS = CORPUS / "ja-ml-preview.jsonl"


def rows(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]


def readings(stage="terms"):
    """Return case-insensitive names and a separate, case-sensitive symbol table."""
    if stage not in ("names", "phrases", "terms"):
        raise ValueError(f"Unknown training stage {stage}")
    names, symbols = {}, {}
    for r in rows(ELEMENTS):
        if r["category"] not in ("element-symbol", "element-english"):
            raise ValueError(f"Unexpected category at {r['id']}")
        symbol = r["category"] == "element-symbol"
        dest = symbols if symbol else names
        key = r["display_text"].removesuffix("。")
        if key in dest or not re.fullmatch(r"[A-Z][a-z]?" if symbol else r"[a-z]+", key):
            raise ValueError(f"Invalid or duplicate element at {r['id']}")
        dest[key] = r["spoken_text"].removesuffix("。")
    if len(names) != 118 or len(symbols) != 118:
        raise ValueError("Expected all 118 English names and symbols")
    for r in rows(NAMES) + (rows(PHRASES) if stage != "names" else []):
        if r["category"] == "name":
            key, kana = r["keyword"].lower(), r["keyword_reading"]
            if names.setdefault(key, kana) != kana:
                raise ValueError(f"Conflicting reading for {key}")
    if stage == "terms":
        for r in rows(TERMS):
            key = r["display_text"].removesuffix("。").lower()
            if key in names or not re.fullmatch(r"[a-z]+(?: [a-z]+)*|[一-龯ぁ-ゖァ-ヶー]+", key):
                raise ValueError(f"Invalid or duplicate term at {r['id']}")
            names[key] = r["spoken_text"].removesuffix("。")
    if not all(re.fullmatch("[ァ-ヶー]+", value) for value in [*names.values(), *symbols.values()]):
        raise ValueError("Expected katakana readings")
    return names, symbols
