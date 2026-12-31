import unittest

import httpx

from .graph import InstagramGraph


def reel(**changes):
    return {"id": "101", "media_type": "VIDEO", "username": "owner",
            "permalink": "https://www.instagram.com/reel/clip_1/",
            "comments_count": 0, "like_count": 35, **changes}


def metric(name, n):
    return {"name": name, "period": "lifetime", "values": [{"value": n}]}


class GraphTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.responses = []

        def respond(request):
            self.requests.append(request)
            self.assertEqual(request.headers["Authorization"], "Bearer test-secret")
            self.assertNotIn("test-secret", str(request.url))
            if request.url.path.endswith("/me"):
                return httpx.Response(200, json={"username": "owner", "user_id": "123"})
            if request.url.path.endswith("/123") and "business_discovery" not in request.url.params["fields"]:
                return httpx.Response(200, json={"username": "owner", "id": "123"})
            payload = self.responses.pop(0)
            return httpx.Response(400 if "error" in payload else 200, json=payload)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(client.aclose)
        self.ig = InstagramGraph(client, "test-secret")
        self.fb = InstagramGraph(client, "test-secret", "facebook", "123")

    async def test_paging_through_photos_does_not_follow_next_url(self):
        self.responses = [
            {"data": [{"media_type": "IMAGE"}], "paging": {
                "next": "https://other.example/?access_token=test-secret", "cursors": {"after": "cursor1"}}},
            {"data": [reel()], "paging": {"cursors": {"after": "unused"}}}]
        page = await self.ig.mine(10, None)
        self.assertEqual(page.videos, [])
        self.assertEqual(page.next_cursor, "cursor1")
        self.assertNotIn("test-secret", page.model_dump_json())
        page = await self.ig.mine(10, page.next_cursor)
        self.assertIsNone(page.next_cursor)
        self.assertEqual(page.videos[0].media_id, "101")
        self.assertEqual(page.videos[0].kind, "reel")
        self.assertEqual(page.statistics.comments.total, 0)
        last = self.requests[-1]
        self.assertEqual(last.url.host, "graph.instagram.com")
        self.assertEqual(last.url.params["after"], "cursor1")
        self.assertTrue(last.url.path.endswith("/123/media"))
        self.assertNotIn("media_product_type", last.url.params["fields"])

    async def test_business_discovery_has_cursor_but_no_next_url(self):
        self.responses = [{"business_discovery": {"username": "Other", "media": {
            "data": [reel(username="other", view_count=322)],
            "paging": {"cursors": {"after": "next2"}}}}}]
        page = await self.fb.discovery("other", 20, "next1")
        self.assertEqual(page.next_cursor, "next2")
        self.assertEqual(page.videos[0].views, 322)
        self.assertEqual(self.requests[-1].url.host, "graph.facebook.com")
        self.assertIn("media.after(next1).limit(20)", self.requests[-1].url.params["fields"])
        with self.assertRaises(ValueError):
            await self.ig.discovery("other", 20, None)

    async def test_insights_keeps_missing_distinct_from_zero(self):
        self.responses = [reel(), {"data": [metric("views", 200), metric("saved", 0),
                                          metric("reach", 150), metric("ig_reels_avg_watch_time", 7750)]}]
        result = await self.ig.insights("101")
        self.assertEqual(result.metrics["saved"], 0)
        self.assertEqual(result.metrics["ig_reels_avg_watch_time"], 7750)
        self.assertIsNone(result.metrics["shares"])
        self.assertIn("ig_reels_avg_watch_time", self.requests[-1].url.params["metric"])

    async def test_reject_unowned_media_before_insights(self):
        self.responses = [reel(username="another")]
        with self.assertRaisesRegex(ValueError, "принадлежит"):
            await self.ig.insights("101")
        self.assertFalse(any(r.url.path.endswith("/insights") for r in self.requests))

    async def test_token_errors_are_sanitized(self):
        self.responses = [{"error": {"message": "test-secret", "code": 190}}]
        with self.assertRaisesRegex(ValueError, "токен") as caught:
            await self.ig.mine(12, None)
        self.assertNotIn("test-secret", str(caught.exception))

    async def test_unsupported_metric_retries_without_reels_extras(self):
        self.responses = [reel(), {"error": {"code": 100}}, {"data": [metric("reach", 10)]}]
        result = await self.ig.insights("101")
        self.assertEqual(result.metrics["reach"], 10)
        self.assertTrue(result.warnings)
        self.assertNotIn("ig_reels_avg_watch_time", self.requests[-1].url.params["metric"])

    async def test_instagram_dashboard_account_shape_and_fields(self):
        def respond(request):
            if request.url.path.endswith("/me"):
                return httpx.Response(200, json={"data": [{"username": "owner", "user_id": "123"}]})
            self.assertNotIn("caption", request.url.params["fields"])
            return httpx.Response(200, json={"data": [reel()]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            page = await InstagramGraph(client, "test").mine(10, None)
            self.assertEqual(page.profile, "owner")
            self.assertEqual(page.videos[0].media_id, "101")

    async def test_empty_page_can_have_a_next_link(self):
        self.responses = [{"data": [], "paging": {"next": "https://example.org/",
                                                   "cursors": {"after": "continue1"}}}]
        result = await self.ig.mine(15, None)
        self.assertEqual(result.next_cursor, "continue1")

    async def test_discovery_mixes_reels_with_longform_videos(self):
        url = "https://www.instagram.com/video/Long-123/"
        video = reel(id="102", username="other", permalink=url, media_product_type="LONGFORM_VIDEO")
        self.responses = [{"business_discovery": {"username": "other", "media": {
            "data": [reel(username="other", view_count=322), video],
            "paging": {"cursors": {"after": "older"}}}}}]
        page = await self.fb.discovery("other", 25, None)
        self.assertEqual(page.next_cursor, "older")
        self.assertEqual([v.kind for v in page.videos], ["reel", "video"])
        self.assertEqual(page.videos[1].url, url)
        self.assertEqual(page.statistics.views.known, 1)

    async def test_legacy_video_recovers_reach_and_saves(self):
        self.responses = [
            reel(permalink="https://www.instagram.com/p/older/"),
            {"error": {"code": 100}},
            {"data": [metric("reach", 22), metric("saved", 0)]},
        ]
        result = await self.fb.insights("101")
        self.assertEqual(self.requests[-1].url.params["metric"], "reach,saved")
        self.assertEqual(result.metrics["reach"], 22)
        self.assertEqual(result.metrics["saved"], 0)
        self.assertIsNone(result.metrics["views"])
        self.assertIsNone(result.metrics["likes"])
        self.assertEqual(result.video.likes, 35)
        self.assertTrue(result.warnings)

    async def test_legacy_video_does_not_retry_permission_error(self):
        self.responses = [reel(permalink="https://www.instagram.com/p/older/"),
                          {"error": {"code": 10}}]
        with self.assertRaisesRegex(ValueError, "права"):
            await self.fb.insights("101")
        self.assertEqual(len(self.requests), 3)
