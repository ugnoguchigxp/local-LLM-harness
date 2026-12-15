import json
from pathlib import Path
import unittest

from keyword_eval import normalize, prompts, score


PANEL = json.loads(Path(__file__).with_name("keywords-ja.json").read_text(encoding="utf-8"))
TERMS = PANEL["terms"]
FIELDS = json.loads(Path(__file__).with_name("keywords-fields-ja.json").read_text(encoding="utf-8"))


class KeywordTest(unittest.TestCase):
    def test_templates(self):
        for panel in (PANEL, FIELDS):
            terms = panel["terms"]
            self.assertEqual(panel["split"], "evaluation")
            self.assertEqual(len(panel["cases"]), len({c["id"] for c in panel["cases"]}))
            covered = set()
            for case in panel["cases"]:
                with self.subTest(case=case["id"]):
                    reference, spoken = prompts(terms, case)
                    self.assertTrue(spoken)
                    result = score(terms, case["text"], reference)
                    self.assertEqual(result["misses"] + result["insertions"], [])
                    self.assertEqual(bool(result["hits"]), case["kind"] != "negative")
                    covered.update(result["hits"])
                    for key in result["hits"]:
                        self.assertEqual(terms[key].get("domain"), case.get("domain"))
            self.assertEqual(covered, set(terms))

    def test_reserved_vocabulary_does_not_leak_into_trials(self):
        active, reserved = FIELDS["terms"], FIELDS["reserved_terms"]
        self.assertTrue(reserved)
        self.assertTrue(active.keys().isdisjoint(reserved))
        for attr in ("surface", "reading"):
            values = [normalize(t[attr]) for t in (active | reserved).values()]
            self.assertTrue(all(values))
            self.assertEqual(len(values), len(set(values)))
        for case in FIELDS["cases"]:
            reference, spoken = prompts(active, case)
            for term in reserved.values():
                self.assertNotIn(term["surface"], reference)
                self.assertNotIn(term["reading"], spoken)

    def test_notation_and_homophones(self):
        terms = FIELDS["terms"]
        result = score(terms, "{gpu}と{ws}", "Ｇ Ｐ Ｕとウェブソケット")
        self.assertEqual(result["hits"], ["gpu"])
        self.assertEqual(result["variants"], ["ws"])
        self.assertEqual(score(terms, "{flux}", "時速")["misses"], ["flux"])
        self.assertEqual(score(terms, "真価", "進化")["insertions"], ["evolution"])

    def test_distinguish_spelling_from_alternative_and_miss(self):
        result = score(TERMS, "{ninnaji}の{niozo}", "仁 和 寺の二王像")
        self.assertEqual(result["hits"], ["ninnaji"])
        self.assertEqual(result["variants"], ["niozo"])
        self.assertEqual(score(TERMS, "{niozo}", "匂うぞ")["misses"], ["niozo"])
        self.assertEqual(score(TERMS, "{ninnaji}", "忍者寺")["misses"], ["ninnaji"])

    def test_negative_and_unexpected_word(self):
        self.assertEqual(score(TERMS, "匂うぞ", "二王像")["insertions"], ["niozo"])
        self.assertEqual(score(TERMS, "{ninnaji}", "仁和寺の仁王像")["insertions"], ["niozo"])
        with self.assertRaises(ValueError):
            score(TERMS, "{unknown}", "")
