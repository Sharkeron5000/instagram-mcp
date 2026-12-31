import base64
import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from .mcp import build_server, http_app
from .oauth import OAuth
from .test_mcp import running

BASE = "https://example.test"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "v" * 64
CLIENT = "c" * 64
OWNER = "o" * 64
LEGACY = "m" * 64


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "sessions.db"
        upstream = await self.enterAsyncContext(httpx.AsyncClient())
        server = build_server(upstream, host="example.test")
        self.oauth = OAuth("example.test", CLIENT, OWNER, self.db)
        app = http_app(server, LEGACY, self.oauth)
        self.app = app
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
        self.params = dict(client_id="instagram-chatgpt", redirect_uri=CALLBACK, response_type="code",
                           state="test&state", code_challenge=challenge, code_challenge_method="S256",
                           scope="instagram.read", resource=BASE + "/mcp")

    async def tools(self, token):
        return await self.client.post("/mcp", headers={"Authorization": "Bearer " + token,
                                      "Accept": "application/json, text/event-stream"},
                                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    async def consent(self, key=OWNER):
        page = await self.client.get("/authorize", params=self.params)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["referrer-policy"], "strict-origin")
        flow = re.search('name="flow" value="([^"]+)"', page.text)[1]
        return await self.client.post("/authorize", data={"flow": flow, "key": key}, headers={"Origin": BASE})

    @running
    async def test_discovery_and_owner(self):
        response = await self.tools("invalid")
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata", response.headers["www-authenticate"])
        for path in ("", "/mcp"):
            metadata = (await self.client.get("/.well-known/oauth-protected-resource" + path)).json()
            self.assertEqual(metadata["resource"], BASE + "/mcp")
            self.assertEqual(metadata["authorization_servers"], [BASE])
        metadata = (await self.client.get("/.well-known/oauth-authorization-server")).json()
        self.assertEqual(metadata["issuer"], BASE)
        self.assertTrue(metadata["authorization_response_iss_parameter_supported"])
        for field, value in [("redirect_uri", CALLBACK + ".evil"), ("resource", BASE + "/bad"),
                             ("code_challenge_method", "plain"), ("scope", "write")]:
            r = await self.client.get("/authorize", params={**self.params, field: value})
            self.assertEqual(r.status_code, 400)
        denied = await self.consent("wrong")
        self.assertEqual(denied.status_code, 403)
        self.assertIn("charset=utf-8", denied.headers["content-type"])
        self.assertEqual((await self.tools(LEGACY)).status_code, 200)

    @running
    async def test_code_refresh_and_replay(self):
        response = await self.consent()
        redirect = urlsplit(response.headers["location"])
        self.assertEqual(redirect._replace(query="").geturl(), CALLBACK)
        args = parse_qs(redirect.query)
        self.assertEqual(args["iss"], [BASE])
        self.assertEqual(args["state"], ["test&state"])
        client = dict(client_id="instagram-chatgpt", client_secret=CLIENT, resource=BASE + "/mcp")
        data = dict(**client, grant_type="authorization_code", code=args["code"][0],
                    redirect_uri=CALLBACK, code_verifier=VERIFIER)
        for field, value in [("code_verifier", "z"*64), ("client_secret", "bad"),
                             ("resource", BASE), ("redirect_uri", BASE)]:
            r = await self.client.post("/token", data={**data, field: value})
            self.assertIn(r.status_code, (400, 401))
        tokens = (await self.client.post("/token", data=data)).json()
        self.assertEqual((await self.client.post("/token", data=data)).status_code, 400)
        self.assertEqual((await self.tools(tokens["access_token"])).status_code, 200)
        self.assertFalse(self.oauth.valid(tokens["refresh_token"]))
        self.assertTrue(OAuth("example.test", CLIENT, OWNER, self.db).valid(tokens["access_token"]))
        refresh = dict(**client, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        renewed = (await self.client.post("/token", data=refresh)).json()
        self.assertEqual((await self.client.post("/token", data=refresh)).status_code, 400)
        self.assertEqual((await self.tools(renewed["access_token"])).status_code, 200)
        self.assertEqual((await self.tools(tokens["access_token"])).status_code, 401)

    @running
    async def test_consent_bound_to_browser_and_origin(self):
        page = await self.client.get("/authorize", params=self.params)
        flow = re.search('name="flow" value="([^"]+)"', page.text)[1]
        form = {"flow": flow, "key": OWNER}
        for origin in ("https://evil.test", BASE):
            if origin == BASE:
                self.client.cookies.clear()
            response = await self.client.post("/authorize", data=form, headers={"Origin": origin})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("location", response.headers)
