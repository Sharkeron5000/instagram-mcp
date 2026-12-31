import unittest
from unittest.mock import AsyncMock, patch

from instaloader.exceptions import LoginRequiredException

from src.presenter import Video
from .public_history import PublicHistory


def timeline(code, after=None):
    return {"edges": [{"node": {"code": "photo", "media_type": 1}},
                      {"node": {"code": code, "media_type": 2}}],
            "page_info": {"has_next_page": bool(after), "end_cursor": after}}


def page():
    return [{"xig_user_by_username": {"username": "demo", "pk": "42", "id": "page_id",
             "is_private": False, "polaris_ordered_timeline_connection": timeline("clip", "next1")}}]


@patch("instaloader.InstaloaderContext.get_page_data", return_value=page())
class PublicHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def inline(func, *args):
            return func(*args)
        self.enterContext(patch("src.Repositories.api.public_history.asyncio.to_thread", inline))

    async def test_graphql_continuation(self, read):
        embeds = AsyncMock()
        embeds.video.side_effect = lambda code, **kwargs: Video(code=code, views=18)
        history = PublicHistory(embeds)
        first = await history.page("demo", None)
        self.assertEqual(first.next_cursor, "next1")
        self.assertEqual(first.videos[0].code, "clip")
        self.assertEqual(first.posts_scanned, 2)
        response = {"data": {"node": {"polaris_ordered_timeline_connection": timeline("old")}}}
        with patch("instaloader.InstaloaderContext.doc_id_graphql_query", return_value=response) as query:
            second = await history.page("demo", first.next_cursor)
            self.assertEqual(query.call_args.args[1]["after"], "next1")
        self.assertEqual(second.videos[0].code, "old")
        self.assertIsNone(second.next_cursor)
        self.assertEqual(embeds.video.await_count, 2)

    async def test_login_required(self, read):
        read.side_effect = LoginRequiredException("secret")
        with self.assertRaisesRegex(ValueError, "вход"):
            await PublicHistory(AsyncMock()).page("demo", None)

    async def test_mismatching_or_private_profile(self, read):
        for key, value in [("is_private", True), ("username", "other")]:
            data = page()
            data[0]["xig_user_by_username"][key] = value
            read.return_value = data
            with self.assertRaises(ValueError):
                await PublicHistory(AsyncMock()).page("demo", None)

    async def test_challenge_is_sanitized(self, read):
        from instaloader.exceptions import AbortDownloadException
        read.side_effect = AbortDownloadException("feedback_required sensitive")
        with self.assertRaisesRegex(ValueError, "недоступна") as error:
            await PublicHistory(AsyncMock()).page("demo", None)
        self.assertNotIn("sensitive", str(error.exception))

    async def test_unavailable_embed_preserves_known_reel(self, read):
        data = page()
        posts = data[0]["xig_user_by_username"]["polaris_ordered_timeline_connection"]
        posts["edges"][1]["node"].update(product_type="clips", caption={"text": "Example"})
        read.return_value = data
        embeds = AsyncMock()
        embeds.video.side_effect = ValueError("Нет виджета")
        result = await PublicHistory(embeds).page("demo", None)
        self.assertEqual(result.videos[0].kind, "reel")
        self.assertEqual(result.videos[0].caption, "Example")
        self.assertTrue(result.warnings)
