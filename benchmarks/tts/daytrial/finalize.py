"""Record systemd's actual outcome even if the experiment was externally killed."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from common import atomic_json
from run import write_report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    path = args.root / "status.json"
    state = json.loads(path.read_text()) if path.exists() else {"status": "incomplete"}
    state["service_result"] = {key: os.environ.get(key) for key in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS")}
    if state["status"] == "running":
        state["status"] = "incomplete"
        state["error"] = "experiment process exited before writing a final result"
    state["service_finished_at"] = datetime.now(timezone.utc).isoformat()
    atomic_json(path, state)
    write_report(args.root, state)


if __name__ == "__main__":
    main()
