"""Isolated, pinned official SDK; downloads only during the provision command."""
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import time

MODEL_REVISION = '76c1e9e53381aca8fc3843c636216c96ff220122'
MODEL_SHA256 = '4249a0f7515272ff76b9414bec17d7e7daf84b15b66c7fb4f17fce1e66f9f237'
SDK_VERSION = '4.1.0'
ROOT = Path(__file__).resolve().parents[3]
MODES = ('full', 'lite', 'decision3', 'decision5', 'decision10', 'ocr')
LABELS = ['working', 'eating', 'sleeping', 'absent', 'unknown',
          'walking', 'reading', 'cooking', 'cleaning', 'playing']


def external(path):
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        raise ValueError('models, environments, images and evidence must be outside the source repository')
    return path


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def setup(work, offline=True):
    work = external(work)
    # Set before importing cactus/huggingface. Never send usage counts or prompts.
    os.environ.update(CACTUS_TELEMETRY='0', DO_NOT_TRACK='1',
                      XDG_CACHE_HOME=str(work / 'cache'), HF_HOME=str(work / 'hf'))
    if offline:
        os.environ['HF_HUB_OFFLINE'] = '1'
    else:
        os.environ.pop('HF_HUB_OFFLINE', None)
    if importlib.metadata.version('cactus-compute') != SDK_VERSION:
        raise ValueError(f'this evaluation requires cactus-compute=={SDK_VERSION}')
    return work


def provision(work):
    work = setup(work, offline=False)
    work.mkdir(parents=True, exist_ok=True)
    import cactus
    from cactus.agent import fetch
    start = time.perf_counter()
    weights = fetch.fetch_weights(fetch.MIRAGE)
    library = fetch.fetch_library()
    fetched = time.perf_counter() - start
    with open(weights, 'rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    if digest != MODEL_SHA256 or fetch.MODEL_REVISIONS[fetch.MIRAGE] != MODEL_REVISION:
        raise ValueError('unexpected Mirage model')
    start = time.perf_counter()
    cactus.set_threads(4)
    cactus.Mirage(weights=weights)
    receipt = {'sdk': cactus.__version__, 'python': platform.python_version(),
               'weights': weights, 'library': library, 'model_revision': MODEL_REVISION,
               'model_sha256': digest, 'model_bytes': Path(weights).stat().st_size,
               'engine_revision': fetch.ENGINE_REVISION,
               'engine_sha256': hashlib.sha256(Path(library).read_bytes()).hexdigest(),
               'download_seconds': fetched, 'load_seconds': time.perf_counter() - start}
    dump(work / 'provision.json', receipt)
    return receipt


class Engine:
    def __init__(self, work, threads=4):
        work = setup(work)
        receipt = json.loads((work / 'provision.json').read_text())
        with open(receipt['weights'], 'rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        if digest != MODEL_SHA256:
            raise ValueError('model checksum mismatch')
        os.environ['CACTUS_LIB_PATH'] = receipt['library']
        if hashlib.sha256(Path(receipt['library']).read_bytes()).hexdigest() != receipt['engine_sha256']:
            raise ValueError('engine checksum mismatch; run provision again')
        import cactus
        from cactus.agent import runtime
        self.cactus = cactus
        cactus.set_threads(threads)
        start = time.perf_counter()
        self.vision = cactus.Mirage(weights=receipt['weights'])
        self.load_ms = (time.perf_counter() - start) * 1000
        self.receipt = receipt
        self.threads = threads
        self.native_ms = None
        self.invalid_json = None
        self.lib = runtime._lib()  # Measurement boundary only; inference uses public Mirage API.
        self.original = self.lib.cactus_describe

        def measured(*args):
            start = time.perf_counter()
            try:
                return self.original(*args)
            finally:
                self.native_ms = (time.perf_counter() - start) * 1000
        self.lib.cactus_describe = measured

    def close(self):
        self.lib.cactus_describe = self.original

    def run(self, image, mode, labels=None, field='activity'):
        self.invalid_json = None
        try:
            return self._run(image, mode, labels, field)
        except json.JSONDecodeError:
            self.invalid_json = self.vision._buffer.value.decode('utf-8', 'replace')
            raise

    def _run(self, image, mode, labels, field):
        if mode.startswith('decision'):
            count = int(mode.removeprefix('decision'))
            choices = labels if labels is not None else (['working', 'eating', 'unknown'] if count == 3 else LABELS[:count])
            if not choices or len(choices) != len(set(choices)) or any(not isinstance(x, str) or not x for x in choices):
                raise ValueError('Decision labels must be distinct nonempty strings')
            if len(choices) != count:
                raise ValueError('Decision mode must match the number of labels')
            return self.vision.extract(image, {field: {'enum': choices}}, sections=[])
        if mode == 'full':
            return self.vision.describe(image, mask_format='polygons')
        if mode == 'lite':
            return self.vision.describe(image, sections=['objects'], fields=['bbox', 'score'])
        if mode == 'ocr':
            return self.vision.describe(image, sections=['text'], fields=['bbox', 'score'])
        raise ValueError(f'unknown mode: {mode}')


def metadata(engine):
    import psutil
    return {'python': platform.python_version(), 'sdk': SDK_VERSION, 'model_revision': MODEL_REVISION,
            'engine_revision': engine.receipt['engine_revision'], 'threads': engine.threads,
            'load_ms': engine.load_ms, 'platform': platform.platform(),
            'cpu': subprocess.check_output(['lscpu'], text=True),
            'source_revision': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
            'memory_total_bytes': psutil.virtual_memory().total,
            'pure_neural_inference_ms': None,
            'timing_note': 'native_ms covers the official cactus_describe call: internal preprocessing, neural execution, decoding and JSON encoding; SDK adds RGB conversion and JSON parsing. Pure neural timing is not exposed.',
            'network': 'offline SDK, explicit cached weights/library, telemetry disabled',
            'gpu': 'not used by this CPU evaluation'}
