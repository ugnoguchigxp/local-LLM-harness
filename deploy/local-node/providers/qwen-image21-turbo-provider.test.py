"""Provider failure handling and durable artifact contract without GPU inference."""
import base64
import importlib.util
import io
import json
import sqlite3
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("turbo_provider", Path(__file__).with_name("qwen-image21-turbo-provider.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TurboProviderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.provider = module.Provider(["unused", "--listen-port", "18291"], "http://127.0.0.1:18291", Path(self.temp.name))
        self.provider.child = Mock()
        self.provider.child.poll.return_value = None

    def completed_image(self, size=(512, 512)):
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", size, "#125798").save(stream, format="PNG")
        return {"status": "completed", "result": {"images": [{"b64_json": base64.b64encode(stream.getvalue()).decode()}]}}

    def install_job(self, result):
        self.provider.request = Mock(side_effect=[{"poll_url": "/sdcpp/v1/img_gen/test"}, result])

    def test_rejects_model_schedule_and_invalid_types_before_submission(self):
        self.provider.request = Mock()
        invalid = [{"model": "qwen-image-2.1"}, {"steps": 40}, {"steps": True}, {"seed": True}, {"seed": 2**53}, {"reference": "anything"}]
        invalid.extend({axis: value} for axis in ("width", "height")
            for value in (99, 2049, 4096, 100.5, True, "1200", None))
        for override in invalid:
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.provider.generate({"prompt": "A photo", **override})
        self.provider.request.assert_not_called()

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_artifact_saved_with_matching_dimensions_hash_and_revision(self, _available):
        import hashlib
        self.install_job(self.completed_image())
        result = self.provider.generate({"prompt": "A photo", "format": "png", "seed": 42})
        artifact = result["artifact"]
        metadata_path = next(Path(self.temp.name).rglob("metadata.json"))
        metadata = json.loads(metadata_path.read_text())
        content = metadata_path.with_name(metadata["file"]).read_bytes()
        self.assertEqual(artifact["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(metadata["modelRevision"], module.MODEL_REVISION)
        self.assertEqual((artifact["width"], artifact["height"], artifact["steps"], artifact["seed"]), (512, 512, 8, 42))
        self.assertEqual(metadata_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(artifact["contentUrl"], f'/v1/image-artifacts/{artifact["id"]}/content')
        self.assertFalse(self.provider.generation_lock.locked())
        with sqlite3.connect(Path(self.temp.name) / "generation.sqlite3") as db:
            record = json.loads(db.execute("SELECT record_json FROM image_generations WHERE artifact_id=?", (artifact["id"],)).fetchone()[0])
        self.assertEqual(record["request"], {"prompt": "A photo", "format": "png", "seed": 42})
        self.assertEqual(record["inference"]["prompt"], "A photo")
        self.assertEqual(record["inference"]["sigmas"], module.SIGMAS)
        self.assertEqual(record["artifactSha256"], artifact["sha256"])

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_history_is_committed_before_artifact_publication(self, _available):
        self.install_job(self.completed_image())
        self.provider.command = ["/outside/bin/sd-server", "--diffusion-model", "/models/model-Q8_0.gguf",
            "--llm", "/models/encoder-Q4_K_M.gguf", "--vae", "/models/vae.safetensors"]
        rename = module.os.rename
        prompt = "  猫の絵\n'quoted'; DROP TABLE image_generations; --  "
        def publish(stage, directory):
            self.assertFalse(directory.exists())
            with sqlite3.connect(Path(self.temp.name) / "generation.sqlite3") as db:
                saved = json.loads(db.execute("SELECT record_json FROM image_generations WHERE artifact_id=?", (directory.name,)).fetchone()[0])
            self.assertEqual(saved["request"]["prompt"], prompt)
            self.assertEqual(saved["inference"]["prompt"], prompt)
            self.assertEqual(saved["runtime"], {"engine": "sd-server", "diffusionModelFile": "model-Q8_0.gguf",
                "textEncoderFile": "encoder-Q4_K_M.gguf", "vaeFile": "vae.safetensors"})
            rename(stage, directory)
        with patch.object(module.os, "rename", side_effect=publish):
            self.provider.generate({"prompt": prompt})
        self.assertEqual((Path(self.temp.name) / "generation.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_unwritable_history_prevents_submission(self):
        (Path(self.temp.name) / "generation.sqlite3").mkdir()
        self.provider.request = Mock()
        with self.assertRaises(OSError):
            self.provider.generate({"prompt": "A cat"})
        self.provider.request.assert_not_called()
        self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_internal_high_resolution_and_translated_prompt_are_recorded_without_changing_request(self, _available):
        self.provider.minimum_generation_area = 2048**2
        self.provider.maximum_generation_edge = 2048
        self.provider.prompt_preparer = Mock()
        self.provider.prompt_preparer.config = {"model": "/models/translator.gguf", "modelSha256": "a" * 64, "engineRevision": "b" * 40}
        self.provider.prompt_preparer.prepare.return_value = "An English image caption."
        self.install_job(self.completed_image((2048, 2048)))
        request = {"prompt": "元の日本語の依頼", "width": 512, "height": 512, "format": "png"}
        result = self.provider.generate(request)
        self.assertEqual((result["artifact"]["width"], result["artifact"]["height"]), (512, 512))
        with sqlite3.connect(Path(self.temp.name) / "generation.sqlite3") as db:
            record = json.loads(db.execute("SELECT record_json FROM image_generations").fetchone()[0])
        self.assertEqual(record["request"], request)
        self.assertEqual(record["inference"]["prompt"], "An English image caption.")
        self.assertEqual((record["inference"]["width"], record["inference"]["height"]), (2048, 2048))
        self.assertEqual(record["runtime"]["promptPreparationModelFile"], "translator.gguf")

    def test_internal_resolution_policy_bounds_panorama_and_keeps_large_output(self):
        self.provider.minimum_generation_area = 2048**2
        self.provider.maximum_generation_edge = 2048
        self.provider.alignment = 64
        for width, height, expected in ((512, 512, (2048, 2048)), (100, 1280, (192, 2048)),
                (1280, 100, (2048, 192)), (2048, 1536, (2048, 1536)), (2048, 2048, (2048, 2048))):
            self.assertEqual(self.provider.engine_dimensions(width, height), expected)

    def test_failed_preparation_never_submits_diffusion_or_publishes_an_artifact(self):
        self.provider.prompt_preparer = Mock()
        self.provider.prompt_preparer.prepare.side_effect = RuntimeError("translation failed")
        self.provider.request = Mock()
        with self.assertRaisesRegex(RuntimeError, "translation failed"):
            self.provider.generate({"prompt": "日本語の依頼"})
        self.provider.request.assert_not_called()
        self.assertEqual(list(Path(self.temp.name).rglob("metadata.json")), [])
        self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_database_write_failure_does_not_publish_an_image(self, _available):
        self.install_job(self.completed_image())
        db = module.open_generation_history(Path(self.temp.name))
        failing = Mock(wraps=db)
        failing.execute.side_effect = sqlite3.OperationalError("disk full")
        with patch.object(module, "open_generation_history", return_value=failing):
            with self.assertRaises(sqlite3.OperationalError):
                self.provider.generate({"prompt": "A cat"})
        self.assertEqual(list(Path(self.temp.name).rglob("metadata.json")), [])
        self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_failed_publication_removes_the_committed_record_and_stage(self, _available):
        self.install_job(self.completed_image())
        with patch.object(module.os, "rename", side_effect=OSError("publish failed")):
            with self.assertRaisesRegex(OSError, "publish failed"):
                self.provider.generate({"prompt": "A cat"})
        self.assertEqual(list(Path(self.temp.name).rglob("metadata.json")), [])
        with sqlite3.connect(Path(self.temp.name) / "generation.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM image_generations").fetchone()[0], 0)
        self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_arbitrary_sizes_align_engine_input_and_preserve_exact_saved_dimensions(self, _available):
        import hashlib
        from PIL import Image
        for width, height, engine_size in ((100, 100, (128, 128)), (100, 1280, (128, 1280)),
                (1280, 100, (1280, 128)), (1200, 777, (1216, 800)), (1280, 1280, (1280, 1280))):
            for output_format in ("png", "webp"):
                with self.subTest(width=width, height=height, format=output_format):
                    self.install_job(self.completed_image(engine_size))
                    result = self.provider.generate({"prompt": "A photo", "width": width,
                        "height": height, "format": output_format})
                    submitted = self.provider.request.call_args_list[0].args[1]
                    self.assertEqual((submitted["width"], submitted["height"]), engine_size)
                    artifact = result["artifact"]
                    metadata_path = next(Path(self.temp.name).rglob(f'{artifact["id"]}/metadata.json'))
                    metadata = json.loads(metadata_path.read_text())
                    target = metadata_path.with_name(metadata["file"])
                    with Image.open(target) as saved:
                        self.assertEqual(saved.size, (width, height))
                        self.assertEqual(saved.format.lower(), output_format)
                    self.assertEqual((artifact["width"], artifact["height"]), (width, height))
                    self.assertEqual((metadata["width"], metadata["height"]), (width, height))
                    self.assertEqual(artifact["sha256"], hashlib.sha256(target.read_bytes()).hexdigest())
                    self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_unexpected_engine_dimensions_are_not_hidden_by_resize(self, _available):
        self.install_job(self.completed_image((1200, 777)))
        with self.assertRaisesRegex(RuntimeError, "unexpected image dimensions"):
            self.provider.generate({"prompt": "A photo", "width": 1200, "height": 777})
        self.assertEqual(list(Path(self.temp.name).rglob("metadata.json")), [])
        self.assertFalse(self.provider.generation_lock.locked())

    @patch.object(module, "available_bytes", return_value=64 * 1024**3)
    def test_bad_dimensions_and_failed_jobs_never_publish_an_artifact(self, _available):
        for result in (self.completed_image((768, 768)), {"status": "failed"}):
            self.install_job(result)
            with self.assertRaises(RuntimeError):
                self.provider.generate({"prompt": "A photo"})
            self.assertFalse(self.provider.generation_lock.locked())
        self.assertEqual(list(Path(self.temp.name).rglob("metadata.json")), [])

    @patch.object(module, "available_bytes", return_value=15 * 1024**3)
    def test_memory_floor_terminates_engine_and_releases_lock(self, _available):
        self.provider.request = Mock(return_value={"poll_url": "/sdcpp/v1/img_gen/test"})
        with self.assertRaisesRegex(RuntimeError, "memory floor"):
            self.provider.generate({"prompt": "A photo"})
        self.provider.child.terminate.assert_called_once()
        self.assertFalse(self.provider.generation_lock.locked())

    def test_engine_poll_urls_cannot_target_another_origin(self):
        for url in ("http://example.com/", "//example.com/v1/", "/private", "/v1/test?redirect=1"):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                self.provider.request(url)

    def test_occupied_engine_port_is_not_taken_over(self):
        self.provider.child = None
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.provider.endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}"
            with self.assertRaises(OSError):
                self.provider.start()
        self.assertIsNone(self.provider.child)

    @patch.object(module.subprocess, "Popen")
    def test_restart_accepts_closed_engine_connections_in_time_wait(self, popen):
        # The server actively closes a real TCP connection, leaving its port
        # in TIME_WAIT. A stopped worker must be restartable immediately.
        with socket.socket() as listener:
            # Match cpp-httplib's Linux listener, which uses REUSEPORT
            # instead of REUSEADDR.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            address = listener.getsockname()
            with socket.create_connection(address) as client:
                accepted, _ = listener.accept()
                accepted.close()
                self.assertEqual(client.recv(1), b"")
        self.provider.endpoint = f"http://127.0.0.1:{address[1]}"
        self.provider.ready = Mock(return_value=True)
        self.provider.start()
        popen.assert_called_once_with(self.provider.command)
        self.assertNotEqual(self.provider.endpoint, f"http://127.0.0.1:{address[1]}")
        self.assertTrue(self.provider.endpoint.endswith(":" + self.provider.command[-1]))

    @patch.object(module.subprocess, "Popen")
    def test_audio_time_wait_cannot_break_the_native_reuseport_listener(self, popen):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            address = listener.getsockname()
            with socket.create_connection(address) as client:
                accepted, _ = listener.accept()
                accepted.close()
                self.assertEqual(client.recv(1), b"")
        # Reproduce the actual socket option mismatch without loading a model.
        with socket.socket() as native:
            native.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            with self.assertRaises(OSError):
                native.bind(address)
        self.provider.endpoint = f"http://127.0.0.1:{address[1]}"
        self.provider.ready = Mock(return_value=True)
        self.provider.start()
        port = int(self.provider.command[-1])
        self.assertNotEqual(port, address[1])
        with socket.socket() as native:
            native.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            native.bind(("127.0.0.1", port))
        self.assertEqual(self.provider.endpoint, f"http://127.0.0.1:{port}")

    @patch.object(module.subprocess, "Popen")
    def test_native_exit_including_zero_fails_startup_with_exit_status(self, popen):
        self.provider.ready = Mock(return_value=False)
        for status in (0, 1, -9):
            popen.return_value.poll.return_value = status
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, f"exit={status}"):
                self.provider.start()


if __name__ == "__main__":
    unittest.main()
