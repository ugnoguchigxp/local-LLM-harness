"""Download only pinned public assets; never uploads evaluation data or edits services."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'apps/router-system-one'))
from engine import verify_assets


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--root', required=True)
    p.add_argument('--verify-only', action='store_true')
    a = p.parse_args()
    root = Path(a.root).resolve()
    if root == ROOT or ROOT in root.parents:
        p.error('model assets must remain outside the source repository')
    manifest = json.loads((ROOT / 'apps/router-system-one/assets-xsmall.json').read_text())
    if not a.verify_only:
        from huggingface_hub import snapshot_download
        snapshot_download(manifest['repository'], revision=manifest['revision'], local_dir=str(root),
                          allow_patterns=[entry['path'] for entry in manifest['files']])
    verify_assets(root, manifest)
    print(json.dumps({'verified_files': len(manifest['files']), 'head_revision': manifest['head_revision']}))


if __name__ == '__main__':
    main()
