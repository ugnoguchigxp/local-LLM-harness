#!/usr/bin/env bash
set -euo pipefail
# Register only the new unit and its narrow permission. Never start a Provider.
if [[ "${EUID}" -ne 0 ]]; then
  echo "Administrator authentication is required to register the Router Provider." >&2
  exit 1
fi
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
test -x /srv/ai/apps/router-system-one/.venv/bin/uvicorn
test -f /srv/ai/models/router-xsmall-v2-int8/tokenizer.json
test -f /srv/ai/models/router-xsmall-v2-int8/onnx/model_qint8_avx512_vnni.onnx
test -f /srv/ai/models/router-xsmall-v2-int8.manifest.json
unit=/etc/systemd/system/router-system-one.service
rule=/etc/polkit-1/rules.d/56-larm-router-runtime-control.rules
for target in "${unit}" "${rule}"; do
  if [[ -L "${target}" || ( -e "${target}" && ! -f "${target}" ) ]]; then
    echo "Refusing unsafe installation target: ${target}" >&2
    exit 1
  fi
done
backup_root="/var/lib/larm/operator-backups/router-$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 0700 "${backup_root}"
for target in "${unit}" "${rule}"; do
  if [[ -f "${target}" ]]; then cp -p -- "${target}" "${backup_root}/$(basename "${target}")"; fi
done
readlink -f /srv/ai/apps/larm-current >"${backup_root}/previous-release.txt"
install -o root -g root -m 0644 "${source_root}/deploy/local-node/systemd/router-system-one.service" "${unit}"
install -o root -g root -m 0644 "${source_root}/deploy/local-node/polkit/56-larm-router-runtime-control.rules" "${rule}"
systemctl daemon-reload
echo "Router unit registered; LARM will start it only when requested. Existing Providers were not restarted."
