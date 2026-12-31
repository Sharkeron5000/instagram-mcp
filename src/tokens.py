"""Local Facebook token administration and the HTTP server's expiry monitor."""

import argparse
import asyncio
import getpass
import io
import logging
import os
import re
import stat
import sys
import tempfile
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

from src.Repositories.api.facebook_tokens import FacebookTokens, TokenError

DAY = 86400
LOG = logging.getLogger("uvicorn.error")


def deadlines(info: dict, now: float) -> tuple[int, int]:
    expires = info.get("expires_at")
    access = info.get("data_access_expires_at", 0)
    if any(type(ts) is not int or not 0 <= ts < 253402300800 for ts in (expires, access)):
        raise TokenError("Meta вернула некорректный срок доступа.")
    if not expires or expires <= now or (access and access <= now):
        raise TokenError("Проверьте срок токена и доступа к данным. Требуется повторный вход.")
    return expires, access


def timestamp(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "не указан"


def report(info: dict, now: float) -> None:
    expires, access = deadlines(info, now)
    soon = min(expires, access or expires) <= now + 7 * DAY
    LOG.log(logging.WARNING if soon else logging.INFO,
            "Facebook Login — токен до %s, доступ к данным до %s.%s",
            timestamp(expires), timestamp(access),
            " До истечения не больше 7 дней. Обновите доступ." if soon else "")


async def check_once(api: FacebookTokens, token: str, *, now: float) -> None:
    report(await api.inspect(token), now)


async def monitor(api: FacebookTokens, token: str, *, sleep=asyncio.sleep, clock=time.time) -> None:
    while True:
        try:
            await check_once(api, token, now=clock())
        except TokenError as error:
            LOG.error("Facebook Login — %s Повтор через час.", error)
            await sleep(3600)
        except Exception:
            # Exceptions from the transport can contain URLs with credentials.
            LOG.error("Facebook Login — ошибка проверки срока. Повтор через час.")
            await sleep(3600)
        else:
            await sleep(DAY)


def config(data: bytes):
    return dotenv_values(stream=io.StringIO(data.decode()), interpolate=False)


def read_env(path: Path) -> bytes:
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise TokenError("Требуется обычный файл .env с правами 600.")
    return path.read_bytes()


def save_token(path: Path, original: bytes, new: str) -> None:
    # Preserve comments, blank lines and line endings. Reject ambiguous assignments.
    lines = list(re.finditer(
        rb"""(?m)^[ \t]*(?:export[ \t]+)?IG_ACCESS_TOKEN[ \t]*=[ \t]*"""
        rb"""(?P<value>'[^'\r\n]*'|"[^"\r\n]*"|[^\s#'"]*)(?=[ \t]*(?:#[^\r\n]*)?\r?$)""",
        original,
    ))
    if len(lines) != 1:
        raise TokenError("Оставьте в .env одну строку IG_ACCESS_TOKEN=…")
    start, end = lines[0].span("value")
    updated = original[:start] + b"'" + new.encode() + b"'" + original[end:]
    if config(updated) != {**config(original), "IG_ACCESS_TOKEN": new}:
        raise TokenError("Не удалось безопасно обновить IG_ACCESS_TOKEN в .env.")

    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".env.", delete_on_close=False) as tmp:
        tmp.write(updated)
        tmp.close()
        # Serialize cooperating exchanges. An editor may ignore the advisory lock.
        with path.open("rb") as current:
            if os.name == "posix":
                import fcntl
                fcntl.flock(current, fcntl.LOCK_EX)
            meta = path.lstat()
            if (not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077
                    or not os.path.samestat(meta, os.fstat(current.fileno()))
                    or current.read() != original):
                raise TokenError(".env изменился во время проверки. Повторите обмен.")
            os.replace(tmp.name, path)


async def exchange(api: FacebookTokens, fresh: str, profile: str, path: Path,
                   original: bytes, *, now: float) -> None:
    before = await api.inspect(fresh)
    short, _ = deadlines(before, now)
    if short > now + DAY:
        raise TokenError("Для обмена нужен новый короткий токен из Graph API Explorer.")
    new = await api.extend(fresh)
    # Verify that the HTTP monitor will work without the app secret.
    after = await FacebookTokens(api.client, api.app_id).inspect(new)
    long_expiry, _ = deadlines(after, now)
    if before["user_id"] != after["user_id"] or long_expiry <= now + DAY or fresh == new:
        raise TokenError("Не подтверждены владелец или продление токена.")
    await api.verify_profile(profile, new)
    save_token(path, original, new)
    report(after, now)


def prompt_secret(label: str) -> str:
    if not sys.stdin.isatty():
        raise TokenError("Запустите обмен в интерактивном терминале.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(f"{label} (ввод скрыт): ").strip()
        except getpass.GetPassWarning:
            raise TokenError("Терминал не поддерживает скрытый ввод.") from None
    if not value:
        raise TokenError("Получено пустое значение. Обмен отменён.")
    return value


async def run(command: str, path: Path = Path(".env")) -> None:
    original = read_env(path)
    cfg = config(original)
    if cfg.get("IG_LOGIN") != "facebook" or not cfg.get("META_APP_ID"):
        raise TokenError("Укажите IG_LOGIN=facebook и META_APP_ID в .env.")
    secret = cfg.get("META_APP_SECRET") or ""
    if command == "exchange" and not secret:
        secret = prompt_secret("App Secret приложения Meta")
    async with httpx.AsyncClient(timeout=20) as client:
        api = FacebookTokens(client, cfg["META_APP_ID"], secret)
        if command == "check":
            await check_once(api, cfg.get("IG_ACCESS_TOKEN") or "", now=time.time())
            return
        token = prompt_secret("Свежий короткий Facebook User Token")
        await exchange(api, token, cfg.get("IG_USER_ID") or "", path, original, now=time.time())
        print("IG_ACCESS_TOKEN сохранён. MCP с этим файлом подхватит замену токена автоматически. "
              "Если менялись IG_LOGIN, IG_USER_ID или META_APP_ID, перезапустите MCP.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "exchange"])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        args = parser.parse_args()
        asyncio.run(run(args.command, args.env_file))
    except TokenError as error:
        sys.exit(str(error))
    except (OSError, UnicodeError, EOFError):
        sys.exit("Не удалось прочитать ввод или обновить .env. Проверьте каталог и права.")
