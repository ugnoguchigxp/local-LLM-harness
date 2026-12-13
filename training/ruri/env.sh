#!/usr/bin/env bash
# Source this file to use the isolated training environment interactively.
export RURI_TRAIN_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export RURI_TRAIN_ROOT="$(realpath -m "${RURI_TRAIN_ROOT:-/srv/ai/training/ruri-rocm}")"
_ruri_repository="$(realpath "${RURI_TRAIN_SOURCE}/../..")"
case "${RURI_TRAIN_ROOT}" in
  /|"${_ruri_repository}"|"${_ruri_repository}"/*)
    echo "RURI_TRAIN_ROOT must be a dedicated directory outside the source repository." >&2
    return 1 ;;
esac
unset _ruri_repository
export UV_PROJECT_ENVIRONMENT="${RURI_TRAIN_ROOT}/.venv"
export UV_CACHE_DIR="${RURI_TRAIN_ROOT}/cache/uv"
export HF_HOME="${RURI_TRAIN_ROOT}/cache/huggingface"
export HF_HUB_CACHE="${HF_HOME}/hub"
export HF_DATASETS_CACHE="${RURI_TRAIN_ROOT}/cache/datasets"
export TORCH_HOME="${RURI_TRAIN_ROOT}/cache/torch"
export XDG_CACHE_HOME="${RURI_TRAIN_ROOT}/cache"
export PYTHONPYCACHEPREFIX="${RURI_TRAIN_ROOT}/cache/pycache"
export PYTHONNOUSERSITE=1
export HF_HUB_DISABLE_TELEMETRY=1
export TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-4}"
