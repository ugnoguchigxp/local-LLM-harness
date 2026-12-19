"""Run in the Miyabi training environment, without a GPU or a model download."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from safetensors.numpy import load_file, save_file
from tokenizers import Tokenizer, models

from name_readings import ELEMENTS, NAMES, PHRASES, TERMS, readings, rows
from train_names import KEY, TEMPLATES, vocabulary
from train_reading import export_extended

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "apps/miyabi-tts"))
from miyabi_readings import render_names


class NameTests(unittest.TestCase):
    def test_all_elements_in_order(self):
        names, symbols = readings()
        expected = (
            "H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn "
            "Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce "
            "Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn "
            "Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og"
        ).split()
        self.assertEqual(list(symbols), expected)
        entries = rows(ELEMENTS)
        self.assertEqual(len(entries), 236)
        for n, (symbol, english) in enumerate(zip(entries[::2], entries[1::2], strict=True), 1):
            self.assertEqual(symbol["id"], f"symbol-{n:03}")
            self.assertEqual(english["id"], f"english-{n:03}")
            self.assertEqual(symbol["display_text"], expected[n - 1] + "。")
            self.assertTrue(symbol["japanese_name"])
            self.assertEqual(render_names(english["display_text"], names), english["spoken_text"])
        self.assertEqual([symbols[s] for s in ("H", "Fe", "Og")], ["スイソ", "テツ", "オガネソン"])
        self.assertEqual([names[s] for s in ("hydrogen", "iron", "oganesson")],
                         ["ハイドロゲン", "アイアン", "オガネソン"])

    def test_names_and_boundaries(self):
        names, _ = readings()
        self.assertEqual(render_names("Anthropicとanthoropic", names), "アンソロピックとアンソロピック")
        self.assertEqual(render_names("GoogleのHydrogenとOPENAI", names), "グーグルのハイドロゲンとオープンエーアイ")
        self.assertEqual(render_names("Aluminum、Cesium、Sulphur", names), "アルミニウム、セシウム、サルファー")
        other = "HとH2O、He In No As I、Qwen3、Solana、my_hydrogen、HTTP、google2"
        self.assertEqual(render_names(other, names), other)
        for r in rows(NAMES):
            if r["category"] != "alternative":
                self.assertEqual(render_names(r["display_text"], names), r["spoken_text"])
                self.assertNotIn(r["spoken_text"], [t.format(r["keyword_reading"]) for t in TEMPLATES])

    def test_phrase_and_term_stages(self):
        first, symbols = readings("names")
        phrases, _ = readings("phrases")
        terms, final_symbols = readings()
        self.assertEqual(symbols, final_symbols)
        self.assertEqual(len(phrases) - len(first), 3)
        self.assertEqual(len(terms) - len(phrases), len(rows(TERMS)))
        self.assertTrue(first.items() <= phrases.items() <= terms.items())
        for r in rows(PHRASES) + rows(TERMS):
            self.assertEqual(render_names(r["display_text"], terms), r["spoken_text"])
        reference = "ミクスチャーオブエクスパート"
        for s in ("Mixture of Expart", "MIXTURE OF EXPERT", "Mixture-of-Experts", "mixture  of\texperts"):
            self.assertEqual(render_names(s, phrases), reference)
            self.assertEqual(render_names(s + "です。", terms), reference + "です。")
        self.assertEqual(render_names("LORAとLoRA、QLoRA、Dense", terms), "ローラとローラ、キューローラ、デンス")
        self.assertEqual(render_names("強化学習とReinforcement、Diffusion", terms),
                         "キョウカガクシュウとリインフォースメント、ディフュージョン")
        self.assertEqual(render_names("TransformerのSelf-Attention", terms),
                         "トランスフォーマーのセルフアテンション")
        other = "DenseNet、LoRA2、my_transformer、Expertise、Mixture of Exparts、of"
        self.assertEqual(render_names(other, terms), other)
        # Different markers detect partial matches even if the kana concatenate.
        mapping = {"強化学習": "A", "深層強化学習": "B", "self attention": "C", "attention": "D"}
        self.assertEqual(render_names("深層強化学習、Self-Attention", mapping), "B、C")

    def test_append_only_shared_readings(self):
        vocab = [("?", -1.), ("a", -2.), ("b", -2.), ("A", -2.), ("イロ", -2.), ("ドリ", -2.)]
        tokenizer = Tokenizer(models.Unigram(vocab, unk_id=0))
        data = json.loads(tokenizer.to_str())
        start, _, guide, _, positions, maps = vocabulary(data, {"a": "イロドリ", "b": "イロドリ"}, {"A": "イロ"})
        self.assertEqual(start, 6)
        self.assertEqual(guide, [4, 5, 4])
        self.assertEqual(maps["names"]["a"], maps["names"]["b"])
        self.assertEqual(positions, {"イロドリ": [6, 7], "イロ": [8]})
        more = json.loads(json.dumps(data))
        _, _, _, _, _, extra = vocabulary(more, {"b a": "ドリイロ"}, {}, offset=len(guide))
        merged = Tokenizer.from_str(json.dumps(more))
        self.assertEqual(merged.encode(maps["names"]["a"]).ids, [6, 7])
        self.assertEqual(merged.encode(extra["names"]["b a"]).ids, [9, 10])
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "base", Path(d) / "trial"
            (src / "tokenizer").mkdir(parents=True)
            tokenizer.save(str(src / "tokenizer/tokenizer.json"))
            meta = {"config_json": json.dumps({"text_vocab_size": 6, "caption_vocab_size": 6}),
                    "text_encoder_config_json": json.dumps({"vocab_size": 6})}
            old = np.arange(12, dtype=np.float32).reshape(6, 2)
            new = np.ones((3, 2), dtype=np.float32)
            save_file({KEY: old}, src / "model.safetensors", metadata=meta)
            export_extended(src, out, data, new)
            after = Tokenizer.from_file(str(out / "tokenizer/tokenizer.json"))
            self.assertEqual(after.encode("aAイロドリ").ids, tokenizer.encode("aAイロドリ").ids)
            self.assertEqual(after.encode(maps["names"]["a"]).ids, [6, 7])
            self.assertEqual(after.encode(maps["symbols"]["A"]).ids, [8])
            np.testing.assert_array_equal(load_file(out / "model.safetensors")[KEY], np.vstack([old, new]))
            with self.assertRaises(ValueError):
                export_extended(src, Path(d) / "bad", data, new[:2])
