#!/usr/bin/env bash
# Explicit offline job. Schedule separately from ordinary Provider traffic.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
structure_pairs="${RURI_TRAIN_ROOT}/data/structure-v1/k10-real-conv20-structure-v1-s0.jsonl"
structure_output="${RURI_TRAIN_ROOT}/outputs/kit-top6-structure-v1/ruri-conv20-structure-v1-s0-fp32-v1"
if [[ -e "${structure_output}" ]]; then
  echo "Output already exists; refusing to overwrite: ${structure_output}" >&2
  exit 1
fi
"${UV_PROJECT_ENVIRONMENT}/bin/python" - "${structure_pairs}" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

pairs = Path(sys.argv[1])
manifest = json.loads(pairs.with_name('manifest.json').read_text())
assert hashlib.sha256(pairs.read_bytes()).hexdigest() == manifest['combined_pairs_sha256']
assert len(pairs.read_text().splitlines()) == manifest['combined_pairs'] == 1101
PY
exec "${UV_PROJECT_ENVIRONMENT}/bin/python" "${RURI_TRAIN_SOURCE}/kit/train.py" \
  --pairs "${structure_pairs}" --out "${structure_output}" \
  --seed 0 --device cuda --layers 6 --epochs 2 --lr 2e-5 --bs 16 \
  --data-condition conversation20-structure-v1
