"""Router-only contract. Existing Ruri and d1 Providers never import this module."""
import math
import re

PUBLIC_MODEL = 'eumenes-router-v1'
IDENTIFIER = re.compile(r'^[A-Za-z0-9.:_-]{1,96}$')
QUESTION = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


class RouterError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def invalid():
    raise RouterError('invalid_system_one_request')


def validate_schema(schema):
    if not isinstance(schema, dict) or set(schema) - {'type', 'properties', 'required'} or schema.get('type') != 'object':
        invalid()
    properties = schema.get('properties')
    if not isinstance(properties, dict) or not 1 <= len(properties) <= 64:
        invalid()
    for key, prop in properties.items():
        if not isinstance(key, str) or not 1 <= len(key) <= 96 or not isinstance(prop, dict):
            invalid()
        if set(prop) - {'type', 'description', 'enum'} or prop.get('type') not in ('string', 'number', 'boolean'):
            invalid()
        if 'description' in prop and (not isinstance(prop['description'], str) or len(prop['description']) > 4096):
            invalid()
        if 'enum' in prop:
            values = prop['enum']
            if (prop['type'] != 'string' or not isinstance(values, list) or not 1 <= len(values) <= 128
                    or any(not isinstance(v, str) for v in values) or len(set(values)) != len(values)):
                invalid()
    required = schema.get('required', [])
    if (not isinstance(required, list) or any(not isinstance(k, str) or k not in properties for k in required)
            or len(set(required)) != len(required)):
        invalid()


def validate_request(body):
    if (not isinstance(body, dict) or set(body) != {'model', 'state', 'questions'}
            or body['model'] != PUBLIC_MODEL):
        invalid()
    state = body['state']
    if not isinstance(state, dict) or set(state) - {'text', 'previous_agent', 'previous_user'}:
        invalid()
    if not isinstance(state.get('text'), str) or not state['text'].strip():
        invalid()
    for name, limit in (('text', 2000), ('previous_agent', 1000), ('previous_user', 1000)):
        if name in state and (not isinstance(state[name], str) or len(state[name]) > limit):
            invalid()
    questions = body['questions']
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 64:
        invalid()
    unsupported = False
    for key, question in questions.items():
        if not QUESTION.fullmatch(key) or not isinstance(question, dict):
            invalid()
        instructions = question.get('instructions')
        if not isinstance(instructions, str) or not instructions.strip() or len(instructions) > 16384:
            invalid()
        kind = question.get('type')
        if kind == 'extract':
            if set(question) != {'type', 'instructions', 'schema'}:
                invalid()
            validate_schema(question['schema'])
            unsupported = True
        elif kind == 'choice':
            if set(question) != {'type', 'instructions', 'criteria'}:
                invalid()
            criteria = question['criteria']
            if not isinstance(criteria, dict) or not 1 <= len(criteria) <= 128:
                invalid()
            for name, text in criteria.items():
                if name == '__proto__' or not IDENTIFIER.fullmatch(name) or not isinstance(text, str) or not text.strip() or len(text) > 300:
                    invalid()
        else:
            raise RouterError('unsupported_question_type')
    # Validate the entire call before rejecting; never partially answer a mixed call.
    if unsupported:
        raise RouterError('unsupported_question_type')
    return state, questions


def format_query(state, instructions):
    # Criteria identifiers are never model features. Explicit role labels keep
    # the previous request separate from the current correction/confirmation.
    return (f"判断の指示: {instructions}\n直前の利用者: {state.get('previous_user', '')}\n"
            f"直前のエージェント: {state.get('previous_agent', '')}\n現在の利用者: {state['text']}")


def choice_answer(criteria, logits, temperature):
    if len(logits) != len(criteria) or not all(math.isfinite(v) for v in logits):
        raise RouterError('invalid_router_output', 502)
    if not math.isfinite(temperature) or temperature <= 0:
        raise RouterError('invalid_router_calibration', 503)
    best = max(logits)
    weights = [math.exp((v - best) / temperature) for v in logits]
    total = sum(weights)
    probabilities = dict(zip(criteria, (v / total for v in weights)))
    # Stable sigmoid, independent of the other criteria and of softmax temperature.
    scores = dict(zip(criteria, (1 / (1 + math.exp(-v)) if v >= 0 else math.exp(v) / (1 + math.exp(v)) for v in logits)))
    choice = max(probabilities, key=probabilities.get)
    return {'type': 'choice', 'choice': choice, 'confidence': probabilities[choice],
            'probabilities': probabilities, 'scores': scores}
