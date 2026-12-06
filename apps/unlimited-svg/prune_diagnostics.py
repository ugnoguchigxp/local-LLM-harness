"""Remove expired private SVG diagnostics even while Providers are stopped."""
import os
from pathlib import Path
import stat
import time


def prune(root, now=None):
    now=time.time() if now is None else now
    if not root.exists():
        return
    for directory in (root,*(root/name for name in ('generative','photo','trace'))):
        info=directory.lstat() if directory.exists() else None
        if info is None:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError('unsafe_diagnostics_directory')
        for path in directory.glob('*.json'):
            entry=path.lstat()
            if stat.S_ISREG(entry.st_mode) and entry.st_uid == os.getuid() and now-entry.st_mtime > 86400:
                path.unlink()

if __name__ == '__main__':
    prune(Path('/srv/ai/state/svg-diagnostics'))
