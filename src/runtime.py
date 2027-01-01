"""Load configuration once and follow atomic replacements of the access token."""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from src.Repositories.api.facebook_tokens import FacebookTokens, TokenError
from src.Repositories.api.graph import InstagramGraph, InvalidParameter
from src.Repositories.views import ViewHistory
from src.tokens import LOG, config, monitor, read_env


def revision(path: Path):
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def meta_settings(cfg) -> tuple[str, str, str]:
    def setting(name: str, default: str = "") -> str:
        return cfg.get(name, os.getenv(name)) or default

    return setting("IG_LOGIN", "instagram"), setting("IG_USER_ID"), setting("META_APP_ID")


class Runtime:
    def __init__(self, client: httpx.AsyncClient, path: Path | None):
        self.path = path
        self._revision = revision(path) if path else None
        cfg = config(read_env(path)) if path else {}

        login, user_id, self.app_id = meta_settings(cfg)
        token = cfg.get("IG_ACCESS_TOKEN", os.getenv("IG_ACCESS_TOKEN")) or ""
        self.oauth_secret = os.getenv("OAUTH_CLIENT_SECRET", cfg.get("OAUTH_CLIENT_SECRET") or "")
        self.owner_key = os.getenv("OAUTH_OWNER_KEY", cfg.get("OAUTH_OWNER_KEY") or "")
        self.graph = InstagramGraph(client, token, login, user_id)
        self.history = ViewHistory(Path(os.getenv("IG_DATA_DIR", ".instagram-mcp")) / "views.sqlite3")
        self.track_views = cfg.get("IG_TRACK_VIEWS", os.getenv("IG_TRACK_VIEWS")) == "1"
        self.username = os.getenv("IG_USERNAME", cfg.get("IG_USERNAME") or "")
        self.host = os.getenv("MCP_HOST", cfg.get("MCP_HOST") or "")
        self.mcp_token = os.getenv("MCP_TOKEN", cfg.get("MCP_TOKEN") or "")
        self._read_failed = False

    def reload(self) -> bool:
        if self.path is None:
            return False
        try:
            current = revision(self.path)
            if current == self._revision and not self._read_failed:
                return False
            cfg = config(read_env(self.path))
            token = cfg["IG_ACCESS_TOKEN"]
            if token is None:
                raise ValueError
            if token and meta_settings(cfg) != (self.graph.login, self.graph.user_id, self.app_id):
                raise ValueError
            changed = self.graph.access_token != token
            if changed:
                self.graph.access_token = token
                LOG.info("IG_ACCESS_TOKEN обновлён в памяти MCP." if token else "Доступ к Meta отключён.")
            self._revision = current
            self._read_failed = False
            return changed
        except (OSError, ValueError, KeyError):
            if not self._read_failed:
                LOG.warning("Не удалось обновить IG_ACCESS_TOKEN из .env. Сохранено предыдущее значение.")
            self._read_failed = True
            return False

    def _monitor(self):
        if self.graph.login != "facebook" or not self.graph.access_token:
            return None
        try:
            api = FacebookTokens(self.graph.client, self.app_id)
        except TokenError as error:
            LOG.warning("Контроль срока Facebook Login отключён. %s", error)
            return None
        return asyncio.create_task(monitor(api, self.graph.access_token), name="facebook-token-monitor")

    async def _collect_views(self):
        while True:
            if self.graph.access_token:
                try:
                    page = await self.graph.mine(10, None)
                    for video in page.videos:
                        try:
                            views = await self.graph.views(video.media_id)
                        except InvalidParameter:
                            continue
                        if views is not None:
                            self.history.observe(video.media_id, views)
                except (ValueError, OSError, sqlite3.Error, OverflowError):
                    LOG.warning("Не удалось завершить сбор просмотров. Следующая попытка через час.")
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def running(self, *, http: bool, interval: float = 1.0):
        checker = self._monitor() if http else None
        collector = (asyncio.create_task(self._collect_views(), name="instagram-view-history")
                     if http and self.track_views else None)

        async def watch():
            nonlocal checker
            while True:
                await asyncio.sleep(interval)
                if self.reload() and http:
                    if checker:
                        checker.cancel()
                        await asyncio.gather(checker, return_exceptions=True)
                    checker = self._monitor()

        watcher = asyncio.create_task(watch(), name="instagram-env-watch") if self.path else None
        try:
            yield
        finally:
            for task in (watcher, checker, collector):
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
