"""Labeled scene decisions, candidate sensitivity and controlled perturbations."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import time
from PIL import Image, ImageEnhance, ImageOps
from adapter import compact, decisions, normalize, overlay
from runtime import Engine, dump, external, metadata


def read_cases(manifest):
    spec = json.loads(Path(manifest).read_text())
    for case in spec['cases']:
        case['path'] = Path(manifest).parent / case['image']
        if hashlib.sha256(case['path'].read_bytes()).hexdigest() != case['sha256']:
            raise ValueError('evaluation image checksum mismatch: ' + case['id'])
        if case['expected'] not in spec['labels']:
            raise ValueError('ground truth missing from label inventory')
    return spec


def variants(image):
    yield 'original', image
    yield 'dark_0.5', ImageEnhance.Brightness(image).enhance(0.5)
    yield 'bright_1.5', ImageEnhance.Brightness(image).enhance(1.5)
    # Controlled rotation/crop are proxies; neither establishes physical camera-angle robustness.
    yield 'rotate_10deg', image.rotate(10, resample=Image.Resampling.BICUBIC, fillcolor=(128, 128, 128))
    w, h = image.size
    yield 'crop_10pct', image.crop((w//10, h//10, w*9//10, h*9//10)).resize(image.size)


def evaluate(args):
    spec = read_cases(args.manifest)
    output = external(args.output); output.mkdir(parents=True, exist_ok=True)
    engine = Engine(args.work, args.threads)
    rows, scenes = [], []
    rng = random.Random(42)
    try:
        for case_index, case in enumerate(spec['cases']):
            with Image.open(case['path']) as opened:
                image = ImageOps.exif_transpose(opened).convert('RGB')
            image.thumbnail((1024, 1024))
            start = time.perf_counter()
            try:
                raw = engine.run(image, 'full')
                ms = (time.perf_counter() - start) * 1000
                record = normalize(raw, ms)
                dump(output / (case['id'] + '-full.json'), record)
                dump(output / (case['id'] + '-compact.json'), compact(record))
                overlay(image, raw, output / (case['id'] + '-overlay.jpg'))
                scenes.append({'id': case['id'], 'latency_ms': ms,
                               'object_names': [x.get('name') for x in raw.get('objects', [])],
                               'ocr': [x.get('string') for x in raw.get('text', [])]})
            except (ValueError, RuntimeError) as exc:
                ms = (time.perf_counter() - start) * 1000
                scenes.append({'id': case['id'], 'error': str(exc), 'latency_ms': ms})
                if engine.invalid_json is not None:
                    (output / (case['id'] + '-invalid-engine-output.txt')).write_text(engine.invalid_json)
            others = [x for x in spec['labels'] if x != case['expected']]
            def choices(count, distractors=others):
                labels = distractors[:count-1]
                labels.insert(case_index % count, case['expected'])
                return labels
            for variant, frame in variants(image):
                for count in [3, 5, 10]:
                    labels = choices(count)
                    # Keep enum ordering constant for the primary comparison.
                    start = time.perf_counter(); result = engine.run(frame, f'decision{count}', labels, field='scene_type')
                    field = decisions(result)['scene_type']
                    rows.append({'id': case['id'], 'kind': case['kind'], 'variant': variant, 'count': count,
                                 'scenario': 'correct_present', 'expected': case['expected'],
                                 'labels': labels, **field, 'correct': field['value'] == case['expected'],
                                 'latency_ms': (time.perf_counter()-start)*1000})
                if variant == 'original':
                    # Repeat unchanged input and schema, then change candidate order/content.
                    for scenario, labels, expected in [
                        ('repeat', choices(5), case['expected']),
                        ('repeat', choices(5), case['expected']),
                        ('missing_correct', others[:5], None),
                        ('missing_with_unknown', [*others[:4], 'unknown'], 'unknown'),
                        ('reordered', rng.sample(choices(5), 5), case['expected']),
                        ('changed_distractors', choices(5, others[-4:]), case['expected'])]:
                        start = time.perf_counter(); result = engine.run(frame, 'decision5', labels, field='scene_type')
                        field = decisions(result)['scene_type']
                        rows.append({'id': case['id'], 'kind': case['kind'], 'variant': variant, 'count': 5,
                                     'scenario': scenario, 'expected': expected, 'labels': labels, **field,
                                     'correct': field['value'] == expected,
                                     'latency_ms': (time.perf_counter()-start)*1000})
            dump(output / 'decisions.json', rows)
            dump(output / 'scenes.json', scenes)
            print(json.dumps({'case': case['id'], 'rows': len(rows), 'full_ms': ms}), flush=True)
        summary = []
        for variant in ['original', 'dark_0.5', 'bright_1.5', 'rotate_10deg', 'crop_10pct']:
            for count in [3, 5, 10]:
                subset = [x for x in rows if x['variant'] == variant and x['count'] == count and x['scenario'] == 'correct_present']
                summary.append({'variant': variant, 'count': count, 'n': len(subset),
                                'correct': sum(x['correct'] for x in subset),
                                'abstentions': sum(x['value'] is None for x in subset)})
        dump(output / 'summary.json', {'metadata': metadata(engine), 'dataset_note': spec['note'],
              'results': summary, 'scenario_results': {scenario: {'n': len(subset),
                'correct': sum(x['correct'] for x in subset), 'values': dict(Counter(str(x['value']) for x in subset))}
                for scenario in ['repeat', 'missing_correct', 'missing_with_unknown', 'reordered', 'changed_distractors']
                if (subset := [x for x in rows if x['scenario'] == scenario])}})
    finally:
        engine.close()
