#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
uv_bin="${LARM_UV_BIN:-/home/ugnoguchi/.local/bin/uv}"
export_root=/srv/ai/runtimes/larm-ruri-embedding-export
output="${1:?usage: export-ruri-embedding.sh /absolute/new/snapshot-directory}"
[[ "${output}" == /* ]] || { echo 'output must be an absolute new directory' >&2; exit 1; }
UV_PROJECT_ENVIRONMENT="${export_root}/.venv" "${uv_bin}" sync \
  --project "${source_root}/apps/embedding-provider" --frozen --group export --no-dev
PYTHONDONTWRITEBYTECODE=1 HF_HOME=/srv/ai/cache/huggingface TOKENIZERS_PARALLELISM=false \
  OPENBLAS_NUM_THREADS=1 "${export_root}/.venv/bin/python" \
  "${source_root}/apps/embedding-provider/export_model.py" \
  --source /srv/ai/models/ruri-v3-130m-source-e3114c6e --output "${output}"
cmp "${source_root}/apps/embedding-provider/assets.json" "${output}/assets.json"
echo 'Export and reference equivalence checks passed; artifact hashes match the registered contract.'
