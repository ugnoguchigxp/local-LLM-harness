"""Read-only CPU/RSS and host GPU observations for an identified model file."""
import argparse
import glob
import json
from pathlib import Path
import time
import psutil
from runtime import external


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-file', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--until', type=Path, required=True)
    parser.add_argument('--duration', type=float, default=900)
    args = parser.parse_args()
    output = external(args.output); output.parent.mkdir(parents=True, exist_ok=True)
    seen, start = {}, time.monotonic()
    with output.open('w') as stream:
        while time.monotonic()-start < args.duration:
            rows = []
            for process in psutil.process_iter(['pid', 'name', 'cmdline']):
                try:
                    cmd = process.info['cmdline'] or []
                    if process.info['name'].startswith('llama-server') and any(Path(arg).name == args.model_file for arg in cmd):
                        proc = seen.setdefault(process.pid, process)
                        rows.append({'pid': process.pid, 'cpu_percent_one_core_100': proc.cpu_percent(),
                                     'rss_mib': proc.memory_info().rss/1024**2, 'threads': proc.num_threads()})
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            gpu = []
            for name in glob.glob('/sys/class/drm/card*/device/gpu_busy_percent'):
                try:
                    gpu.append({'device': name, 'busy_percent': int(Path(name).read_text())})
                except OSError:
                    continue
            stream.write(json.dumps({'monotonic': time.monotonic(), 'host_cpu_percent': psutil.cpu_percent(),
                                     'vlm_processes': rows, 'host_gpu': gpu}) + '\n'); stream.flush()
            if args.until.exists():
                break
            time.sleep(.5)


if __name__ == '__main__':
    main()
