import json
from pathlib import Path
import tempfile
import unittest
from dataset import private_output, read_rows
from calibrate import fit_temperature


def row(identifier, split, group):
    return {'id': identifier, 'split': split, 'group': group, 'state': {'text': '担当を選ぶ'},
            'criteria': {'a': '会話', 'b': '天気'}, 'gold': {'primary': 'a', 'acceptable': ['b']}}


class DatasetTests(unittest.TestCase):
    def test_group_split_leakage_duplicate_ids_and_no_text_in_diagnostics(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'private.jsonl'
            for rows in [[row('one', 'train', 'g'), row('two', 'test', 'g')],
                         [row('one', 'train', 'g1'), row('one', 'test', 'g2')]]:
                path.write_text('\n'.join(json.dumps(r) for r in rows))
                with self.assertRaises(ValueError) as raised:
                    read_rows(path)
                self.assertNotIn('担当を選ぶ', str(raised.exception))
            rows = [row('one', 'calibration', 'g1'), row('two', 'test', 'g2')]
            path.write_text('\n'.join(json.dumps(r) for r in rows))
            self.assertEqual(read_rows(path), rows)

    def test_immutable_private_output(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'predictions.jsonl'
            with private_output(path) as stream:
                stream.write('private')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                private_output(path)

    def test_temperature_fit_softens_incorrect_overconfidence(self):
        self.assertGreater(fit_temperature([([8, 0], 1), ([0, 8], 0)]), 10)
        with self.assertRaises(ValueError):
            fit_temperature([])


if __name__ == '__main__':
    unittest.main()
