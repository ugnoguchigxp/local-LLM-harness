"""Batch-one CPU cross-encoder. Local immutable artifacts; no outbound requests."""
import hashlib
import json
from pathlib import Path
import threading
import time
from contract import PUBLIC_MODEL, RouterError, choice_answer, format_query, validate_request


def verify_assets(root, manifest):
    if root.is_symlink() or not root.is_dir():
        raise ValueError('router root must be a local directory')
    paths = [item['path'] for item in manifest['files']]
    if len(set(paths)) != len(paths) or not {'tokenizer.json', manifest['graph']} <= set(paths):
        raise ValueError('router manifest must pin the graph and tokenizer')
    for item in manifest['files']:
        relative = Path(item['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('invalid artifact path')
        path = root / relative
        if path.is_symlink() or not path.is_file() or path.stat().st_size != item['bytes']:
            raise ValueError('missing router artifact')
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != item['sha256']:
                raise ValueError('router artifact checksum mismatch')


def verify_calibration(manifest):
    temperature = float(manifest['temperature'])
    choice_answer({'warmup': 'warmup'}, [0.0], temperature)
    if manifest['calibration_status'] == 'provisional-unfitted':
        if temperature != 1 or manifest['calibration_revision'] != 'unfitted-temperature-1-v1':
            raise ValueError('invalid provisional calibration identity')
        return temperature
    calibration = manifest.get('calibration', {})
    if (manifest['calibration_status'] != 'fitted-on-eumenes-calibration-split'
            or calibration.get('head_revision') != manifest['head_revision']
            or calibration.get('temperature') != temperature
            or calibration.get('fit_split') != 'calibration' or calibration.get('test_used') is not False
            or not calibration.get('calibration_ids')):
        raise ValueError('router calibration provenance mismatch')
    revision = hashlib.sha256(json.dumps(calibration, sort_keys=True).encode()).hexdigest()
    if revision != manifest['calibration_revision']:
        raise ValueError('router calibration revision mismatch')
    return temperature


class Engine:
    def __init__(self, root, manifest_path, threads=4):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        started = time.perf_counter()
        self.manifest = json.loads(Path(manifest_path).read_text())
        root = Path(root)
        verify_assets(root, self.manifest)
        self.temperature = verify_calibration(self.manifest)
        if not 1 <= threads <= 16:
            raise ValueError('router requires one to sixteen inference threads')
        self.threads = threads
        self.np = np
        self.tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self.session = ort.InferenceSession(str(root / self.manifest['graph']), options, providers=['CPUExecutionProvider'])
        self.session.disable_fallback()
        if self.session.get_providers() != ['CPUExecutionProvider']:
            raise RuntimeError('unexpected router execution provider')
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.lock = threading.Lock()
        self.load_ms = (time.perf_counter() - started) * 1000

    def encode(self, query, passage):
        encoded = self.tokenizer.encode(query, passage)
        if len(encoded.ids) > self.manifest['max_pair_tokens']:
            raise RouterError('router_input_limit')
        return encoded

    def predict(self, body):
        state, questions = validate_request(body)
        if not self.lock.acquire(blocking=False):
            raise RouterError('resource_exhausted', 503)
        try:
            started = time.perf_counter()
            # Preflight every pair before any inference. No criteria or text is
            # silently truncated even when the tokenizer has a saved default.
            encoded_questions = {
                name: [self.encode(format_query(state, question['instructions']), text)
                       for text in question['criteria'].values()]
                for name, question in questions.items()}
            answers, tokens = {}, 0
            for name, encodings in encoded_questions.items():
                logits = []
                for encoded in encodings:
                    values = {'input_ids': encoded.ids, 'attention_mask': encoded.attention_mask,
                              'token_type_ids': encoded.type_ids}
                    feed = {key: self.np.asarray([values[key]], dtype=self.np.int64) for key in self.inputs}
                    logits.append(float(self.session.run(None, feed)[0].reshape(-1)[0]))
                    tokens += len(encoded.ids)
                answers[name] = choice_answer(questions[name]['criteria'], logits, self.temperature)
            return {'model': PUBLIC_MODEL, 'answers': answers, 'usage': {'input_tokens': tokens, 'output_tokens': 0},
                    'truncated': False, 'routing': {
                        'head_revision': self.manifest['head_revision'],
                        'calibration_revision': self.manifest['calibration_revision'],
                        'calibration_status': self.manifest['calibration_status'],
                        'device': 'cpu', 'batch_size': 1, 'threads': self.threads,
                        'inference_ms': (time.perf_counter() - started) * 1000}}
        finally:
            self.lock.release()

    def health(self):
        return {'status': 'ok', 'model': PUBLIC_MODEL, 'models': [PUBLIC_MODEL], 'device': 'cpu',
                'head_revision': self.manifest['head_revision'], 'calibration_revision': self.manifest['calibration_revision'],
                'load_ms': self.load_ms, 'max_criteria': 128, 'question_types': ['choice'],
                'threads': self.threads, 'batch_size': 1, 'active_requests': int(self.lock.locked()), 'queue_depth': 0}
