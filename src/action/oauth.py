"""Single-owner ChatGPT authorization with MCP SDK token exchange and PKCE."""

import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

CLIENT = "instagram-chatgpt"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
SCOPE = "instagram.read"
RESOURCE_PATH = "/.well-known/oauth-protected-resource"
COOKIE = "__Host-instagram-flow"
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"}


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


class OAuth:
    def __init__(self, host: str, secret: str, owner: str, database: Path):
        if not host or secret == owner or not all(re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", v)
                                                  for v in (secret, owner)):
            raise ValueError("Для OAuth нужны MCP_HOST и два разных случайных ключа.")
        self.issuer = "https://" + host
        self.resource = self.issuer + "/mcp"
        self.owner = owner
        self.client = OAuthClientInformationFull(
            client_id=CLIENT, client_secret=secret, token_endpoint_auth_method="client_secret_post",
            redirect_uris=[CALLBACK], scope=SCOPE)
        self.handler = TokenHandler(self, ClientAuthenticator(self))
        self.pending = {}
        self.codes = {}
        self.database = database
        self.binding = digest(f"{self.resource}|{secret}|{owner}")
        with closing(sqlite3.connect(database)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                access BLOB PRIMARY KEY, refresh BLOB UNIQUE, binding BLOB, issued INTEGER)""")

    @property
    def routes(self):
        return [
            Route(RESOURCE_PATH, self.metadata),
            Route(RESOURCE_PATH + "/mcp", self.metadata),
            Route("/.well-known/oauth-authorization-server", self.discovery),
            Route("/authorize", self.authorize, methods=["GET", "POST"]),
            Route("/token", self.token, methods=["POST"]),
        ]

    async def metadata(self, request):
        return JSONResponse(dict(resource=self.resource, authorization_servers=[self.issuer],
                                 scopes_supported=[SCOPE], bearer_methods_supported=["header"]))

    async def discovery(self, request):
        return JSONResponse(dict(
            issuer=self.issuer, authorization_endpoint=self.issuer + "/authorize",
            token_endpoint=self.issuer + "/token", response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            scopes_supported=[SCOPE], token_endpoint_auth_methods_supported=["client_secret_post"],
            authorization_response_iss_parameter_supported=True, code_challenge_methods_supported=["S256"]))

    async def authorize(self, request: Request):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        self.codes = {k: v for k, v in self.codes.items() if v.expires_at > now}
        if request.method == "POST":
            return await self.approve(request)
        q = request.query_params
        challenge = q.get("code_challenge", "")
        state = q.get("state", "")
        if (len(q.multi_items()) != len(q) or q.get("client_id") != CLIENT
                or q.get("redirect_uri") != CALLBACK or q.get("response_type") != "code"
                or q.get("resource", self.resource) != self.resource or q.get("scope", SCOPE) != SCOPE
                or q.get("code_challenge_method") != "S256" or not re.fullmatch(r"[\w-]{43}", challenge, re.ASCII)
                or not 1 <= len(state) <= 2048):
            return JSONResponse({"error": "invalid_request", "iss": self.issuer}, status_code=400)
        if len(self.pending) >= 512:
            return Response(status_code=429)
        flow = secrets.token_urlsafe()
        self.pending[flow] = (now + 300, challenge, state)
        page = HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Instagram MCP</title><h1>Доступ для ChatGPT</h1>
        <p>ChatGPT сможет читать ролики, комментарии и закрытую статистику вашего аккаунта Instagram.
        Сервер хранит последние 168 замеров просмотров каждого запрошенного ролика.
        Подтверждайте только подключение, которое вы начали сами.</p>
        <form method="post" action="/authorize">
        <input type="hidden" name="flow" value="{flow}">
        <label>Ключ владельца MCP <input type="password" name="key" required autocomplete="off"></label>
        <button>Разрешить чтение</button></form><p>Чтобы отменить, закройте окно.</p></html>""",
                            headers={**NO_STORE, "Referrer-Policy": "strict-origin"})
        page.set_cookie(COOKIE, flow, max_age=300, secure=True, httponly=True, samesite="strict")
        return page

    async def approve(self, request):
        if request.headers.get("origin") != self.issuer:
            return Response(status_code=403)
        form = await request.form(max_files=0)
        flow = request.cookies.get(COOKIE)
        if not flow or flow != form.get("flow"):
            return Response(status_code=403)
        pending = self.pending.pop(flow, None)
        if (not pending or pending[0] <= time.time()
                or not secrets.compare_digest(str(form.get("key", "")).encode(), self.owner.encode())):
            return PlainTextResponse("Доступ отклонён. Начните подключение заново.",
                                     status_code=403, headers=NO_STORE)
        _, challenge, state = pending
        code = secrets.token_urlsafe()
        self.codes[code] = AuthorizationCode(
            code=code, scopes=[SCOPE], expires_at=time.time() + 90, client_id=CLIENT,
            code_challenge=challenge, redirect_uri=CALLBACK, redirect_uri_provided_explicitly=True,
            resource=self.resource)
        query = urlencode(dict(code=code, state=state, iss=self.issuer))
        response = RedirectResponse(CALLBACK + "?" + query, status_code=303, headers=NO_STORE)
        response.delete_cookie(COOKIE, secure=True, httponly=True)
        return response

    async def token(self, request):
        form = await request.form(max_files=0)
        if (len(form.multi_items()) != len(form) or form.get("resource", self.resource) != self.resource
                or ("code_verifier" in form and not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", form["code_verifier"]))):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=NO_STORE)
        return await self.handler.handle(request)

    async def get_client(self, client_id):
        return self.client if client_id == CLIENT else None

    async def load_authorization_code(self, client, code):
        return self.codes.get(code)

    async def exchange_authorization_code(self, client, authorization_code):
        if self.codes.pop(authorization_code.code, None) is not authorization_code:
            raise TokenError(error="invalid_grant")
        return self.issue()

    async def load_refresh_token(self, client, refresh_token):
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT issued FROM sessions WHERE refresh=? AND binding=?",
                             (digest(refresh_token), self.binding)).fetchone()
        if row:
            return RefreshToken(token=refresh_token, client_id=CLIENT, scopes=[SCOPE],
                                expires_at=row[0] + REFRESH_SECONDS, resource=self.resource)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return self.issue(refresh_token.token)

    def issue(self, previous=None):
        access, refresh = secrets.token_urlsafe(), secrets.token_urlsafe()
        now = int(time.time())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM sessions WHERE issued <= ?", (now - REFRESH_SECONDS,))
            if previous is not None:
                removed = db.execute("DELETE FROM sessions WHERE refresh=? AND binding=?",
                                     (digest(previous), self.binding))
                if not removed.rowcount:
                    raise TokenError(error="invalid_grant")
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                       (digest(access), digest(refresh), self.binding, now))
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_SECONDS,
                          token_type="Bearer", scope=SCOPE)

    def valid(self, token):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT 1 FROM sessions WHERE access=? AND binding=? AND issued>?",
                              (digest(token), self.binding, time.time() - ACCESS_SECONDS)).fetchone() is not None
