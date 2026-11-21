#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
runtime_root=/srv/ai/runtimes/larm-ruri-embedding
uv_bin="${LARM_UV_BIN:-/home/ugnoguchi/.local/bin/uv}"
UV_PROJECT_ENVIRONMENT="${runtime_root}/.venv" "${uv_bin}" sync \
  --project "${source_root}/apps/embedding-provider" --frozen --no-dev
"${runtime_root}/.venv/bin/python" -c 'import onnxruntime, tokenizers; assert onnxruntime.__version__ == "1.30.0"; assert tokenizers.__version__ == "0.23.2"'
echo "Offline Ruri embedding CPU environment prepared at ${runtime_root}/.venv."
