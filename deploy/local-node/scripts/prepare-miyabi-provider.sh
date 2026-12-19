#!/usr/bin/env bash
# Install a user-scoped runtime. Model, matching reading map, binary and references are operator-owned.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
target=/srv/ai/apps/miyabi-tts-provider
cd "$root"
umask 077
mkdir -p "$target"/{apps/miyabi-tts,benchmarks/tts/miyabi} "$HOME/.config/systemd/user"
if [[ ! -x "$target/venv/bin/python" ]]; then
  uv venv --python 3.13 "$target/venv"
fi
uv pip install --python "$target/venv/bin/python" -r apps/miyabi-tts/requirements-provider.txt
install -m 600 apps/miyabi-tts/miyabi_{readings,worker,provider}.py "$target/apps/miyabi-tts/"
install -m 600 benchmarks/tts/miyabi/avatars.json "$target/benchmarks/tts/miyabi/"
install -m 600 deploy/local-node/systemd/user/miyabi-tts.service "$HOME/.config/systemd/user/miyabi-tts.service"
systemctl --user daemon-reload
