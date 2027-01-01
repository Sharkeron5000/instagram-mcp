import json
from unittest import IsolatedAsyncioTestCase

import httpx

from .instagram import InstagramApi


def embed(data):
    markup = "callback(" + json.dumps({"contextJSON": json.dumps(data)}) + ")"
    return httpx.Response(200, text=markup)


def profile(*nodes):
    return embed({"context": {"username": "demo", "graphql_media": [
        {"shortcode_media": node} for node in nodes
    ]}})


def post(code, **fields):
    media = {"shortcode": code, "is_video": True, "product_type": "clips", **fields}
    return embed({"gql_data": {"shortcode_media": media}})


class InstagramTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pages = {}
        self.calls = []

        def respond(request):
            self.calls.append(str(request.url))
            return self.pages[request.url.path]

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(client.aclose)
        self.api = InstagramApi(client)

    async def test_mixed_profile(self):
        self.pages["/demo/embed/"] = profile(
            {"shortcode": "photo", "is_video": False},
            {"shortcode": "short", "is_video": True, "taken_at_timestamp": 1700000000,
             "edge_media_to_comment": {"count": 0}, "edge_liked_by": {"count": -1}},
            {"shortcode": "other", "is_video": True},
        )
        self.pages["/p/short/embed/"] = post(
            "short", edge_media_to_caption={"edges": [{"node": {"text": '🔥 "Hi"'}}]},
            video_view_count=12,
        )
        result = await self.api.videos("demo", 1)
        self.assertEqual(len(result.videos), 1)
        item = result.videos[0]
        self.assertEqual(item.url, "https://www.instagram.com/reel/short/")
        self.assertEqual(item.caption, '🔥 "Hi"')
        self.assertEqual(item.views, 12)
        self.assertIsNone(item.plays)
        self.assertIsNone(item.likes)
        self.assertEqual(item.comments, 0)
        self.assertEqual(item.published_at.year, 2023)
        self.assertEqual(self.calls, ["https://www.instagram.com/demo/embed/",
                                      "https://www.instagram.com/p/short/embed/"])

    async def test_errors_are_not_empty_results(self):
        for response in [httpx.Response(302, headers={"location": "https://example.com/"}),
                         httpx.Response(429), httpx.Response(200, text="Login"),
                         embed({"context": {"username": "other", "graphql_media": []}})]:
            self.pages["/demo/embed/"] = response
            with self.assertRaises(ValueError):
                await self.api.videos("demo", 2)

    async def test_hidden_and_missing_metrics(self):
        self.pages["/p/clip/embed/"] = post(
            "clip", edge_liked_by={"count": 400}, like_and_view_counts_disabled=True,
            video_view_count=0, video_play_count=99)
        result = await self.api.video("clip")
        self.assertIsNone(result.likes)
        self.assertIsNone(result.comments)
        self.assertIsNone(result.views)
        self.assertIsNone(result.plays)

    async def test_detail_failure_keeps_basic_info(self):
        self.pages["/demo/embed/"] = profile(
            {"shortcode": "clip", "is_video": True, "edge_liked_by": {"count": 15}})
        self.pages["/p/clip/embed/"] = httpx.Response(403)
        result = await self.api.videos("demo", 5)
        self.assertEqual(result.statistics.likes.total, 15)
        self.assertIsNone(result.statistics.views.total)
        self.assertTrue(result.warnings)

    async def test_no_following_untrusted_code(self):
        self.pages["/demo/embed/"] = profile({"shortcode": "../admin", "is_video": True})
        with self.assertRaises(ValueError):
            await self.api.videos("demo", 1)
        self.assertEqual(len(self.calls), 1)

    async def test_hidden_detail_counts_stay_hidden_on_parse_error(self):
        self.pages["/demo/embed/"] = profile({
            "shortcode": "clip", "is_video": True, "video_view_count": 456,
            "edge_liked_by": {"count": 123}, "edge_media_to_comment": {"count": 3},
        })
        self.pages["/p/clip/embed/"] = post(
            "clip", like_and_view_counts_disabled=True, video_duration="invalid")
        data = await self.api.videos("demo", 1)
        self.assertIsNone(data.statistics.likes.total)
        self.assertIsNone(data.statistics.views.total)
        self.assertEqual(data.statistics.comments.total, 3)
        self.assertTrue(data.warnings)

    async def test_sparse_detail_preserves_base_ignoring_only_missing_fields(self):
        self.pages["/demo/embed/"] = profile({
            "shortcode": "clip", "is_video": True, "owner": {"username": "author"},
            "edge_media_to_caption": {"edges": [{"node": {"text": "Title"}}]},
            "edge_liked_by": {"count": 123}, "edge_media_to_comment": {"count": 3},
            "video_view_count": 456,
        })
        self.pages["/p/clip/embed/"] = post(
            "clip", owner={}, edge_media_to_caption={"edges": []}, edge_liked_by={"count": None},
            edge_media_to_comment={}, video_view_count=0)
        data = await self.api.videos("demo", 1)
        self.assertEqual(data.videos[0].author, "author")
        self.assertEqual(data.videos[0].caption, "Title")
        self.assertEqual(data.statistics.likes.total, 123)
        self.assertEqual(data.statistics.comments.total, 3)
        self.assertEqual(data.statistics.views.total, 0)

    async def test_negative_detail_count_is_not_replaced_by_profile_count(self):
        self.pages["/demo/embed/"] = profile({
            "shortcode": "clip", "is_video": True, "edge_liked_by": {"count": 123},
        })
        self.pages["/p/clip/embed/"] = post("clip", edge_liked_by={"count": -1},
                                             video_view_count=500)
        data = await self.api.videos("demo", 1)
        self.assertIsNone(data.statistics.likes.total)
        self.assertEqual(data.statistics.views.total, 500)

    async def test_missing_owner_is_not_the_username_none(self):
        self.pages["/none/embed/"] = embed({"context": {"username": None, "graphql_media": []}})
        with self.assertRaises(ValueError):
            await self.api.videos("none", 1)

    async def test_retry_transient_video_failure_once_but_respect_access_and_rate_limits(self):
        for first, expected_calls in [(503, 2), (403, 1), (429, 1)]:
            requests = []

            def respond(request):
                requests.append(request)
                return httpx.Response(first) if len(requests) == 1 else post("clip", video_duration=10.3)

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                api = InstagramApi(client)
                if expected_calls == 2:
                    self.assertEqual((await api.video("clip")).duration_seconds, 10.3)
                else:
                    with self.assertRaises(ValueError):
                        await api.video("clip")
                self.assertEqual(len(requests), expected_calls)

    async def test_invalid_duration_does_not_hide_public_views(self):
        for duration in (False, 0, -1, "invalid"):
            self.pages["/p/clip/embed/"] = post("clip", video_duration=duration, video_view_count=93)
            video = await self.api.video("clip")
            self.assertIsNone(video.duration_seconds)
            self.assertIsNone(video.duration_source)
            self.assertEqual(video.views, 93)

    async def test_float_sentinel_hides_counts_from_either_widget(self):
        for base, detail in ((12.0, -1.0), (-1.0, 12.0)):
            self.pages["/demo/embed/"] = profile({"shortcode": "clip", "is_video": True, "video_view_count": base})
            self.pages["/p/clip/embed/"] = post("clip", video_view_count=detail)
            data = await self.api.videos("demo", 1)
            self.assertIsNone(data.videos[0].views)
            self.assertIsNone(data.statistics.views.total)
