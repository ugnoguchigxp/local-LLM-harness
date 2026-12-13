import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from contract import ApiError, NETWORK, PUBLIC_MODEL, SCENARIO, choice_answer, unique_object, validate_request
from engine import Engine, verify_assets


def body():
    return {'model': PUBLIC_MODEL, 'scenario': SCENARIO, 'network': NETWORK,
            'state': {'text': '明日の天気を教えて'}, 'questions': {'route': {
                'type': 'choice', 'instructions': '候補との関連度を評価する',
                'criteria': {'weather.forecast': '天気予報', 'music.create': '音楽を作る'}}}}


class ContextTests(unittest.TestCase):
    def test_fixed_model_boundary(self):
        self.assertEqual(validate_request(body())[0], body()['state']['text'])
        for field, value in [('network', '/tmp/model'), ('scenario', 'train'), ('model', 'em'),
                             ('network', 'ruri-conv20-s0-fp32-v1'),
                             ('state', {'text': 'a' * 401}), ('state', {'text': 'test', 'previous_agent': 'history'}),
                             ('train', True)]:
            request = body()
            request[field] = value
            with self.assertRaises(ApiError):
                validate_request(request)
        for value in ['__proto__', 'bad key']:
            request = body()
            request['questions']['route']['criteria'][value] = 'test'
            with self.assertRaises(ApiError):
                validate_request(request)
        with self.assertRaises(ApiError):
            unique_object([('model', PUBLIC_MODEL), ('model', 'em')])

    def test_candidate_limits_and_unsupported_questions(self):
        request = body()
        request['questions']['second'] = copy.deepcopy(request['questions']['route'])
        for question in request['questions'].values():
            question['criteria'] = {f'candidate{i}': '候補' for i in range(65)}
        with self.assertRaises(ApiError):
            validate_request(request)
        request = body()
        request['questions']['route']['type'] = 'extract'
        with self.assertRaises(ApiError) as caught:
            validate_request(request)
        self.assertEqual(caught.exception.code, 'unsupported_question_type')

    def test_scores_do_not_force_high_tool_confidence(self):
        result = choice_answer({'one': 'a', 'two': 'b'}, [-8., -9.])
        self.assertEqual(result['choice'], 'one')
        self.assertLess(max(result['scores'].values()), .001)
        self.assertAlmostEqual(sum(result['probabilities'].values()), 1)
        with self.assertRaises(ApiError):
            choice_answer({'one': 'a'}, [float('nan')])

    def test_busy_and_preflight_reject_without_partial_inference(self):
        engine = Engine.__new__(Engine)
        engine.lock = threading.Lock()
        engine.lock.acquire()
        with self.assertRaises(ApiError) as caught:
            engine.predict(body())
        self.assertEqual(caught.exception.status, 503)
        engine.lock.release()
        calls = []
        def encode(text, cards):
            if 'invalid' in cards:
                raise ApiError('context_pair_token_limit')
            return {'attention_mask': SimpleNamespace(sum=lambda: len(cards))}
        engine._encode = encode
        engine._infer = lambda enc: calls.append(enc) or [0.]
        request = body()
        request['questions']['late'] = copy.deepcopy(request['questions']['route'])
        request['questions']['late']['criteria'] = {'bad': 'invalid'}
        with self.assertRaises(ApiError):
            engine.predict(request)
        self.assertEqual(calls, [])
        self.assertFalse(engine.lock.locked())

    def test_artifact_hash_and_symlink_are_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = []
            for name in ['model.safetensors', 'config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json']:
                (root / name).write_bytes(b'fixture')
                files.append({'path': name, 'bytes': 7, 'sha256': hashlib.sha256(b'fixture').hexdigest()})
            manifest = {'network': NETWORK, 'precision': 'fp32', 'files': files}
            verify_assets(root, manifest)
            (root / 'config.json').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                verify_assets(root, manifest)
            (root / 'config.json').unlink()
            (root / 'config.json').symlink_to('tokenizer.json')
            with self.assertRaises(ValueError):
                verify_assets(root, manifest)


if __name__ == '__main__':
    unittest.main()
