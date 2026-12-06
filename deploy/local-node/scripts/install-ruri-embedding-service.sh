#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
[[ "$(id -un)" == "ugnoguchi" ]] || { echo 'Run as ugnoguchi' >&2; exit 1; }
test -x /srv/ai/runtimes/larm-ruri-embedding/.venv/bin/python
test -f /srv/ai/models/ruri-v3-130m-onnx-fp32-e3114c6e-v2/model.onnx
unit_dir="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
mkdir -p "${unit_dir}"
target="${unit_dir}/larm-ruri-embedding.service"
[[ ! -L "${target}" && ( ! -e "${target}" || -f "${target}" ) ]] \
  || { echo 'Unsafe user unit path' >&2; exit 1; }
install -m 0644 "${source_root}/deploy/local-node/systemd/user/larm-ruri-embedding.service" "${target}"
systemctl --user daemon-reload
echo 'Ruri embedding user unit registered; LARM manages its lifecycle after release activation.'
