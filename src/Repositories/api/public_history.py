import asyncio

from instaloader import Instaloader, Profile
from instaloader.exceptions import AbortDownloadException, InstaloaderException, LoginRequiredException

from src.presenter import HistoryPage, Video
from .instagram import CODE, InstagramApi


def timeline_page(username: str, after: str | None) -> dict:
    # Use the public GraphQL query selected by this version of Instaloader.
    # A fresh snapshot contains the first page before per-post requests.
    try:
        with Instaloader(quiet=True, max_connection_attempts=1, request_timeout=10) as loader:
            profile = Profile.from_username(loader.context, username)
            if profile.username.lower() != username or profile.is_private:
                raise ValueError("Проверьте ник. Допускаются только открытые профили.")
            snapshot = profile.get_posts().freeze()
            if not after:
                return snapshot.remaining_data
            variables = {**snapshot.query_variables, "after": after, "before": None,
                         "first": 12, "last": None}
            response = loader.context.doc_id_graphql_query(
                snapshot.doc_id, variables, snapshot.query_referer, web_api=True
            )
            return response["data"]["node"]["polaris_ordered_timeline_connection"]
    except LoginRequiredException:
        raise ValueError("Instagram требует вход. Токен Meta не подходит для сессии Instaloader.") from None
    except (AbortDownloadException, InstaloaderException, KeyError, TypeError, AttributeError, AssertionError):
        raise ValueError("Публичная лента недоступна. Проверьте ник или используйте Business Discovery.") from None


class PublicHistory:
    def __init__(self, embeds: InstagramApi):
        self.embeds = embeds
        self.lock = asyncio.Lock()

    async def page(self, username: str, after: str | None) -> HistoryPage:
        async with self.lock:
            timeline = await asyncio.to_thread(timeline_page, username, after)
        try:
            edges = timeline["edges"]
            info = timeline["page_info"]
            cursor = info["end_cursor"] if info["has_next_page"] else None
            if not isinstance(edges, list) or len(edges) > 50 or (info["has_next_page"] and not cursor):
                raise TypeError
            codes = {}
            for edge in edges:
                node = edge["node"]
                if node.get("media_type") not in (1, 8) and node.get("is_video") is not False:
                    codes[CODE.validate_python(node["code"])] = node
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError("Неожиданный формат публичной ленты Instagram.") from None
        if cursor and cursor == after:
            raise ValueError("Instagram повторил курсор. Остановите обход страниц.")
        result = HistoryPage(profile=username, source="instaloader", posts_scanned=len(edges),
                             videos=[], next_cursor=cursor)

        async def fetch(code: str, node: dict) -> Video | None:
            try:
                return await self.embeds.video(code, product_hint=node.get("product_type"))
            except ValueError as error:
                result.warnings.append(f"{code} — {error}")
                if node.get("media_type") != 2 and node.get("is_video") is not True:
                    return None
                caption = node.get("caption")
                if isinstance(caption, dict):
                    caption = caption.get("text")
                return Video(code=code, kind="reel" if node.get("product_type") == "clips" else "video",
                             is_longform=node.get("product_type") == "longform",
                             caption=caption if isinstance(caption, str) else None)

        items = await asyncio.gather(*(fetch(code, node) for code, node in codes.items()))
        result.videos = [item for item in items if item is not None]
        return result
