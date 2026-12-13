"""Scalar softmax temperature, calibration split only. No training or test labels."""
import argparse
import hashlib
import json
import math
from pathlib import Path
from dataset import private_output, read_rows, request_for
from engine import Engine


def fit_temperature(examples):
    if not examples:
        raise ValueError('calibration split is empty')
    if any(not logits or not 0 <= primary < len(logits) or not all(math.isfinite(v) for v in logits)
           for logits, primary in examples):
        raise ValueError('invalid calibration logits')

    def loss(log_temperature):
        temperature = math.exp(log_temperature)
        total = 0
        for logits, primary in examples:
            scaled = [value / temperature for value in logits]
            best = max(scaled)
            total += best + math.log(sum(math.exp(value - best) for value in scaled)) - scaled[primary]
        return total / len(examples)

    # Bounded scalar search; test metrics never choose the bounds or the fit.
    lower, upper = math.log(.01), math.log(100)
    for _ in range(120):
        left = lower + (upper - lower) / 3
        right = upper - (upper - lower) / 3
        if loss(left) < loss(right):
            upper = right
        else:
            lower = left
    return math.exp((lower + upper) / 2)


def main():
    p = argparse.ArgumentParser()
    for name in ('input', 'output', 'root', 'manifest'):
        p.add_argument('--' + name, required=True)
    a = p.parse_args()
    rows = read_rows(a.input)
    calibration = [row for row in rows if row['split'] == 'calibration']
    engine = Engine(a.root, a.manifest)
    examples = []
    for row in calibration:
        state, question = row['state'], request_for(row)['questions']['route']
        from contract import format_query
        logits = []
        for text in row['criteria'].values():
            encoded = engine.encode(format_query(state, question['instructions']), text)
            values = {'input_ids': encoded.ids, 'attention_mask': encoded.attention_mask, 'token_type_ids': encoded.type_ids}
            feed = {key: engine.np.asarray([values[key]], dtype=engine.np.int64) for key in engine.inputs}
            logits.append(float(engine.session.run(None, feed)[0].reshape(-1)[0]))
        examples.append((logits, list(row['criteria']).index(row['gold']['primary'])))
    temperature = fit_temperature(examples)
    provenance = {'head_revision': engine.manifest['head_revision'], 'temperature': temperature,
                  'calibration_ids': [row['id'] for row in calibration], 'fit_split': 'calibration',
                  'test_used': False, 'method': 'scalar-temperature-nll-v1'}
    revision = hashlib.sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
    manifest = {**engine.manifest, 'temperature': temperature, 'calibration_revision': revision,
                'calibration_status': 'fitted-on-eumenes-calibration-split', 'calibration': provenance}
    with private_output(a.output) as stream:
        stream.write(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps({'calibration_count': len(calibration), 'calibration_revision': revision}))


if __name__ == '__main__':
    main()
