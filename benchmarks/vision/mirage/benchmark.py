"""Serial benchmark with end-to-end disk output and native-call timing."""
import csv
import json
from pathlib import Path
import resource
import subprocess
import sys
import threading
import time
import numpy as np
import psutil
from PIL import Image, ImageOps
from adapter import normalize
from runtime import Engine, MODES, dump, external, metadata


class Monitor:
    def __enter__(self):
        self.process = psutil.Process()
        self.peak = self.process.memory_info().rss
        self.system = []
        self.stop = threading.Event()
        def sample():
            while not self.stop.wait(0.05):
                self.peak = max(self.peak, self.process.memory_info().rss)
                self.system.append(psutil.cpu_percent())
        self.worker = threading.Thread(target=sample, daemon=True)
        self.worker.start()
        self.cpu = sum(self.process.cpu_times()[:2])
        self.start = time.perf_counter()
        return self

    def __exit__(self, *args):
        wall = time.perf_counter() - self.start
        self.cpu_percent = (sum(self.process.cpu_times()[:2]) - self.cpu) / wall * 100
        self.stop.set()
        self.worker.join()
        self.peak = max(self.peak, self.process.memory_info().rss)


def stats(values):
    if not values:
        return None
    return {'mean': float(np.mean(values)), 'p50': float(np.percentile(values, 50)),
            'p95': float(np.percentile(values, 95)), 'p99': float(np.percentile(values, 99))}


def benchmark(args):
    output = external(args.output)
    output.mkdir(parents=True, exist_ok=True)
    if len(args.threads) > 1:
        # Native worker pools can retain their initialization count. A setter
        # after loading is not enough to establish a new measurement condition.
        summaries, all_rows = [], []
        for threads in args.threads:
            child_output = output / f'threads-{threads}'
            subprocess.run([sys.executable, str(Path(__file__).with_name('poc.py')),
                '--work', str(args.work), 'benchmark', str(args.image),
                '--threads', str(threads), '--sizes', *map(str, args.sizes),
                '--modes', *args.modes, '--iterations', str(args.iterations),
                '--warmup', str(args.warmup), '--output', str(child_output)], check=True)
            summaries.extend(json.loads((child_output / 'benchmark.json').read_text()))
            with (child_output / 'samples.csv').open() as stream:
                all_rows.extend(csv.DictReader(stream))
            dump(output / 'benchmark.json', summaries)
        if all_rows:
            with (output / 'samples.csv').open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(all_rows[0]))
                writer.writeheader(); writer.writerows(all_rows)
        return summaries
    rows, summaries = [], []
    # Writes replace this command's named evidence files only. Individual raw output
    # is deliberately reused during a condition; metrics retain every iteration.
    for threads in args.threads:
        engine = Engine(args.work, threads)
        meta = metadata(engine)
        for size in args.sizes:
            for mode in args.modes:
                def load():
                    with Image.open(args.image) as image:
                        rgb = ImageOps.exif_transpose(image).convert('RGB')
                    if size:
                        rgb.thumbnail((size, size))
                    return rgb
                for _ in range(args.warmup):
                    engine.run(load(), mode)
                condition = f'{threads}t-{size or "original"}-{mode}'
                errors, native, sdk, e2e = [], [], [], []
                sample_log = (output / (condition + '-samples.jsonl')).open('w')
                first = time.perf_counter()
                with Monitor() as monitor:
                    for iteration in range(args.iterations):
                        start = time.perf_counter()
                        try:
                            image = load()
                            sdk_start = time.perf_counter()
                            raw = engine.run(image, mode)
                            sdk_ms = (time.perf_counter() - sdk_start) * 1000
                            record = normalize(raw, sdk_ms)
                            dump(output / (condition + '-last.json'), record)
                            end_ms = (time.perf_counter() - start) * 1000
                            row = {'condition': condition, 'threads': threads, 'size': size,
                                   'width': image.width, 'height': image.height,
                                   'mode': mode, 'iteration': iteration,
                                   'native_ms': engine.native_ms, 'sdk_ms': sdk_ms, 'e2e_ms': end_ms}
                            rows.append(row)
                            sample_log.write(json.dumps(row) + '\n'); sample_log.flush()
                            native.append(engine.native_ms); sdk.append(sdk_ms); e2e.append(end_ms)
                            if (iteration + 1) % 25 == 0:
                                print(json.dumps({'condition': condition, 'completed': iteration + 1}), flush=True)
                        except Exception as exc:
                            errors.append({'iteration': iteration, 'error': type(exc).__name__, 'message': str(exc)})
                wall = time.perf_counter() - first
                sample_log.close()
                summary = {'condition': condition, 'threads': threads, 'size': size, 'mode': mode,
                           'count': len(e2e), 'errors': errors, 'native_ms': stats(native),
                           'sdk_ms': stats(sdk), 'e2e_ms': stats(e2e), 'fps': len(e2e) / wall,
                           'process_cpu_percent_one_core_100': monitor.cpu_percent,
                           'host_cpu_percent': float(np.mean(monitor.system)) if monitor.system else None,
                           'peak_rss_mib': monitor.peak / 1024**2,
                           'process_lifetime_peak_rss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                           'metadata': meta}
                summaries.append(summary)
                dump(output / 'benchmark.json', summaries)
                with (output / 'samples.csv').open('w', newline='') as stream:
                    if rows:
                        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                        writer.writeheader(); writer.writerows(rows)
                print(json.dumps({k: v for k, v in summary.items() if k != 'metadata'}), flush=True)
        engine.close()
    return summaries
