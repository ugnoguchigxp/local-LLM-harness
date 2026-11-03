#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
if [[ ! -x "${UV_PROJECT_ENVIRONMENT}/bin/python" ]]; then
  echo "Run ${RURI_TRAIN_SOURCE}/setup.sh first." >&2
  exit 1
fi
cd "${RURI_TRAIN_SOURCE}"
exec "${UV_PROJECT_ENVIRONMENT}/bin/python" "$@"
