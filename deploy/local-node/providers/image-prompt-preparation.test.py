"""Prompt preservation and the temporary CPU backend boundary without real weights."""
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("preparation", Path(__file__).with_name("image-prompt-preparation.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def answer(prompt, reason="stop"):
    return {"choices": [{"finish_reason": reason, "message": {"content": json.dumps({"prompt": prompt})}}]}


class PreparationTest(unittest.TestCase):
    def test_english_and_detailed_mixed_ui_captions_are_not_rewritten(self):
        for text in ("An anime illustration.", 'Create a text editor UI with menus 「ファイル」「編集」 and readable text.'):
            self.assertFalse(module.needs_translation(text))
            with patch.object(module.subprocess, "Popen") as launch:
                self.assertEqual(module.PromptPreparer({}, threading.Event(), lambda: 0).prepare(text), text)
                launch.assert_not_called()
        self.assertTrue(module.needs_translation("悟空とセルが戦う場面。文字なし。"))

    def test_quoted_japanese_and_code_are_restored_verbatim(self):
        text = '看板に「日本語」と "Hello"。コードは ```ts\nconst n = 1;\n```'
        protected, literals = module.protect_literals(text)
        self.assertNotIn("日本語", protected)
        prompt = "A sign and a code sample: " + ", ".join(literals)
        decoded = module.decode_caption(answer(prompt), literals)
        for literal in literals.values():
            self.assertIn(literal, decoded)

    def test_missing_duplicate_or_invented_literal_is_rejected(self):
        _, literals = module.protect_literals('看板「保存」')
        key = next(iter(literals))
        for output in ("A sign", f"A sign {key} {key}", f"A sign {key} LARM_LITERAL_9999"):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                module.decode_caption(answer(output), literals)
        with self.assertRaises(RuntimeError):
            module.decode_caption(answer("A cat LARM_LITERAL_"), {})

    def test_incomplete_non_english_or_malformed_result_is_rejected(self):
        for value in (answer("A cat", "length"), answer("猫の絵"), answer(""), answer("x" * 8193),
                      {"choices": []}, {"choices": [{"finish_reason": "stop", "message": {"content": "not json"}}]}):
            with self.subTest(value=str(value)[:60]), self.assertRaises(RuntimeError):
                module.decode_caption(value, {})

    def test_cpu_only_backend_exits_before_return_and_keeps_prompt_out_of_command(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"engine": str(Path(directory) / "engine"), "model": str(Path(directory) / "model"), "timeoutSeconds": 5}
            for field in ("engine", "model"):
                Path(config[field]).touch()
            child = Mock()
            child.poll.return_value = None
            health, response = Mock(), Mock()
            health.__enter__ = Mock(return_value=Mock(status=200))
            health.__exit__ = Mock(return_value=False)
            response.__enter__ = Mock(return_value=Mock(read=Mock(return_value=json.dumps(answer("A cat.")).encode())))
            response.__exit__ = Mock(return_value=False)
            with patch.object(module.subprocess, "Popen", return_value=child) as launch, \
                    patch.object(module.urllib.request, "urlopen", side_effect=[health, response]) as request:
                self.assertEqual(module.PromptPreparer(config, threading.Event(), lambda: 90 * 1024**3).prepare("猫の絵"), "A cat.")
                command = launch.call_args.args[0]
                self.assertEqual(command[command.index("-dev") + 1], "none")
                self.assertEqual(command[command.index("-ngl") + 1], "0")
                self.assertNotIn("猫の絵", command)
                body = json.loads(request.call_args.args[0].data)
                self.assertNotIn("LARM_LITERAL_", body["messages"][0]["content"])
            child.terminate.assert_called_once()
            child.wait.assert_called_once()


if __name__ == "__main__":
    unittest.main()
