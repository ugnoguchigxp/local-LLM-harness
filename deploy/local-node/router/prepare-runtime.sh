#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
runtime_dir=/srv/ai/apps/router-system-one
uv_bin="${LARM_UV_BIN:-/home/ugnoguchi/.local/bin/uv}"
mkdir -p "${runtime_dir}"
if [[ ! -x "${runtime_dir}/.venv/bin/python" ]]; then
  "${uv_bin}" venv --python 3.13 "${runtime_dir}/.venv"
fi
"${uv_bin}" pip sync --python "${runtime_dir}/.venv/bin/python" "${source_root}/apps/router-system-one/requirements.lock"
PYTHONDONTWRITEBYTECODE=1 "${runtime_dir}/.venv/bin/python" \
  "${source_root}/deploy/local-node/router/provision.py" --root /srv/ai/models/router-xsmall-v2-int8 --verify-only
echo "Router CPU runtime and pinned model assets verified."
