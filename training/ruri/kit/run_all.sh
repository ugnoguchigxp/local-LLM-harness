#!/usr/bin/env bash
# Explicitly launch experiments; setup.sh never invokes this script.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../env.sh"
kit_source="${RURI_TRAIN_SOURCE}/kit"
kit_data="${RURI_TRAIN_ROOT}/received/ruri_finetune_kit"
py="${UV_PROJECT_ENVIRONMENT}/bin/python"
experiment=kit-top6
[[ "${FULL:-0}" == 1 ]] && experiment=kit-full
experiment_root="${RURI_TRAIN_ROOT}/outputs/${experiment}"
runs="${experiment_root}/runs"
mkdir -p "${runs}"
[[ -f "${runs}/zs.json" ]] || "${py}" "${kit_source}/score.py" cl-nagoya/ruri-v3-reranker-310m "${runs}/zs.json"
full_args=()
[[ "${FULL:-0}" == 1 ]] && full_args+=(--full)
for k in ${KS:-10}; do
  for arm in ${ARMS:-real}; do
    [[ "${arm}" == cardx && "${k}" != 10 ]] && continue
    for seed in ${SEEDS:-0 1 2}; do
      directory="${runs}/k${k}-${arm}-s${seed}"
      [[ -f "${directory}/scores.json" ]] && continue
      [[ -f "${directory}/meta.json" ]] || "${py}" "${kit_source}/train.py" \
        --pairs "${kit_data}/pairs/k${k}-${arm}-s${seed}.jsonl" \
        --seed "${seed}" --out "${directory}" "${full_args[@]}"
      "${py}" "${kit_source}/score.py" "${directory}" "${directory}/scores.json"
    done
  done
done
cd "${experiment_root}"
tar -czf results.tgz runs/zs.json runs/*/scores.json runs/*/meta.json
echo "Results: ${experiment_root}/results.tgz"
