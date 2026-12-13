#!/usr/bin/env bash
set -euo pipefail
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
trial_root=/srv/ai/runtimes/miyabi-tts-api-trial
mkdir -p "${trial_root}/staged"
if [[ ! -x "${trial_root}/.venv/bin/python" ]]; then
  python3 -m venv "${trial_root}/.venv"
fi
"${trial_root}/.venv/bin/python" -m pip install -r "${source_root}/apps/miyabi-tts/requirements.txt"
install -m 0644 "${source_root}/apps/miyabi-tts/miyabi_api.py" "${trial_root}/staged/miyabi_api.py"
install -m 0644 "${source_root}/deploy/local-node/miyabi-trial.json" "${trial_root}/staged/settings.json"
install -m 0644 "${source_root}/deploy/local-node/systemd/90-miyabi-trial.conf" "${trial_root}/staged/90-miyabi-trial.conf"
install -m 0644 "${source_root}/deploy/local-node/scripts/switch-miyabi-trial.py" "${trial_root}/staged/switch-miyabi-trial.py"
"${trial_root}/.venv/bin/python" - "${source_root}" "${trial_root}" <<'PY'
import hashlib,json,subprocess,sys
from pathlib import Path
source,root=map(Path,sys.argv[1:]);stage=root/'staged'
manifest={'source_revision':subprocess.check_output(['git','-C',str(source),'rev-parse','HEAD'],text=True).strip(),
          'source_has_uncommitted_changes':True,
          'deployed_release':json.loads(Path('/srv/ai/apps/larm-current/release-manifest.json').read_text()),
          'sha256':{name:hashlib.sha256((stage/name).read_bytes()).hexdigest() for name in
                    ['miyabi_api.py','settings.json','90-miyabi-trial.conf','switch-miyabi-trial.py']}}
(stage/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
(root/'python-packages.txt').write_bytes(subprocess.check_output([str(root/'.venv/bin/python'),'-m','pip','freeze']))
print('Staged temporary provider; production service has not been changed.')
PY
