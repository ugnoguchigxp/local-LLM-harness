"""Standalone CPU Mirage evaluation. See --help and the Spec HTML report."""
import argparse
import json
from pathlib import Path
import sys
import time
from runtime import Engine, MODES, dump, external, metadata, provision


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=Path('/srv/ai/experiments/mirage-poc'))
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('provision')
    image = sub.add_parser('image')
    image.add_argument('image', type=Path)
    image.add_argument('--mode', choices=MODES, default='full')
    image.add_argument('--labels', nargs='+')
    image.add_argument('--threads', type=positive, default=4)
    image.add_argument('--output', type=Path, required=True)
    bench = sub.add_parser('benchmark')
    bench.add_argument('image', type=Path)
    bench.add_argument('--threads', nargs='+', type=positive, default=[1, 4, 8])
    bench.add_argument('--sizes', nargs='+', type=int, default=[0])
    bench.add_argument('--modes', nargs='+', choices=MODES, default=list(MODES))
    bench.add_argument('--iterations', type=positive, default=100)
    bench.add_argument('--warmup', type=positive, default=3)
    bench.add_argument('--output', type=Path, required=True)
    evaluate = sub.add_parser('evaluate')
    evaluate.add_argument('--manifest', type=Path, required=True)
    evaluate.add_argument('--threads', type=positive, default=4)
    evaluate.add_argument('--output', type=Path, required=True)
    stream = sub.add_parser('stream')
    stream.add_argument('source', help='video file or camera index (e.g. 0)')
    stream.add_argument('--threads', type=positive, default=4)
    stream.add_argument('--hz', type=float, default=5)
    stream.add_argument('--duration', type=float, default=30)
    stream.add_argument('--labels', nargs='+', default=['working', 'eating', 'sleeping', 'absent', 'unknown'])
    stream.add_argument('--field', default='activity')
    stream.add_argument('--window', type=positive, default=5)
    stream.add_argument('--threshold', type=float, default=0.7)
    stream.add_argument('--confirmations', type=positive, default=3)
    stream.add_argument('--dwell', type=float, default=0.6)
    stream.add_argument('--describe-every', type=positive, default=5)
    stream.add_argument('--display', action='store_true', help='requires GUI OpenCV build')
    stream.add_argument('--output', type=Path, required=True)
    compare = sub.add_parser('compare')
    compare.add_argument('--manifest', type=Path, required=True)
    compare.add_argument('--endpoint', required=True, help='existing OpenAI-compatible chat completions URL')
    compare.add_argument('--model', required=True, help='public model discovered from the existing catalog')
    compare.add_argument('--token-env', default='LARM_API_TOKEN')
    compare.add_argument('--max-edge', type=positive, default=1024)
    compare.add_argument('--timeout', type=positive, default=120)
    compare.add_argument('--threads', type=positive, default=4)
    compare.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'provision':
        print(json.dumps(provision(args.work), indent=2)); return
    if args.command == 'benchmark':
        if any(x < 0 for x in args.sizes):
            parser.error('sizes must be nonnegative; 0 means original resolution')
        from benchmark import benchmark
        benchmark(args); return
    if args.command == 'evaluate':
        from evaluate import evaluate
        evaluate(args); return
    if args.command == 'stream':
        if args.hz <= 0 or args.duration <= 0:
            parser.error('hz and duration must be positive')
        if len(args.labels) not in (3, 5, 10):
            parser.error('stream labels must contain 3, 5, or 10 choices')
        from stream import run
        run(args); return
    if args.command == 'compare':
        from compare import compare
        compare(args); return
    from PIL import Image, ImageOps
    from adapter import compact, fallback_reasons, normalize, overlay
    output = external(args.output); output.mkdir(parents=True, exist_ok=True)
    # Validate/decode before loading the model.
    with Image.open(args.image) as opened:
        rgb = ImageOps.exif_transpose(opened).convert('RGB')
    engine = Engine(args.work, args.threads)
    try:
        start = time.perf_counter()
        raw = engine.run(rgb, args.mode, args.labels)
        record = normalize(raw, (time.perf_counter() - start) * 1000)
        dump(output / 'raw.json', raw)
        dump(output / 'normalized.json', record)
        dump(output / 'llm-input.json', compact(record))
        dump(output / 'metadata.json', {**metadata(engine), 'image': str(args.image.resolve()),
                                      'native_ms': engine.native_ms,
                                      'fallback_reasons': fallback_reasons(record)})
        overlay(rgb, raw, output / 'overlay.jpg')
        print(json.dumps(record, ensure_ascii=False, indent=2))
    finally:
        engine.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({'error': type(exc).__name__, 'message': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
