import math
import re
import time
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter, ValidationError

from src.presenter import (
    MEDIA_PATH, Audience, Breakdown, CommentPage, Cursor, HistoryPage, Insights, MediaId,
    Username, Video, count, normalize_username,
)
from src.Repositories.api.facebook_tokens import validate_token

FIELDS = "id,username,media_type,permalink,timestamp,like_count,comments_count"
BASIC = ("views", "reach", "likes", "comments", "saved", "shares", "total_interactions")
WATCH = ("ig_reels_avg_watch_time", "ig_reels_video_view_total_time")
BAD_DATA = "Meta вернула неполный или неожиданный ответ."
ID = TypeAdapter(MediaId)
AFTER = TypeAdapter(Cursor)
NAME = TypeAdapter(Username)


class InvalidParameter(ValueError):
    """Graph error 100 can mean a metric is unsupported for this video."""


class PermissionDenied(ValueError):
    """Meta denied the operation for the current token."""


class InsufficientAudience(ValueError):
    """Meta has too few users for the requested demographic breakdown."""


def graph_video(row: dict) -> Video:
    try:
        path = urlsplit(row["permalink"]).path
        match = re.fullmatch(MEDIA_PATH, path)
        if not match:
            raise ValueError
        return Video(
            code=match["code"], media_id=ID.validate_python(row["id"]),
            kind="reel" if match["path"].startswith("reel") or row.get("media_product_type") == "REELS" else "video",
            is_longform=match["path"] == "video" or row.get("media_product_type") == "LONGFORM_VIDEO",
            author=row.get("username"), caption=row.get("caption"), published_at=row.get("timestamp"),
            likes=count(row.get("like_count")), comments=count(row.get("comments_count")),
            views=count(row.get("view_count")),
            views_source="graph.view_count" if "view_count" in row else None,
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError(BAD_DATA) from None


class InstagramGraph:
    def __init__(self, client: httpx.AsyncClient, token: str, login: str = "instagram", user_id: str = ""):
        if login not in ("instagram", "facebook"):
            raise ValueError("IG_LOGIN должен быть instagram или facebook.")
        self.client = client
        self.login = login
        self.access_token = token
        self.user_id = user_id
        self.fields = FIELDS + (",caption,media_product_type" if login == "facebook" else "")

    @property
    def access_token(self) -> str:
        return self._token

    @access_token.setter
    def access_token(self, token: str) -> None:
        if self.login == "facebook" and token:
            validate_token(token)
        elif token and (not token.isascii() or not token.isprintable() or " " in token):
            raise ValueError("Проверьте формат IG_ACCESS_TOKEN.")
        self._token = token

    async def _get(self, path: str, **params) -> dict:
        if not self._token:
            raise ValueError("Укажите IG_ACCESS_TOKEN в окружении сервера. Не передавайте токен в чат.")
        try:
            response = await self.client.get(
                f"https://graph.{self.login}.com/v27.0/{path}", params=params,
                headers={"Authorization": f"Bearer {self._token}"}, follow_redirects=False,
            )
        except httpx.HTTPError:
            raise ValueError("Meta недоступна. Повторите позже.") from None
        if response.status_code == 429:
            raise ValueError("Лимит запросов Meta. Повторите позже.")
        try:
            data = response.json()
        except ValueError:
            raise ValueError(BAD_DATA) from None
        if not isinstance(data, dict):
            raise ValueError(BAD_DATA)
        if not response.is_success or "error" in data:
            error = data.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if code == 190 or response.status_code == 401:
                raise ValueError("Обновите токен IG_ACCESS_TOKEN и проверьте IG_LOGIN.")
            if code in (4, 17, 32, 613):
                raise ValueError("Лимит запросов Meta. Повторите позже.")
            if code in (10, 200) or response.status_code == 403:
                raise PermissionDenied("Проверьте права приложения и тип токена.")
            if code == 3006:
                raise InsufficientAudience("Недостаточно данных для разбивки аудитории.")
            if code == 100:
                raise InvalidParameter("Meta отклонила ID, поля или курсор. Проверьте их и права приложения.")
            raise ValueError("Meta отклонила запрос. Проверьте права приложения и тип токена.")
        return data

    def _facebook_id(self) -> str:
        if not re.fullmatch("[0-9]{1,32}", self.user_id):
            raise ValueError("Для Facebook Login задайте IG_USER_ID профессионального профиля Instagram.")
        return self.user_id

    async def _account(self) -> tuple[str, str]:
        if self.login == "instagram":
            data = await self._get("me", fields="user_id,username")
            if "data" in data:
                users = data["data"]
                if not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict):
                    raise ValueError(BAD_DATA)
                data = users[0]
            key = "user_id"
        else:
            data = await self._get(self._facebook_id(), fields="id,username")
            key = "id"
        try:
            return ID.validate_python(data.get(key)), normalize_username(NAME.validate_python(data.get("username")))
        except ValidationError:
            raise ValueError(BAD_DATA) from None

    async def mine(self, limit: int, after: str | None) -> HistoryPage:
        owner, username = await self._account()
        page = await self._get(f"{owner}/media", fields=self.fields, limit=limit,
                               **({"after": after} if after else {}))
        return self._page(username, page, after, self.login)

    async def discovery(self, username: str, limit: int, after: str | None) -> HistoryPage:
        if self.login != "facebook":
            raise ValueError("Для Business Discovery требуется Facebook Login. Либо выберите instaloader.")
        username = normalize_username(NAME.validate_python(username))
        cursor = f".after({AFTER.validate_python(after)})" if after else ""
        fields = (f"business_discovery.username({username})"
                  f"{{username,media{cursor}.limit({limit}){{{self.fields},view_count}}}}")
        result = (await self._get(self._facebook_id(), fields=fields)).get("business_discovery")
        if not isinstance(result, dict) or not isinstance(result.get("username"), str) or result["username"].lower() != username:
            raise ValueError("Проверьте ник и доступность профессионального профиля для Business Discovery.")
        return self._page(username, result.get("media"), after, "business_discovery")

    @staticmethod
    def _page(username: str, page: dict, after: str | None, source: str) -> HistoryPage:
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise ValueError(BAD_DATA)
        rows = page["data"]
        if any(not isinstance(row, dict) or not row.get("media_type") for row in rows):
            raise ValueError(BAD_DATA)
        videos = [graph_video(row) for row in rows if row["media_type"] in ("VIDEO", "REELS")]
        cursor = InstagramGraph._cursor(page, after, source == "business_discovery" and bool(rows))
        return HistoryPage(profile=username, videos=videos, source=source,
                           posts_scanned=len(rows), next_cursor=cursor)

    @staticmethod
    def _cursor(page: dict, after: str | None, discovery: bool = False) -> str | None:
        # Discovery provides cursors without a next URL. Never follow or expose paging URLs.
        paging = page.get("paging") or {}
        cursor = None
        if not isinstance(paging, dict):
            raise ValueError(BAD_DATA)
        if paging.get("next") or discovery:
            cursors = paging.get("cursors") or {}
            cursor = cursors.get("after") if isinstance(cursors, dict) else None
            if paging.get("next") and not cursor:
                raise ValueError(BAD_DATA)
        if cursor and cursor == after:
            raise ValueError("Meta повторила курсор. Остановите обход страниц.")
        try:
            return AFTER.validate_python(cursor) if cursor is not None else None
        except ValidationError:
            raise ValueError(BAD_DATA) from None

    async def _owned_video(self, media_id: str) -> tuple[str, Video]:
        media_id = ID.validate_python(media_id)
        _, username = await self._account()
        row = await self._get(media_id, fields=self.fields)
        if row.get("id") != media_id or not isinstance(row.get("username"), str) or row["username"].lower() != username:
            raise ValueError("Видео не принадлежит подключённому профилю.")
        if row.get("media_type") not in ("VIDEO", "REELS"):
            raise ValueError("Нужен ID видео или Reels из instagram_list_my_videos.")
        return username, graph_video(row)

    async def comments(self, media_id: str, limit: int, after: str | None) -> CommentPage:
        username, _ = await self._owned_video(media_id)
        try:
            page = await self._get(f"{media_id}/comments", fields="id,text,timestamp", limit=limit,
                                   **({"after": AFTER.validate_python(after)} if after else {}))
        except (PermissionDenied, InvalidParameter):
            permission = "instagram_manage_comments" if self.login == "facebook" else "instagram_business_manage_comments"
            raise ValueError(f"Проверьте курсор и разрешение {permission} для комментариев.") from None
        try:
            return CommentPage(profile=username, media_id=media_id, comments=page.get("data"),
                               next_cursor=self._cursor(page, after))
        except ValidationError:
            raise ValueError(BAD_DATA) from None

    async def audience(self, breakdown: Breakdown) -> Audience:
        owner, username = await self._account()
        views = breakdown in ("follow_type", "media_product_type")
        result = Audience(profile=username, breakdown=breakdown,
                          metric="views" if views else "reached_audience_demographics",
                          timeframe="last_30_days" if views else "this_month")
        now = int(time.time())
        period = (dict(period="day", since=now - 30 * 86400, until=now) if views
                  else dict(period="lifetime", timeframe=result.timeframe))
        try:
            data = await self._get(f"{owner}/insights", metric=result.metric, metric_type="total_value",
                                   breakdown=breakdown, **period)
        except (InvalidParameter, InsufficientAudience) as error:
            result.warnings.append(str(error))
            return result
        values = {}
        try:
            for entry in data["data"]:
                if entry["name"] != result.metric:
                    continue
                for group in entry.get("total_value", {}).get("breakdowns", []):
                    if group["dimension_keys"] != [breakdown]:
                        continue
                    for row in group["results"]:
                        keys = row["dimension_values"]
                        n = count(row["value"])
                        if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], str) or n is None:
                            raise ValueError(BAD_DATA)
                        values[keys[0]] = n
        except (AttributeError, KeyError, TypeError):
            raise ValueError(BAD_DATA) from None
        if values:
            result.values = values
        else:
            result.warnings.append("Meta не вернула данные по этой группе за выбранный период.")
        return result

    async def insights(self, media_id: str) -> Insights:
        username, video = await self._owned_video(media_id)
        reel = video.kind == "reel"
        original = BASIC + WATCH if reel else BASIC
        extras = ("reposts", "reels_skip_rate") if reel else ("reposts", "follows", "profile_visits")
        names = original + extras
        warnings = []
        path = f"{media_id}/insights"
        try:
            data = await self._get(path, metric=",".join(names))
            metrics = self._metrics(data, names)
        except InvalidParameter:
            # Recover the previous report first, then isolate unsupported additions.
            fallback = original
            try:
                data = await self._get(path, metric=",".join(fallback))
            except InvalidParameter:
                fallback = BASIC if reel else ("reach", "saved")
                data = await self._get(path, metric=",".join(fallback))
            metrics = self._metrics(data, names)
            warnings.append("Meta отклонила полный набор. Повторный запрос включал " + ", ".join(fallback) + ".")
            for name in extras:
                try:
                    data = await self._get(path, metric=name)
                    metrics.update(self._metrics(data, (name,)))
                except InvalidParameter:
                    warnings.append(f"Meta отклонила показатель {name}.")
                except ValueError as error:
                    warnings.append(f"Проверка дополнительных метрик прервана. {error}")
                    break
        if all(v is None for v in metrics.values()):
            warnings.append("Нет доступных Insights. Проверьте права, возраст и дату публикации видео.")
        metrics.update(replays=None, completion_rate=None)
        if reel:
            metrics.update(follows=None, profile_visits=None)
        report = Insights(profile=username, video=video, metrics=metrics, warnings=warnings)
        if report.interaction_check.difference_without_reposts:
            report.warnings.append("Итог Meta отличается от суммы лайков, комментариев, сохранений и отправок. "
                                   "См. interaction_check. Включение репостов в итог не подтверждено.")
        return report

    @staticmethod
    def _metrics(data: dict, names: tuple[str, ...]) -> dict[str, int | float | None]:
        rows = data.get("data")
        if not isinstance(rows, list):
            raise ValueError(BAD_DATA)
        metrics = dict.fromkeys(names)
        for entry in rows:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ValueError(BAD_DATA)
            values = entry.get("values")
            if entry["name"] in metrics and isinstance(values, list) and values and isinstance(values[0], dict):
                value = values[0].get("value")
                if entry["name"] == "reels_skip_rate":
                    if type(value) not in (int, float) or not 0 <= value <= 100:
                        continue
                if count(value) is not None or (type(value) is float and math.isfinite(value) and value >= 0):
                    metrics[entry["name"]] = value
        return metrics

    async def views(self, media_id: str) -> int | None:
        data = await self._get(f"{ID.validate_python(media_id)}/insights", metric="views")
        return count(self._metrics(data, ("views",))["views"])
