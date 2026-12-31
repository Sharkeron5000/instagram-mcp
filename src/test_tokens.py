import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from dotenv import dotenv_values

from src.Repositories.api.facebook_tokens import FacebookTokens, TokenError
from src.runtime import Runtime
from src.tokens import check_once, exchange, monitor

NOW = 1_800_000_000
DAY = 86400
APP = "123"
OLD = "old-private"
SECRET = "app-secret"
FRESH = "fresh-private"
NEW = "new-private"


def info(days, **updates):
    return dict({"app_id": APP, "user_id": "42", "type": "USER", "is_valid": True,
                 "scopes": ["instagram_basic", "instagram_manage_insights", "pages_read_engagement"],
                 "expires_at": NOW + days * DAY, "data_access_expires_at": NOW + 90 * DAY}, **updates)


class TokenTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tokens = {OLD: info(5), FRESH: info(1, expires_at=NOW + 3600), NEW: info(60)}
        self.requests = []
        self.account = "456"
        self.reject_developer = False

        def respond(request):
            self.requests.append(request)
            if request.url.path.endswith("/debug_token"):
                token = request.url.params["input_token"]
                if self.reject_developer and request.headers.get("Authorization") == "Bearer " + NEW:
                    return httpx.Response(403, json={"error": {"message": NEW}})
                return httpx.Response(200, json={"data": self.tokens[token]})
            if request.url.path.endswith("/oauth/access_token"):
                return httpx.Response(200, json={"access_token": NEW})
            if request.url.path.endswith("/456"):
                return httpx.Response(200, json={"id": self.account, "username": "demo"})
            raise AssertionError(request.url.path)

        self.client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.admin = FacebookTokens(self.client, APP, SECRET)
        self.server = FacebookTokens(self.client, APP)
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".env.test-")
        self.path = Path(self.enterContext(tmp)) / ".env"
        self.orig = f"# original\nIG_ACCESS_TOKEN={OLD}\nMETA_APP_SECRET={SECRET}\n"
        self.path.write_text(self.orig)
        self.path.chmod(0o600)

    async def test_earlier_data_access_expiry_warns(self):
        self.tokens[OLD] = info(60, data_access_expires_at=NOW + 2 * DAY)
        with self.assertLogs("uvicorn.error", logging.INFO) as logs:
            await check_once(self.server, OLD, now=NOW)
        self.assertEqual(logs.records[0].levelno, logging.WARNING)
        self.assertNotIn(OLD, str(logs.output))
        self.assertEqual(self.requests[0].headers["Authorization"], "Bearer " + OLD)

    async def test_healthy_without_data_deadline(self):
        self.tokens[OLD] = info(40, data_access_expires_at=0)
        with self.assertLogs("uvicorn.error", logging.INFO) as logs:
            await check_once(self.server, OLD, now=NOW)
        self.assertEqual(logs.records[0].levelno, logging.INFO)

    async def test_server_runs_once_on_start_and_stops(self):
        env = {"IG_LOGIN": "facebook", "IG_ACCESS_TOKEN": OLD, "META_APP_ID": APP,
               "META_APP_SECRET": SECRET}
        with patch.dict("os.environ", env, clear=True), self.assertLogs("uvicorn.error", logging.INFO):
            async with Runtime(self.client, None).running(http=True):
                await asyncio.sleep(0)
                tasks = [t for t in asyncio.all_tasks() if t.get_name() == "facebook-token-monitor"]
                self.assertEqual(len(tasks), 1)
            self.assertTrue(tasks[0].cancelled())
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].headers["Authorization"], "Bearer " + OLD)

    async def test_no_monitor_for_instagram_or_public_mode(self):
        for env in ({"IG_LOGIN": "instagram", "IG_ACCESS_TOKEN": OLD, "META_APP_ID": APP},
                    {"IG_LOGIN": "facebook", "META_APP_ID": APP}):
            with patch.dict("os.environ", env, clear=True):
                async with Runtime(self.client, None).running(http=True):
                    await asyncio.sleep(0)
        self.assertEqual(self.requests, [])

    async def test_missing_app_id_does_not_stop_http_server(self):
        with patch.dict("os.environ", {"IG_LOGIN": "facebook", "IG_ACCESS_TOKEN": OLD}, clear=True):
            with self.assertLogs("uvicorn.error", logging.WARNING):
                async with Runtime(self.client, None).running(http=True):
                    await asyncio.sleep(0)
        self.assertEqual(self.requests, [])

    async def test_monitor_retries_and_stops_cleanly(self):
        self.tokens[OLD] = info(40, is_valid=False)
        delays = []

        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 2:
                raise asyncio.CancelledError
            self.tokens[OLD] = info(40)

        with self.assertLogs("uvicorn.error", logging.INFO) as logs:
            with self.assertRaises(asyncio.CancelledError):
                await monitor(self.server, OLD, sleep=sleep, clock=lambda: NOW)
        self.assertEqual(delays, [3600, DAY])
        self.assertEqual([record.levelno for record in logs.records], [logging.ERROR, logging.INFO])
        self.assertNotIn(OLD, str(logs.output))

    async def test_check_rejects_invalid_tokens_and_missing_scopes(self):
        for change in ({"app_id": "888"}, {"is_valid": False}, {"type": "PAGE"},
                       {"scopes": []}, {"expires_at": NOW}, {"data_access_expires_at": NOW - 1}):
            self.tokens[OLD] = info(60, **change)
            with self.assertRaises(TokenError):
                await check_once(self.admin, OLD, now=NOW)

    async def test_exchange_validates_identity_and_preserves_configuration(self):
        await exchange(self.admin, FRESH, "456", self.path, self.orig.encode(), now=NOW)
        self.assertEqual(dotenv_values(self.path)["IG_ACCESS_TOKEN"], NEW)
        self.assertIn("# original", self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dotenv_values(self.path)["META_APP_SECRET"], SECRET)
        self.assertEqual(self.requests[0].headers["Authorization"], "Bearer " + APP + "|" + SECRET)
        self.assertEqual(self.requests[-2].headers["Authorization"], "Bearer " + NEW)
        self.assertEqual(self.requests[-1].headers["Authorization"], "Bearer " + NEW)

    async def test_exchange_keeps_blank_lines_comments_and_crlf(self):
        original = b"IG_LOGIN=facebook\r\n\r\nexport IG_ACCESS_TOKEN = 'old-private' # keep\r\n"
        self.path.write_bytes(original)
        await exchange(self.admin, FRESH, "456", self.path, original, now=NOW)
        self.assertEqual(self.path.read_bytes(), original.replace(OLD.encode(), NEW.encode()))

    async def test_ambiguous_configuration_is_not_rewritten(self):
        original = self.orig.encode() + b"IG_ACCESS_TOKEN='second'\n"
        self.path.write_bytes(original)
        with self.assertRaises(TokenError):
            await exchange(self.admin, FRESH, "456", self.path, original, now=NOW)
        self.assertEqual(self.path.read_bytes(), original)

    async def test_server_token_check_failure_prevents_write(self):
        self.reject_developer = True
        with self.assertRaises(TokenError) as error:
            await exchange(self.admin, FRESH, "456", self.path, self.orig.encode(), now=NOW)
        self.assertNotIn(NEW, str(error.exception))
        self.assertEqual(self.path.read_text(), self.orig)

    async def test_bad_exchange_never_overwrites_working_token(self):
        for change in ({"user_id": "111"}, {"expires_at": NOW + 7200}, {"app_id": "666"}):
            self.tokens[NEW] = info(60, **change)
            with self.assertRaises(TokenError):
                await exchange(self.admin, FRESH, "456", self.path, self.orig.encode(), now=NOW)
            self.assertEqual(self.path.read_text(), self.orig)
        self.tokens[NEW] = info(60)
        self.account = "123"
        with self.assertRaises(TokenError):
            await exchange(self.admin, FRESH, "456", self.path, self.orig.encode(), now=NOW)
        self.assertEqual(self.path.read_text(), self.orig)

    async def test_concurrent_edits_are_preserved(self):
        self.path.write_text(self.orig + "# change\n")
        with self.assertRaises(TokenError):
            await exchange(self.admin, FRESH, "456", self.path, self.orig.encode(), now=NOW)
        self.assertTrue(self.path.read_text().endswith("# change\n"))

    async def test_network_failure_redacted(self):
        def fail(request):
            raise httpx.ConnectError("error " + str(request.url), request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
            with self.assertRaises(TokenError) as error:
                await check_once(FacebookTokens(client, APP, SECRET), OLD, now=NOW)
            self.assertNotIn(OLD, str(error.exception))
            self.assertNotIn(SECRET, str(error.exception))
