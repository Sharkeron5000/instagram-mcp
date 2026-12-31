import logging
import re

import httpx


class TokenError(ValueError):
    """Messages are safe for server logs and must not include Meta responses."""


def validate_token(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value):
        raise TokenError("Проверьте формат пользовательского токена Facebook.")


class FacebookTokens:
    def __init__(self, client: httpx.AsyncClient, app_id: str, secret: str = ""):
        # Meta's token endpoints include credentials in the query string.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
        if not re.fullmatch(r"[0-9]{1,32}", app_id):
            raise TokenError("Проверьте META_APP_ID.")
        if secret and not re.fullmatch(r"[A-Za-z0-9_-]+", secret):
            raise TokenError("Проверьте формат META_APP_SECRET.")
        self.client = client
        self.app_id = app_id
        self._secret = secret

    async def _request(self, path: str, params: dict, bearer: str = "") -> dict:
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        try:
            response = await self.client.get(
                f"https://graph.facebook.com/v27.0/{path}", params=params,
                headers=headers, follow_redirects=False,
            )
            result = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
            raise TokenError("Не удалось получить ответ Meta. Повторите проверку позже.") from None
        if not isinstance(result, dict) or not response.is_success or "error" in result:
            raise TokenError("Meta отклонила запрос. Проверьте токен, приложение и права разработчика.")
        return result

    async def inspect(self, token: str) -> dict:
        validate_token(token)
        # The server uses the app developer's token. Only the local CLI needs the secret.
        bearer = f"{self.app_id}|{self._secret}" if self._secret else token
        result = await self._request("debug_token", {"input_token": token}, bearer)
        data = result.get("data")
        if not isinstance(data, dict) or data.get("is_valid") is not True:
            raise TokenError("Токен Facebook недействителен. Повторите вход через Facebook.")
        if data.get("type") != "USER" or data.get("app_id") != self.app_id or not data.get("user_id"):
            raise TokenError("Нужен Facebook User Token этого приложения.")
        scopes = data.get("scopes")
        required = {"instagram_basic", "instagram_manage_insights", "pages_read_engagement"}
        if not isinstance(scopes, list) or not all(scope in scopes for scope in required):
            raise TokenError("Не хватает разрешений Facebook для чтения статистики Instagram.")
        return data

    async def extend(self, token: str) -> str:
        if not self._secret:
            raise TokenError("Для обмена нужен META_APP_SECRET.")
        validate_token(token)
        data = await self._request("oauth/access_token", {
            "grant_type": "fb_exchange_token", "client_id": self.app_id,
            "client_secret": self._secret, "fb_exchange_token": token,
        })
        new = data.get("access_token")
        validate_token(new)
        return new

    async def verify_profile(self, user_id: str, token: str) -> None:
        if not re.fullmatch(r"[0-9]{1,32}", user_id):
            raise TokenError("Проверьте IG_USER_ID.")
        data = await self._request(user_id, {"fields": "id,username"}, token)
        if data.get("id") != user_id or not data.get("username"):
            raise TokenError("Не удалось подтвердить доступ к профилю Instagram.")
