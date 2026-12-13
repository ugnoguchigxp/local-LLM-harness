import asyncio
import unittest
from docling_lifecycle import Lifecycle


class RetirementTest(unittest.TestCase):
    def test_retirement_precedes_admission_and_activity(self):
        calls = []
        async def app(*args):
            calls.append("upstream")
        lifecycle = Lifecycle(app, "x" * 40, lambda: (0, 0, 0))
        async def run():
            for method in ("GET", "POST", "DELETE"):
                messages = []
                async def send(message):
                    messages.append(message)
                await lifecycle({"type": "http", "method": method, "path": "/api/wiki/catalog"}, None, send)
                self.assertEqual(messages[0]["status"], 410)
                self.assertEqual(lifecycle.active, 0)
        asyncio.run(run())
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
