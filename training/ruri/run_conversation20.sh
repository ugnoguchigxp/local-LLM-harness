#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
source_dir="${RURI_TRAIN_SOURCE}/kit"
runs="${RURI_TRAIN_ROOT}/outputs/kit-top6-conversation20/runs"
mkdir -p "${runs}"
# The identical base-model scores from the earlier experiment remain the comparator.
if [[ ! -f "${runs}/zs.json" ]]; then
  cp "${RURI_TRAIN_ROOT}/outputs/kit-top6/runs/zs.json" "${runs}/zs.json"
fi
for seed in 0 1 2; do
  name="k10-real-conv20-s${seed}"
  directory="${runs}/${name}"
  [[ -f "${directory}/scores.json" ]] && continue
  [[ -f "${directory}/meta.json" ]] || "${UV_PROJECT_ENVIRONMENT}/bin/python" "${source_dir}/train.py" \
    --pairs "${RURI_TRAIN_ROOT}/data/conversation20/${name}.jsonl" \
    --seed "${seed}" --out "${directory}" --data-condition conversation20
  "${UV_PROJECT_ENVIRONMENT}/bin/python" "${source_dir}/score.py" "${directory}" "${directory}/scores.json"
done
