from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "testing" / "harness" / "mock_server.py"
KEY = "mock-regression-key"


class MockServerContractTests(unittest.TestCase):
    TEST_CATEGORY = "integration"

    def test_bad_requests_return_400_and_backend_keeps_serving_sse(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tmp", prefix="mock-http-") as temp:
            key_file = Path(temp) / "mock-key.txt"
            key_file.write_text(KEY, encoding="ascii")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [sys.executable, "-B", str(SERVER), "--port", str(port),
                 "--api-key-file", str(key_file), "--cache-type-k", "q8_0", "--metrics", "--spec-type"],
                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )

            def request(path: str, payload=None, *, key=KEY):
                body = None if payload is None else json.dumps(payload).encode()
                headers = {} if key is None else {"Authorization": f"Bearer {key}"}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                req = Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers)
                try:
                    with urlopen(req, timeout=2) as response:
                        return response.status, response.read().decode()
                except HTTPError as exc:
                    return exc.code, exc.read().decode()

            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        status, _ = request("/health")
                        break
                    except (URLError, TimeoutError):
                        if process.poll() is not None:
                            self.fail("mock server exited before becoming ready")
                        if time.monotonic() >= deadline:
                            self.fail("mock server did not become ready")
                        time.sleep(0.05)
                self.assertEqual(status, 200)
                self.assertEqual(request("/health", key=None)[0], 401)
                self.assertIn("0\n", request("/metrics")[1])

                for malformed in (
                    {"messages": [{"role": "user", "content": "Reply with OK."}]},
                    {"messages": [] , "cache_prompt": True},
                    {"messages": "not-an-array", "cache_prompt": True},
                ):
                    status, raw = request("/v1/chat/completions", malformed)
                    self.assertEqual(status, 400, raw)
                    self.assertIn("invalid_request_error", raw)

                unsupported = {"messages": [{"role": "user", "content": "Tell me a joke."}],
                               "cache_prompt": True}
                status, raw = request("/v1/chat/completions", unsupported)
                self.assertEqual(status, 400, raw)
                self.assertIn("unsupported text request", raw)

                registry = "BEGIN REGISTRY\n" + "\n".join(f"module-{i:03d} | record" for i in range(300))
                registry += "\nEND REGISTRY\nretrieve_1: read the matching digest"
                missing_seed = {"messages": [{"role": "user", "content": registry}],
                                "cache_prompt": True}
                status, raw = request("/v1/chat/completions", missing_seed)
                self.assertEqual(status, 400, raw)
                self.assertIn("integer seed", raw)
                self.assertIn("draft_tokens_total 0", request("/metrics")[1])
                self.assertIn("accepted_tokens_total 0", request("/metrics")[1])

                good = {"messages": [{"role": "user", "content": "Reply with OK."}],
                        "cache_prompt": True, "stream": True}
                status, stream = request("/v1/chat/completions", good)
                self.assertEqual(status, 200)
                self.assertIn('"content": "OK"', stream)
                self.assertIn("data: [DONE]", stream)
                metrics = request("/metrics")[1]
                self.assertIn("draft_tokens_total 1", metrics)
                self.assertIn("accepted_tokens_total 1", metrics)

                multi_turn = {
                    "messages": [
                        {"role": "user", "content": registry},
                        {"role": "assistant", "content": "{}"},
                        {"role": "user", "content": "retrieve_1: answer from the registry"},
                    ],
                    "cache_prompt": True, "stream": True, "seed": 137,
                }
                status, stream = request("/v1/chat/completions", multi_turn)
                self.assertEqual(status, 200, stream)
                self.assertIn("retrieve_1", stream)
                self.assertIn("data: [DONE]", stream)
                self.assertEqual(request("/health")[0], 200)
                self.assertIsNone(process.poll(), "bad requests must not terminate the mock backend")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                stderr = process.stderr.read() if process.stderr else ""
                if process.stderr:
                    process.stderr.close()
                self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()
