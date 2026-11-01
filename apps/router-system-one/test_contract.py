import copy
import math
import threading
import unittest
from contract import PUBLIC_MODEL, RouterError, choice_answer, format_query, validate_request
from engine import Engine, verify_calibration


def body(count=2):
    return {'model': PUBLIC_MODEL, 'state': {'text': '違う、作曲してほしい', 'previous_user': '音楽をつくって',
                                           'previous_agent': '曲を流しますね。'},
            'questions': {'route': {'type': 'choice', 'instructions': '担当を選ぶ',
                                    'criteria': {f't{i}.redirect:music.create': '音楽制作' for i in range(count)}}}}


class ContractTests(unittest.TestCase):
    def test_all_128_ids_order_probability_and_independent_scores(self):
        request = body(128)
        _, questions = validate_request(request)
        criteria = questions['route']['criteria']
        answer = choice_answer(criteria, list(range(-64, 64)), 2)
        self.assertEqual(list(answer['probabilities']), list(criteria))
        self.assertEqual(list(answer['scores']), list(criteria))
        self.assertAlmostEqual(sum(answer['probabilities'].values()), 1)
        self.assertEqual(answer['choice'], list(criteria)[-1])
        self.assertAlmostEqual(answer['scores'][list(criteria)[64]], .5)
        subset = choice_answer(dict(list(criteria.items())[:3]), [-64, -63, -62], 2)
        self.assertEqual(subset['scores'][list(criteria)[0]], answer['scores'][list(criteria)[0]])

    def test_bounds_never_truncate(self):
        for count in (0, 129):
            with self.assertRaises(RouterError):
                validate_request(body(count))
        for field, limit in [('text', 2000), ('previous_user', 1000), ('previous_agent', 1000)]:
            request = body()
            request['state'][field] = 'あ' * limit
            validate_request(request)
            request['state'][field] += 'あ'
            with self.assertRaises(RouterError):
                validate_request(request)
        for name, description in [('a' * 97, 'ok'), ('bad/name', 'ok'), ('__proto__', 'ok'), ('a', 'あ' * 301), ('a', '')]:
            request = body()
            request['questions']['route']['criteria'] = {name: description}
            with self.assertRaises(RouterError):
                validate_request(request)

    def test_extract_mixed_call_and_schema_validation(self):
        request = body()
        request['questions']['fields'] = {'type': 'extract', 'instructions': '場所', 'schema': {
            'type': 'object', 'properties': {'place': {'type': 'string'}, 'nearby': {'type': 'boolean'},
                                           'distance': {'type': 'number'}, 'day': {'type': 'string', 'enum': ['today', 'tomorrow']}},
            'required': ['place']}}
        with self.assertRaises(RouterError) as raised:
            validate_request(request)
        self.assertEqual((raised.exception.status, raised.exception.code), (400, 'unsupported_question_type'))
        request['questions']['fields']['schema']['properties']['place'] = {'type': 'object', 'properties': {}}
        with self.assertRaises(RouterError) as raised:
            validate_request(request)
        self.assertEqual(raised.exception.code, 'invalid_system_one_request')

    def test_ids_are_not_query_features_and_previous_roles_survive(self):
        query = format_query(body()['state'], '担当を選ぶ')
        self.assertIn('直前の利用者: 音楽をつくって', query)
        self.assertIn('直前のエージェント: 曲を流しますね。', query)
        self.assertIn('現在の利用者: 違う、作曲してほしい', query)
        self.assertNotIn('t0.redirect', query)

    def test_bad_state_type_and_old_models_rejected(self):
        for state in (None, '', [], {'text': 'ok', 'surprise': 'bad'}, {'text': 'ok', 'previous_user': None}):
            request = body()
            request['state'] = state
            with self.assertRaises(RouterError):
                validate_request(request)
        for model in ('in', 'em', 'd1-3b-game'):
            request = body()
            request['model'] = model
            with self.assertRaises(RouterError):
                validate_request(request)

    def test_nonfinite_and_invalid_calibration_are_rejected(self):
        for logits, temperature in [([math.nan], 1), ([0], 0), ([0], math.inf), ([], 1)]:
            with self.assertRaises(RouterError):
                choice_answer({'one': 'a'}, logits, temperature)

    def test_busy_uses_shared_refusal_and_does_no_work(self):
        engine = Engine.__new__(Engine)
        engine.lock = threading.Lock()
        engine.lock.acquire()
        with self.assertRaises(RouterError) as raised:
            engine.predict(body())
        self.assertEqual((raised.exception.status, raised.exception.code), (503, 'resource_exhausted'))

    def test_pair_limit_rejects_before_first_inference(self):
        engine = Engine.__new__(Engine)
        engine.lock = threading.Lock()
        calls = []
        def encode(query, passage):
            calls.append(passage)
            if len(calls) == 2:
                raise RouterError('router_input_limit')
            return object()
        engine.encode = encode
        with self.assertRaises(RouterError) as raised:
            engine.predict(body())
        self.assertEqual(raised.exception.code, 'router_input_limit')
        self.assertEqual(len(calls), 2)
        self.assertFalse(engine.lock.locked())

    def test_calibration_is_bound_to_head_split_and_immutable_revision(self):
        import hashlib
        import json
        provenance = {'head_revision': 'head-1', 'temperature': 2.0, 'calibration_ids': ['c1'],
                      'fit_split': 'calibration', 'test_used': False, 'method': 'scalar-temperature-nll-v1'}
        manifest = {'head_revision': 'head-1', 'temperature': 2.0, 'calibration': provenance,
                    'calibration_status': 'fitted-on-eumenes-calibration-split',
                    'calibration_revision': hashlib.sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()}
        self.assertEqual(verify_calibration(manifest), 2.0)
        for changes in ({'head_revision': 'head-2'}, {'temperature': 3.0}, {'calibration_revision': 'wrong'}):
            with self.assertRaises(ValueError):
                verify_calibration({**manifest, **changes})


if __name__ == '__main__':
    unittest.main()
