import asyncio
import json
import re

import httpx
from pydantic import TypeAdapter, ValidationError

from src.presenter import Code, Video, VideoList, count

CODE = TypeAdapter(Code)
UNAVAILABLE = "Instagram не отдал публичный виджет. Проверьте доступность страницы и разрешение на встраивание."


def parse_embed(html: str) -> dict:
    # The widget contains a JSON string inside a JavaScript call. Never run the script.
    match = re.search(r'"contextJSON"\s*:\s*"', html)
    if match:
        try:
            raw, _ = json.JSONDecoder().raw_decode(html, match.end() - 1)
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
    raise ValueError(UNAVAILABLE)


def counters(media: dict) -> dict:
    def nested(field):
        edge = media.get(field)
        return edge.get("count") if isinstance(edge, dict) else None

    return {
        "likes": nested("edge_liked_by"),
        "comments": nested("edge_media_to_comment"),
        "views": media.get("video_view_count"),
        "plays": media.get("video_play_count"),
    }


def hidden_counts(media: dict) -> dict:
    hidden = {key: None for key, value in counters(media).items() if type(value) is int and value < 0}
    if media.get("like_and_view_counts_disabled"):
        hidden.update(likes=None, views=None, plays=None)
    return hidden


def video_data(media: dict) -> Video:
    try:
        caption = (media.get("edge_media_to_caption") or {}).get("edges") or []
        metrics = {k: count(v) for k, v in counters(media).items()}
        return Video(
            code=media["shortcode"],
            kind="reel" if media.get("product_type") == "clips" else "video",
            is_longform=media.get("product_type") == "longform",
            author=(media.get("owner") or {}).get("username"),
            published_at=media.get("taken_at_timestamp"),
            duration_seconds=media.get("video_duration"),
            caption=caption[0]["node"].get("text") if caption else None,
            **(metrics | hidden_counts(media)),
        )
    except (TypeError, KeyError, AttributeError, ValidationError):
        raise ValueError(UNAVAILABLE) from None


class InstagramApi:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.slots = asyncio.Semaphore(2)

    async def _embed(self, path: str) -> dict:
        try:
            async with self.slots:
                response = await self.client.get(
                    f"https://www.instagram.com/{path}/embed/", follow_redirects=False
                )
        except httpx.HTTPError:
            raise ValueError("Сбой соединения с Instagram. Повторите позже.") from None
        if response.status_code == 429:
            raise ValueError("Instagram ограничил частоту запросов. Повторите позже.")
        if response.status_code != 200:
            raise ValueError(UNAVAILABLE)
        return parse_embed(response.text)

    async def _post(self, code: str) -> dict:
        data = await self._embed(f"p/{CODE.validate_python(code)}")
        gql = data.get("gql_data")
        media = gql.get("shortcode_media") if isinstance(gql, dict) else None
        if not isinstance(media, dict) or media.get("shortcode") != code:
            raise ValueError(UNAVAILABLE)
        if media.get("is_video") is not True:
            raise ValueError("Ссылка не ведёт на отдельное видео или Reels.")
        return media

    async def video(self, code: str, *, product_hint: str | None = None) -> Video:
        media = await self._post(code)
        if not media.get("product_type") and product_hint:
            media = {**media, "product_type": product_hint}
        return video_data(media)

    async def videos(self, profile: str, limit: int) -> VideoList:
        context = (await self._embed(profile)).get("context")
        owner = context.get("username") if isinstance(context, dict) else None
        if not isinstance(owner, str) or owner.lower() != profile:
            raise ValueError(UNAVAILABLE)
        entries = context.get("graphql_media")
        if not isinstance(entries, list):
            raise ValueError(UNAVAILABLE)

        result = VideoList(profile=profile, videos=[])
        selected = {}
        for entry in entries:
            media = entry.get("shortcode_media") if isinstance(entry, dict) else None
            if not isinstance(media, dict) or not isinstance(media.get("is_video"), bool):
                raise ValueError(UNAVAILABLE)
            if media["is_video"]:
                item = video_data(media)
                selected[item.code] = (item, hidden_counts(media))
                if len(selected) == limit:
                    break

        async def enrich(base: Video, hidden: dict) -> Video:
            item = base
            try:
                detail = await self._post(base.code)
                hidden.update(hidden_counts(detail))
                fields = video_data(detail).model_dump(exclude_none=True, exclude_computed_fields=True)
                if detail.get("product_type"):
                    fields["is_longform"] = detail["product_type"] == "longform"
                else:
                    fields.pop("kind")
                item = base.model_copy(update={k: v for k, v in fields.items() if v != ""})
            except ValueError as error:
                result.warnings.append(f"{base.code} — {error} Доступны только данные профиля.")
            # Either widget can mark counts as hidden, even if other detail fields are invalid.
            if hidden:
                item = item.model_copy(update=hidden)
            return item

        result.videos = list(await asyncio.gather(*(enrich(*pair) for pair in selected.values())))
        if not result.videos:
            result.warnings.append("В виджете профиля нет отдельных видео. Попробуйте прямую ссылку.")
        return result
