"""Private JSONL validation. Diagnostics contain row numbers, never utterances."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps/router-system-one'))
from contract import PUBLIC_MODEL, RouterError, validate_request

REPOSITORY = Path(__file__).resolve().parents[2]


def external_path(value):
    path = Path(value).resolve()
    if path == REPOSITORY or REPOSITORY in path.parents:
        raise ValueError('private data must stay outside the source repository')
    return path


def read_rows(value):
    path = external_path(value)
    groups, ids, rows = {}, set(), []
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or row.get('split') not in ('train', 'calibration', 'test'):
                    raise ValueError()
                if not isinstance(row.get('id'), str) or not row['id'] or row['id'] in ids:
                    raise ValueError()
                if not isinstance(row.get('group'), str) or not row['group']:
                    raise ValueError()
                if row['group'] in groups and groups[row['group']] != row['split']:
                    raise ValueError()
                groups[row['group']] = row['split']
                ids.add(row['id'])
                validate_request(request_for(row))
                gold = row['gold']
                if not isinstance(gold, dict) or gold.get('primary') not in row['criteria']:
                    raise ValueError()
                acceptable = gold.get('acceptable', [])
                if not isinstance(acceptable, list) or any(key not in row['criteria'] for key in acceptable):
                    raise ValueError()
                rows.append(row)
            except (ValueError, KeyError, TypeError, RouterError):
                raise ValueError(f'invalid dataset row {number} or conversation split leakage') from None
    if not rows:
        raise ValueError('empty dataset')
    return rows


def request_for(row):
    return {'model': PUBLIC_MODEL, 'state': row['state'], 'questions': {'route': {
        'type': 'choice', 'instructions': '利用者の今の発言を、どこへ渡すかを選んでください', 'criteria': row['criteria']}}}


def private_output(value):
    path = external_path(value)
    # Immutable output: avoid accidentally overwriting an earlier calibration
    # or prediction revision. Parent directories must be supplied by the operator.
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w')
