"""Return test predictions to Eumenes locally; do not calculate invented accuracy."""
import argparse
import json
import time
from dataset import private_output, read_rows, request_for
from engine import Engine


def main():
    parser = argparse.ArgumentParser()
    for name in ('input', 'output', 'root', 'manifest'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    rows = [row for row in read_rows(args.input) if row['split'] == 'test']
    if not rows:
        raise ValueError('test split is empty')
    engine = Engine(args.root, args.manifest)
    count = 0
    with private_output(args.output) as stream:
        for row in rows:
            started = time.perf_counter()
            result = engine.predict(request_for(row))
            answer = result['answers']['route']
            output = {'id': row['id'], 'probabilities': answer['probabilities'],
                      'scores': answer['scores'], 'elapsed_ms': (time.perf_counter() - started) * 1000,
                      'model': result['model'], 'head_revision': result['routing']['head_revision'],
                      'calibration_revision': result['routing']['calibration_revision']}
            stream.write(json.dumps(output, ensure_ascii=False) + '\n')
            count += 1
    print(json.dumps({'predictions': count}))


if __name__ == '__main__':
    main()
