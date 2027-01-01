import asyncio
import io
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from src.runtime import Runtime
from src.test_tokens import APP, FRESH, NEW, NOW, OLD, SECRET, info
from src.tokens import FacebookTokens, exchange, run, save_token


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".env.test-")
        self.path = Path(self.enterContext(directory)) / ".env"
        self.original = (f"IG_LOGIN=facebook\nIG_USER_ID=456\nMETA_APP_ID={APP}\n"
                         f"IG_ACCESS_TOKEN={OLD}\nMCP_HOST=test.local\n").encode()
        self.path.write_bytes(self.original)
        self.path.chmod(0o600)
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.headers = []
        self.checked = []
        self.rotated = asyncio.Event()

        def respond(request):
            if request.url.path.endswith("/debug_token"):
                value = request.url.params["input_token"]
                self.checked.append(value)
                if value == NEW:
                    self.rotated.set()
                return httpx.Response(200, json={"data": info(1 if value == FRESH else 60)})
            if request.url.path.endswith("/oauth/access_token"):
                return httpx.Response(200, json={"access_token": NEW})
            self.headers.append(request.headers["Authorization"])
            if request.url.path.endswith("/456"):
                return httpx.Response(200, json={"id": "456", "username": "demo"})
            if request.url.path.endswith("/456/media"):
                return httpx.Response(200, json={"data": []})
            raise AssertionError(request.url.path)

        self.respond = respond
        self.client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    async def test_exchange_reloads_existing_graph_monitor_and_next_start(self):
        runtime = Runtime(self.client, self.path)
        graph = runtime.graph
        admin = FacebookTokens(self.client, APP, SECRET)
        with self.assertLogs("uvicorn.error", logging.INFO) as logs:
            async with runtime.running(http=True, interval=0.01):
                await graph.mine(1, None)
                self.assertEqual(self.headers, ["Bearer " + OLD] * 2)
                await asyncio.sleep(0)
                self.assertEqual(self.checked, [OLD])
                await exchange(admin, FRESH, "456", self.path, self.original, now=NOW)
                self.rotated.clear()
                self.checked.clear()
                await asyncio.wait_for(self.rotated.wait(), 1)
                self.assertEqual(self.checked, [NEW])
                await graph.mine(1, None)
                self.assertEqual(self.headers[-2:], ["Bearer " + NEW] * 2)
            await Runtime(self.client, self.path).graph.mine(1, None)
            self.assertEqual(self.headers[-2:], ["Bearer " + NEW] * 2)
        self.assertFalse(any(secret in str(logs.output) for secret in (OLD, NEW, FRESH, SECRET)))
        self.assertFalse(any(t.get_name().startswith("instagram-") for t in asyncio.all_tasks()))

    async def test_bad_or_missing_file_preserves_token_and_recovers(self):
        runtime = Runtime(self.client, self.path)
        with self.assertLogs("uvicorn.error", logging.WARNING):
            for change in (None, b"OTHER=1\n", self.original.replace(OLD.encode(), b"bad token")):
                if change is None:
                    self.path.unlink()
                else:
                    self.path.write_bytes(change)
                    self.path.chmod(0o600)
                runtime.reload()
                await runtime.graph.mine(1, None)
                self.assertEqual(self.headers[-1], "Bearer " + OLD)
        self.path.write_bytes(self.original.replace(OLD.encode(), NEW.encode()))
        runtime.reload()
        await runtime.graph.mine(1, None)
        self.assertEqual(self.headers[-1], "Bearer " + NEW)

    async def test_stdio_switches_without_daily_monitor(self):
        runtime = Runtime(self.client, self.path)
        async with runtime.running(http=False, interval=0.01):
            save_token(self.path, self.original, NEW)
            async with asyncio.timeout(1):
                while self.headers[-1:] != ["Bearer " + NEW]:
                    await asyncio.sleep(0.01)
                    await runtime.graph.mine(1, None)
        self.assertEqual(self.checked, [])

    async def test_admin_command_without_stored_secret(self):
        output = io.StringIO()
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        with (patch("src.tokens.httpx.AsyncClient", return_value=client),
              patch("src.tokens.time.time", return_value=NOW),
              patch("sys.stdin.isatty", return_value=True),
              patch("getpass.getpass", side_effect=[SECRET, FRESH]),
              patch("sys.stdout", output)):
            await run("exchange", self.path)
        self.assertEqual(self.path.read_bytes(), self.original.replace(OLD.encode(), f"'{NEW}'".encode()))
        self.assertFalse(any(s in output.getvalue() for s in (SECRET, FRESH, NEW)))

    async def test_public_mode_and_reenable(self):
        runtime = Runtime(self.client, self.path)
        self.path.write_bytes(self.original.replace(OLD.encode(), b""))
        self.assertTrue(runtime.reload())
        with self.assertRaisesRegex(ValueError, "IG_ACCESS_TOKEN"):
            await runtime.graph.mine(1, None)
        self.assertEqual(self.headers, [])
        self.path.write_bytes(self.original)
        self.assertTrue(runtime.reload())
        await runtime.graph.mine(1, None)
        self.assertEqual(self.headers[-1], "Bearer " + OLD)

    async def test_file_login_and_token_take_precedence_over_old_environment(self):
        with patch.dict("os.environ", {"IG_LOGIN": "instagram", "IG_ACCESS_TOKEN": "stale"}):
            runtime = Runtime(self.client, self.path)
            self.assertEqual(runtime.graph.login, "facebook")
            await runtime.graph.mine(1, None)
            self.assertEqual(self.headers, ["Bearer " + OLD] * 2)

    async def test_empty_login_uses_same_default_on_reload_and_start(self):
        original = b"IG_LOGIN=\nIG_ACCESS_TOKEN=old-private\n"
        self.path.write_bytes(original)
        runtime = Runtime(self.client, self.path)
        save_token(self.path, original, NEW)
        self.assertTrue(runtime.reload())
        self.assertEqual(runtime.graph.login, "instagram")
        self.assertEqual(runtime.graph.access_token, NEW)

    async def test_removed_credentials_cannot_switch_to_another_account(self):
        runtime = Runtime(self.client, self.path)
        with self.assertLogs("uvicorn.error", logging.WARNING):
            for name in (b"IG_LOGIN", b"IG_USER_ID", b"META_APP_ID"):
                updated = b"\n".join(line for line in self.original.splitlines() if not line.startswith(name))
                self.path.write_bytes(updated.replace(OLD.encode(), NEW.encode()))
                self.assertFalse(runtime.reload())
                self.assertEqual(runtime.graph.access_token, OLD)

    async def test_invalid_facebook_token_rejected_on_reload_and_start(self):
        runtime = Runtime(self.client, self.path)
        self.path.write_bytes(self.original.replace(OLD.encode(), b"bad#token"))
        with self.assertLogs("uvicorn.error", logging.WARNING):
            self.assertFalse(runtime.reload())
        with self.assertRaises(ValueError):
            Runtime(self.client, self.path)

    async def test_hourly_collection_is_opt_in_and_stops_with_server(self):
        directory = self.path.parent / "state"
        with patch.dict("os.environ", {"IG_DATA_DIR": str(directory)}):
            runtime = Runtime(self.client, self.path)
            async with runtime.running(http=True):
                await asyncio.sleep(0)
            self.assertEqual(self.headers, [])
            self.path.write_bytes(self.original + b"IG_TRACK_VIEWS=1\n")
            observed = asyncio.Event()

            def respond(request):
                if request.url.path.endswith("/456/media"):
                    return httpx.Response(200, json={"data": [
                        {"media_type": "VIDEO", "id": "91", "username": "demo",
                         "permalink": "https://www.instagram.com/reel/Clip/"}]})
                if request.url.path.endswith("/91/insights"):
                    observed.set()
                    return httpx.Response(200, json={"data": [{"name": "views", "values": [{"value": 8}]}]})
                return self.respond(request)

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                runtime = Runtime(client, self.path)
                async with runtime.running(http=True):
                    async with asyncio.timeout(2):
                        await observed.wait()
            self.assertEqual(runtime.history.observe("91", None).points[0].views, 8)
            self.assertFalse(any(t.get_name().startswith("instagram-") for t in asyncio.all_tasks()))
