#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
[[ "$(id -u)" == 0 ]] || { echo "administrator privileges are required to register the new video worker" >&2; exit 1; }
[[ -x /srv/ai/apps/hyperflow-h3-runtime/sd-cli && -d /srv/ai/data/generated/videos/work ]] || {
  echo "run prepare-video-runtime.py as the LARM user first" >&2; exit 1;
}
if systemctl is-active --quiet larm-video-hyperflow.service; then
  echo "wait for the active video request to finish before changing its unit" >&2; exit 1
fi
install -m 0644 "${source_root}/deploy/local-node/systemd/larm-video-hyperflow.service" /etc/systemd/system/larm-video-hyperflow.service
install -m 0644 "${source_root}/deploy/local-node/polkit/60-larm-media-control.rules" /etc/polkit-1/rules.d/60-larm-media-control.rules
install -d -m 0755 /etc/systemd/system/larm-daemon.service.d
cat >/etc/systemd/system/larm-daemon.service.d/35-video-storage.conf <<'CONF'
[Service]
ReadWritePaths=/srv/ai/data/generated/videos
CONF
systemctl daemon-reload
systemctl disable larm-video-hyperflow.service
printf '%s\n' 'Video worker registered for demand-only use. No model or daemon was started or restarted.'
