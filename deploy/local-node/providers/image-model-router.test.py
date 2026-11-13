"""Selection, validation, isolation and cleanup without loading any model weights."""
import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("image_router", Path(__file__).with_name("image-model-router.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ImageRouterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "models.json"
        self.config = json.loads((Path(__file__).resolve().parents[3] / "config/local-node/image-models.json").read_text())
        self.available = patch.object(module.native, "available_bytes", return_value=90 * 1024**3)
        self.available.start()
        self.addCleanup(self.available.stop)

    def router(self, factory=None):
        self.path.write_text(json.dumps(self.config))
        router = module.ImageModelRouter(self.path, self.root, 18095, factory or Mock())
        router.start()
        return router

    def test_only_selected_model_starts_and_closes_before_success(self):
        for name in (None, "minimax-h3-image", "qwen-image-2.1-turbo"):
            factory, provider = Mock(), Mock()
            factory.return_value = provider
            provider.generate.return_value = {"status": "succeeded"}
            router = self.router(factory)
            request = {"prompt": "A cat", **({"model": name} if name else {})}
            factory.assert_not_called()
            self.assertTrue(router.ready())
            self.assertEqual(router.generate(request), {"status": "succeeded"})
            self.assertEqual(factory.call_args.args[0], name or "minimax-h3-image")
            provider.start.assert_called_once()
            provider.generate.assert_called_once_with(request)
            provider.close.assert_called_once()
            self.assertFalse(router.ready())
            self.assertFalse(router.generation_lock.locked())
            with self.assertRaisesRegex(RuntimeError, "one generation"):
                router.generate(request)
            self.assertEqual(provider.generate.call_count, 1)

    def test_primary_comes_from_configuration(self):
        self.config["defaultModel"] = "qwen-image-2.1-turbo"
        factory = Mock()
        self.router(factory).generate({"prompt": "A cat", "steps": 8})
        self.assertEqual(factory.call_args.args[0], "qwen-image-2.1-turbo")

    def test_retired_model_or_crossed_schedule_never_opens_assets(self):
        for invalid in ({"model": "flux-3-image-klein"}, {"model": []}, {"steps": 8},
                {"model": "qwen-image-2.1-turbo", "steps": 6}, {"width": 99}, {"steps": True}):
            factory = Mock()
            router = self.router(factory)
            with self.assertRaises(ValueError):
                router.generate({"prompt": "A cat", **invalid})
            factory.assert_not_called()
            self.assertFalse(router.generation_lock.locked())

    def test_secondary_assets_are_not_required_for_primary_and_missing_selected_never_falls_back(self):
        self.config["models"].pop("qwen-image-2.1-turbo")
        factory = Mock()
        self.router(factory).generate({"prompt": "A cat"})
        self.assertEqual(factory.call_args.args[0], "minimax-h3-image")
        factory.reset_mock()
        with self.assertRaises(module.ImageModelUnavailableError):
            self.router(factory).generate({"prompt": "A cat", "model": "qwen-image-2.1-turbo"})
        factory.assert_not_called()
        with self.assertRaises(module.ImageModelUnavailableError):
            module.make_provider("minimax-h3-image", {**self.config["models"]["minimax-h3-image"], "engine": str(self.root / "missing")}, self.root, 18095)

    def test_generation_failure_closes_only_selected_backend_without_fallback(self):
        factory, provider = Mock(), Mock()
        factory.return_value = provider
        provider.generate.side_effect = RuntimeError("engine failed")
        router = self.router(factory)
        with self.assertRaisesRegex(RuntimeError, "engine failed"):
            router.generate({"prompt": "A cat"})
        factory.assert_called_once()
        provider.close.assert_called_once()
        self.assertFalse(router.generation_lock.locked())

    def test_memory_preflight_blocks_before_factory(self):
        router = self.router()
        with patch.object(module.native, "available_bytes", return_value=47 * 1024**3):
            with self.assertRaises(module.ImageMemoryUnavailableError):
                router.generate({"prompt": "A cat"})
        router.factory.assert_not_called()

    def test_concurrent_request_cannot_replace_active_backend(self):
        router = self.router()
        router.generation_lock.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "busy"):
                router.generate({"prompt": "A cat"})
            router.factory.assert_not_called()
        finally:
            router.generation_lock.release()

    def test_failure_codes_cross_real_worker_http_boundary(self):
        for code, error in (("image_model_unavailable", module.ImageModelUnavailableError("assets unavailable")),
                ("image_resource_exhausted", module.ImageMemoryUnavailableError("insufficient memory"))):
            factory = Mock(side_effect=error)
            router = self.router(factory)
            handler = type("TestHandler", (module.native.Handler,), {"provider": router, "log_message": lambda *args: None})
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/generations", data=json.dumps({"prompt": "A cat"}).encode())
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request, timeout=2)
                self.assertEqual(raised.exception.code, 503)
                self.assertEqual(json.load(raised.exception)["error"], code)
            finally:
                router.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_invalid_primary_configuration_fails_before_acceptance(self):
        self.config["models"].pop("minimax-h3-image")
        with self.assertRaises(ValueError):
            self.router()


if __name__ == "__main__":
    unittest.main()
