#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
mkdir -p "${RURI_TRAIN_ROOT}"/{cache,models,data,outputs,reports}
if git -C "${RURI_TRAIN_ROOT}" rev-parse --show-toplevel >/dev/null 2>&1; then
  echo "Training state must be outside every Git worktree: ${RURI_TRAIN_ROOT}" >&2
  exit 1
fi
uv sync --project "${RURI_TRAIN_SOURCE}" --locked
uv pip check --python "${UV_PROJECT_ENVIRONMENT}/bin/python"
echo "Training environment ready: ${UV_PROJECT_ENVIRONMENT}"
echo "Download the pinned model: ${RURI_TRAIN_SOURCE}/run.sh prepare_model.py"
