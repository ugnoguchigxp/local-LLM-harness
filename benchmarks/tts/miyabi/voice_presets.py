"""Voice selection shared by the local Miyabi preview and streaming runners."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

_CATALOG = json.loads(Path(__file__).with_name("avatars.json").read_text(encoding="utf-8"))
AVATARS = tuple(_CATALOG["avatars"])
DEFAULT = _CATALOG["default"]
SPEED = _CATALOG["playback_speed"]
_ALIASES = {"female": "lady", "male": "dandy"}


@dataclass(frozen=True)
class Avatar:
    name: str
    reference: Path
    instructions: str
    seed: int
    speed: float = SPEED


def canonical_name(name: str) -> str:
    resolved = _ALIASES.get(name, name)
    if resolved not in AVATARS:
        raise ValueError(f"Unknown avatar {name!r}. Choose {' or '.join(AVATARS)}.")
    return resolved


def resolve(references: Path, name: str = DEFAULT) -> Avatar:
    name = canonical_name(name)
    config = _CATALOG["avatars"][name]
    reference = references / config["reference"]
    with reference.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if digest != config["sha256"]:
        raise ValueError(f"Unexpected reference audio for {name}")
    return Avatar(name, reference, config["instructions"], config["seed"])
