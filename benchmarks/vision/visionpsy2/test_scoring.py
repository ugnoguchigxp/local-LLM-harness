"""Guard against crediting truncated answers or permissive answer extraction."""
import unittest

from benchmark import grade


class ScoringTest(unittest.TestCase):
    def test_exact_does_not_extract_a_letter_from_explanation(self):
        case = {"scoring": "exact", "expected": "C"}
        self.assertTrue(grade(case, "C."))
        self.assertFalse(grade(case, "The answer is C"))
        self.assertFalse(grade(case, "C", truncated=True))

    def test_json_requires_all_values_and_no_extra_fields(self):
        case = {"scoring": "json", "expected": {"status": "完了", "passed": 142, "failed": 3}}
        self.assertTrue(grade(case, '{"failed":3,"status":"完了","passed":142}'))
        self.assertFalse(grade(case, '{"failed":3,"status":"完了","passed":143}'))
        self.assertFalse(grade(case, '{"failed":3.0,"status":"完了","passed":142}'))
        self.assertFalse(grade(case, '```json\n{"failed":3,"status":"完了","passed":142}\n```'))

    def test_manual_caption_has_no_automatic_score(self):
        self.assertIsNone(grade({"scoring": "manual"}, "anything"))


if __name__ == "__main__":
    unittest.main()
