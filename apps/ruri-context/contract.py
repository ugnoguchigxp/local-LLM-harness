"""Fixed-model Ruri context scoring contract; no training or model loading API."""
import math
import re

PUBLIC_MODEL = 'eumenes-ruri-context-v1'
NETWORK = 'ruri-conv20-structure-v1-s0-fp32-v1'
SCENARIO = 'tool-routing-v1'
IDENTIFIER = re.compile(r'^[A-Za-z0-9.:_-]{1,96}$')
QUESTION = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


class ApiError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def validate_request(body):
    if not isinstance(body, dict) or not {'model', 'state', 'questions'} <= set(body) or set(body) - {'model', 'state', 'questions', 'scenario', 'network'}:
        raise ApiError('invalid_context_request')
    if body['model'] != PUBLIC_MODEL:
        raise ApiError('unknown_model')
    if body.get('network', NETWORK) != NETWORK or body.get('scenario', SCENARIO) != SCENARIO:
        raise ApiError('unknown_scenario_or_network')
    state = body['state']
    if not isinstance(state, dict) or set(state) != {'text'} or not isinstance(state['text'], str) or not state['text'].strip() or len(state['text']) > 400:
        raise ApiError('invalid_context_state')
    questions = body['questions']
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 8:
        raise ApiError('invalid_context_questions')
    total = 0
    for name, question in questions.items():
        if not isinstance(name, str) or not QUESTION.fullmatch(name) or not isinstance(question, dict):
            raise ApiError('invalid_context_questions')
        if question.get('type') != 'choice':
            raise ApiError('unsupported_question_type')
        if set(question) != {'type', 'instructions', 'criteria'} or not isinstance(question['instructions'], str) or not 1 <= len(question['instructions']) <= 16384:
            raise ApiError('invalid_context_questions')
        criteria = question['criteria']
        if not isinstance(criteria, dict) or not 1 <= len(criteria) <= 128:
            raise ApiError('invalid_context_criteria')
        for key, text in criteria.items():
            if not isinstance(key, str) or key == '__proto__' or not IDENTIFIER.fullmatch(key) or not isinstance(text, str) or not text.strip() or len(text) > 4096:
                raise ApiError('invalid_context_criteria')
        total += len(criteria)
    if total > 128:
        raise ApiError('context_input_limit')
    return state['text'], questions


def choice_answer(criteria, logits):
    if len(criteria) != len(logits) or not logits or not all(math.isfinite(value) for value in logits):
        raise ApiError('invalid_context_output', 502)
    weights = [math.exp(value - max(logits)) for value in logits]
    total = sum(weights)
    probabilities = dict(zip(criteria, (value / total for value in weights)))
    scores = dict(zip(criteria, (1 / (1 + math.exp(-v)) if v >= 0 else math.exp(v) / (1 + math.exp(v)) for v in logits)))
    choice = max(probabilities, key=probabilities.get)
    return {'type': 'choice', 'choice': choice, 'confidence': probabilities[choice], 'probabilities': probabilities, 'scores': scores}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ApiError('duplicate_json_key')
        result[key] = value
    return result
