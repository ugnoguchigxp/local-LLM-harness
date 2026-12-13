"""Build Miyabi adaptation rows from the external, ordered script sets."""
from __future__ import annotations

import hashlib
import json
import os
from functools import cache
from pathlib import Path


def training_file() -> Path:
    location = os.environ.get("MIYABI_TRAINING_DATA", "/srv/ai/experiments/miyabi-data/miyabi-training.json")
    return Path(location).expanduser().resolve()


@cache
def _read_scripts(path: Path) -> dict[str, list[tuple[str, ...]]]:
    if not path.is_file():
        raise FileNotFoundError(f"Set MIYABI_TRAINING_DATA to the external Miyabi script file. Missing {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    scripts = {}
    for name, width in (("phrases", 2), ("prefixes", 2), ("adapt", 3), ("retain", 2)):
        rows = data.get(name)
        if not isinstance(rows, list) or not rows or any(
            not isinstance(row, list) or len(row) != width
            or not all(isinstance(value, str) and value.strip() for value in row)
            for row in rows
        ):
            raise ValueError(f"Invalid Miyabi script set: {name}")
        scripts[name] = [tuple(row) for row in rows]
    # The frozen split uses context indices 0–4, 5, 6 and 7.
    if len(scripts["prefixes"]) != 8:
        raise ValueError("The evaluation protocol requires eight ordered prefixes")
    return scripts


def training_scripts() -> dict[str, list[tuple[str, ...]]]:
    return _read_scripts(training_file())


def phrase_reading(index: int) -> str:
    return training_scripts()["phrases"][index][1]


def build_corpus() -> list[dict]:
    scripts = training_scripts()
    rows = []
    for phrase_index, (phrase, reading) in enumerate(scripts["phrases"]):
        for context_index, (prefix, prefix_reading) in enumerate(scripts["prefixes"]):
            split = ("unseen_phrase" if phrase_index % 7 == 0 else
                     "unseen_context" if context_index >= 6 else "train")
            text = prefix + phrase + "。"
            rows.append({"id": hashlib.sha256(text.encode()).hexdigest()[:16],
                         "text": text, "reading": prefix_reading + reading + "。",
                         "phrase_group": phrase_index, "context_group": context_index,
                         "split": split, "provenance": "original-scripted-20261212"})
    return rows


def write_corpus(path: Path) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n"
                            for row in build_corpus()))
