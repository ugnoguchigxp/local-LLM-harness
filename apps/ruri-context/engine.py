"""Resident FP32 ROCm inference, immutable local checkpoint, one request at a time."""
import hashlib
import json
from pathlib import Path
import threading
import time
from contract import PUBLIC_MODEL, NETWORK, SCENARIO, ApiError, choice_answer, validate_request


def verify_assets(root, manifest):
    if root.is_symlink() or not root.is_dir() or manifest['network'] != NETWORK or manifest['precision'] != 'fp32':
        raise ValueError('invalid local context network')
    paths = [item['path'] for item in manifest['files']]
    if len(paths) != len(set(paths)) or not {'model.safetensors', 'config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json'} <= set(paths):
        raise ValueError('missing pinned network artifacts')
    for item in manifest['files']:
        relative = Path(item['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('invalid artifact path')
        path = root / relative
        if path.is_symlink() or not path.is_file() or path.stat().st_size != item['bytes']:
            raise ValueError('missing network artifact')
        with path.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != item['sha256']:
                raise ValueError('network checksum mismatch')


class Engine:
    def __init__(self, root, manifest_path):
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        started = time.perf_counter()
        self.manifest = json.loads(Path(manifest_path).read_text())
        root = Path(root)
        verify_assets(root, self.manifest)
        if not torch.version.hip or not torch.cuda.is_available():
            raise RuntimeError('ROCm GPU is required for this registered network')
        torch.set_num_threads(2)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cuda.enable_flash_sdp(False)
        torch.backends.cuda.enable_mem_efficient_sdp(False)
        torch.backends.cuda.enable_math_sdp(True)
        self.torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True, trust_remote_code=False, fix_mistral_regex=False)
        self.model = AutoModelForSequenceClassification.from_pretrained(
            root, local_files_only=True, trust_remote_code=False, dtype=torch.float32,
            attn_implementation='sdpa', reference_compile=False,
        ).to('cuda').eval()
        self.model.requires_grad_(False)
        if {p.dtype for p in self.model.parameters()} != {torch.float32}:
            raise RuntimeError('unexpected network precision')
        self.lock = threading.Lock()
        self._infer(self._encode('こんにちは', ['会話への返事']))
        self.load_ms = (time.perf_counter() - started) * 1000

    def _encode(self, text, cards):
        # Match training's raw latest-text/card pairs. Reject rather than truncate.
        enc = self.tokenizer([text] * len(cards), cards, truncation=False, padding=True, return_tensors='pt')
        if enc['input_ids'].shape[1] > 512:
            raise ApiError('context_pair_token_limit')
        return enc

    def _infer(self, encoded):
        with self.torch.inference_mode():
            logits = self.model(**encoded.to('cuda')).logits[:, 0].float().tolist()
        self.torch.cuda.synchronize()
        return logits

    def predict(self, body):
        text, questions = validate_request(body)
        if not self.lock.acquire(blocking=False):
            raise ApiError('resource_exhausted', 503)
        try:
            started = time.perf_counter()
            prepared = {}
            tokens = 0
            # Validate all token lengths before any GPU inference.
            for name, question in questions.items():
                cards = list(question['criteria'].values())
                prepared[name] = [self._encode(text, cards[i:i + 8]) for i in range(0, len(cards), 8)]
            answers = {}
            for name, batches in prepared.items():
                logits = []
                for encoded in batches:
                    tokens += int(encoded['attention_mask'].sum())
                    logits.extend(self._infer(encoded))
                answers[name] = choice_answer(questions[name]['criteria'], logits)
            return {'model': PUBLIC_MODEL, 'answers': answers, 'truncated': False,
                    'usage': {'input_tokens': tokens, 'output_tokens': 0},
                    'routing': {'head_revision': self.manifest['head_revision'],
                                'network': NETWORK, 'scenario': SCENARIO, 'precision': 'fp32',
                                'input_format': 'latest-text-card-pair.v1', 'device': 'rocm',
                                'calibration_revision': 'unfitted-temperature-1-v1',
                                'calibration_status': 'provisional-unfitted', 'decision_policy': 'caller',
                                'max_batch_size': 8, 'inference_ms': (time.perf_counter() - started) * 1000}}
        finally:
            self.lock.release()

    def health(self):
        return {'status': 'ok', 'ready': True, 'model': PUBLIC_MODEL, 'models': [PUBLIC_MODEL],
                'network': NETWORK, 'scenario': SCENARIO, 'precision': 'fp32', 'device': 'rocm',
                'training_enabled': False, 'load_ms': self.load_ms,
                'gpu_allocated_bytes': self.torch.cuda.memory_allocated(),
                'gpu_reserved_bytes': self.torch.cuda.memory_reserved(),
                'head_revision': self.manifest['head_revision'],
                'calibration_status': 'provisional-unfitted', 'max_pair_tokens': 512,
                'question_types': ['choice'], 'concurrent_requests': 1}
