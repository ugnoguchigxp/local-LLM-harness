"""Private local evaluation: only counts, timings and revisions go to output."""
import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
from datetime import datetime, timezone
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps/router-system-one'))
from contract import PUBLIC_MODEL


def criteria_for(source, count, stable_first=True):
    stable = sorted(source['stable'], key=lambda item: item['id'])
    dynamic = source['dynamicExamples']
    # Reserve dynamic examples even for N=20; repeat descriptions (never shorten)
    # when the source contains fewer candidates than the requested measurement.
    stable_count = count - min(len(dynamic), count // 4)
    items = stable[:stable_count]
    for i in range(len(items), stable_count):
        items.append({'id': f'duplicate.{i:03d}', 'text': stable[i % len(stable)]['text']})
    changing = dynamic[:count - len(items)]
    items = items + changing if stable_first else changing + items
    return {item['id']: item['text'] for item in items}


def request_for(criteria, iteration):
    # Synthetic text, not a real conversation. Vary state on every call so a
    # completely identical prompt cannot masquerade as reusable stable prefix.
    return {'model': PUBLIC_MODEL,
            'state': {'previous_agent': '曲を流しますね。', 'previous_user': 'コーヒータイムにぴったりな音楽をつくって',
                      'text': f'さっきの音楽の依頼について、再生ではなく作曲をお願いします。番号{iteration:04d}'},
            'questions': {'route': {'type': 'choice', 'instructions': '利用者の今の発言を、どこへ渡すかを選んでください',
                                    'criteria': criteria}}}


def summary(samples):
    ordered = sorted(samples)
    return {'count': len(samples), 'p50_ms': ordered[math.ceil(len(samples) * .5) - 1],
            'p95_ms': ordered[math.ceil(len(samples) * .95) - 1]}


def process_stats(pid):
    fields = {}
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith(('VmRSS:', 'Threads:')):
            key, value, *_ = line.split()
            fields[key.rstrip(':')] = int(value)
    stat = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    fields['cpu_seconds'] = (int(stat[11]) + int(stat[12])) / os.sysconf('SC_CLK_TCK')
    return fields


def checkpoint(path, result):
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w') as stream:
        stream.write(json.dumps(result, indent=2) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--criteria', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--root')
    p.add_argument('--manifest')
    p.add_argument('--endpoint')
    p.add_argument('--pid', type=int)
    p.add_argument('--threads', type=int, default=4)
    p.add_argument('--iterations', type=int, default=100)
    p.add_argument('--counts', type=int, nargs='+', default=[20, 40, 64, 128])
    p.add_argument('--orders', nargs='+', choices=['stable-first', 'dynamic-first'], default=['stable-first'])
    p.add_argument('--cache', choices=['on', 'off'], default='on')
    p.add_argument('--resume', action='store_true', help='retain completed rows, restart any unfinished row')
    p.add_argument('--device', choices=['cpu', 'igpu'])
    p.add_argument('--model-revision')
    args = p.parse_args()
    if args.iterations < 100:
        p.error('acceptance measurements need at least 100 iterations')
    if any(count < 1 or count > 128 for count in args.counts):
        p.error('candidate counts must be one to 128')
    output = Path(args.output)
    if output.exists() and not args.resume:
        p.error('output already exists; use a new filename or --resume')
    source = json.loads(Path(args.criteria).read_text())
    if args.endpoint:
        from urllib.parse import urlparse
        if urlparse(args.endpoint).hostname not in ('127.0.0.1', 'localhost', '::1'):
            p.error('evaluation endpoints must be local')
        if not args.pid or not args.device or not args.model_revision:
            p.error('HTTP evaluation requires --pid, --device and --model-revision')
        command = Path(f'/proc/{args.pid}/cmdline').read_bytes().decode().split('\0')
        if args.device == 'cpu' and ('none' not in command or '--no-op-offload' not in command):
            p.error('CPU-only native measurements require --device none and --no-op-offload')
        def predict(body):
            body = {**body, 'cache_prompt': args.cache == 'on'}
            req = urllib.request.Request(args.endpoint, json.dumps(body, ensure_ascii=False).encode(),
                                         {'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=180) as response:
                return json.load(response)
        load_ms = None
        revision = args.model_revision
    else:
        from engine import Engine
        started = time.perf_counter()
        engine = Engine(args.root, args.manifest, args.threads)
        load_ms = (time.perf_counter() - started) * 1000
        revision = engine.manifest['head_revision']
        predict = engine.predict
    result = {'model_revision': revision, 'measurement': 'actual', 'load_ms': load_ms,
              'load_includes': 'imports, hashes, tokenizer and session; excludes warmup',
              'inference_threads': args.threads, 'request_batch_size': 1, 'cache': args.cache,
              'synthetic_state': True, 'criteria_source': 'Eumenes supplied descriptions; repeated as needed',
              'rows': []}
    result['device'] = args.device or 'cpu'
    result['cache_applicable'] = bool(args.endpoint)
    result['criteria_sha256'] = __import__('hashlib').sha256(Path(args.criteria).read_bytes()).hexdigest()
    if args.resume and output.exists():
        saved = json.loads(output.read_text())
        for field in ('model_revision', 'inference_threads', 'request_batch_size', 'cache', 'device', 'criteria_sha256'):
            if saved.get(field) != result[field]:
                p.error('resume configuration does not match saved measurement')
        result = saved
    boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    pid = args.pid or os.getpid()
    for count in args.counts:
        for order in args.orders:
            if any(row['criteria'] == count and row['order'] == order and row['count'] >= args.iterations for row in result['rows']):
                continue
            criteria = criteria_for(source, count, order == 'stable-first')
            for i in range(10):
                predict(request_for(criteria, i))
            before = process_stats(pid)
            timings, token_counts = [], []
            for i in range(args.iterations):
                started = time.perf_counter()
                response = predict(request_for(criteria, i + 10))
                timings.append((time.perf_counter() - started) * 1000)
                answer = response['answers']['route']
                probabilities = answer['probabilities']
                if list(probabilities) != list(criteria) or abs(sum(probabilities.values()) - 1) > 1e-4:
                    raise RuntimeError('criterion coverage/order or normalization failed')
                token_counts.append(response['usage']['input_tokens'])
            after = process_stats(pid)
            row = {'criteria': count, 'order': order, 'warmup': 10, **summary(timings),
                   'boot_id': boot_id, 'completed_at': datetime.now(timezone.utc).isoformat(),
                   'process_cpu_seconds': after['cpu_seconds'] - before['cpu_seconds'],
                   'rss_kib': after['VmRSS'], 'os_threads': after['Threads'],
                   'input_tokens_min': min(token_counts), 'input_tokens_max': max(token_counts)}
            result['rows'].append(row)
            checkpoint(output, result)
            print(json.dumps(row), flush=True)


if __name__ == '__main__':
    main()
