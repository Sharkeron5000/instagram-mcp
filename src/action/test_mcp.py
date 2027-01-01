import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from src.Repositories.views import ViewHistory
from .mcp import build_server, http_app

TOKEN = "x" * 48
HEADERS = {"Authorization": "Bearer " + TOKEN,
           "Accept": "application/json, text/event-stream"}


def running(test):
    async def run(self):
        async with self.app.router.lifespan_context(self.app):
            await test(self)
    return run


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        def respond(request):
            post = {"shortcode": "A-123", "is_video": True, "product_type": "clips",
                    "video_view_count": 110, "edge_media_to_comment": {"count": 0}}
            if request.url.path == "/p/unavailable/embed/":
                return httpx.Response(200, text="login/private-response")
            if request.url.path == "/p/limited/embed/":
                return httpx.Response(429)
            if request.url.path == "/p/Long-123/embed/":
                post.update(shortcode="Long-123", product_type="longform")
                data = {"gql_data": {"shortcode_media": post}}
            elif request.url.path == "/p/Sparse/embed/":
                post.update(shortcode="Sparse")
                del post["product_type"]
                data = {"gql_data": {"shortcode_media": post}}
            elif request.url.path == "/p/A-123/embed/":
                data = {"gql_data": {"shortcode_media": post}}
            else:
                name = request.url.path.split("/")[1]
                data = {"context": {"username": name, "graphql_media": [{"shortcode_media": post}]}}
            return httpx.Response(200, text=json.dumps({"contextJSON": json.dumps(data)}))

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.server = build_server(upstream, "@Me", "example.test")
        self.addAsyncCleanup(upstream.aclose)
        self.app = http_app(self.server, TOKEN)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="https://example.test"
        ))

    async def request(self, method, params, headers=HEADERS):
        return await self.client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": method, "id": 1, "params": params
        })

    async def call(self, name, **args):
        return (await self.request("tools/call", {"name": name, "arguments": args})).json()["result"]

    @running
    async def test_auth_origin_and_host(self):
        for key in ["", "Bearer wrong"]:
            self.assertEqual((await self.request("tools/list", {}, {"Authorization": key})).status_code, 401)
        for key, value, expected in [("Origin", "https://other.example", 403),
                                     ("Host", "other.example", 421)]:
            response = await self.request("tools/list", {}, {**HEADERS, key: value})
            self.assertEqual(response.status_code, expected)
        with self.assertRaises(ValueError):
            http_app(self.server, "")

    @running
    async def test_mcp_profiles(self):
        tools = (await self.request("tools/list", {})).json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"instagram_list_videos", "instagram_get_video", "instagram_list_my_videos",
                          "instagram_get_video_insights", "instagram_list_author_videos",
                          "instagram_list_video_comments", "instagram_get_account_audience"})
        insights = next(t for t in tools if t["name"] == "instagram_get_video_insights")
        self.assertIn("retention_chart", insights["outputSchema"]["properties"])
        self.assertIn("largest_drop", insights["outputSchema"]["properties"])
        for args, expected in [({}, "me"), ({"username": "@Another"}, "another")]:
            data = (await self.call("instagram_list_videos", **args))["structuredContent"]
            self.assertEqual(data["profile"], expected)
            self.assertEqual(data["statistics"]["views"]["total"], 110)
            self.assertEqual(data["videos"][0]["url"], "https://www.instagram.com/reel/A-123/")

    @running
    async def test_permalink(self):
        result = await self.call("instagram_get_video", url="https://www.instagram.com/demo/reel/A-123/?igsh=foo")
        self.assertEqual(result["structuredContent"]["comments"], 0)
        self.assertEqual(result["structuredContent"]["views_source"], "embed.video_view_count")

    @running
    async def test_widget_errors_are_distinct_from_invalid_links(self):
        for url, code in [("https://example.test/p/123/", "INVALID_ARGUMENT"),
                          ("https://www.instagram.com/p/unavailable/", "UPSTREAM_UNAVAILABLE"),
                          ("https://www.instagram.com/p/limited/", "UPSTREAM_RATE_LIMITED")]:
            result = await self.call("instagram_get_video", url=url)
            self.assertTrue(result["isError"])
            self.assertEqual(result["_meta"]["error_code"], code)
            self.assertIn(code, result["content"][0]["text"])
            self.assertNotIn("private-response", str(result))

    @running
    async def test_longform_permalink(self):
        url = "https://www.instagram.com/video/Long-123/"
        result = await self.call("instagram_get_video", url=url)
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["url"], url)
        self.assertEqual(result["structuredContent"]["kind"], "video")

    @running
    async def test_longform_link_survives_missing_type(self):
        url = "https://www.instagram.com/video/Sparse/"
        result = await self.call("instagram_get_video", url=url)
        self.assertEqual(result["structuredContent"]["url"], url)

    @running
    async def test_invalid_input(self):
        for args in [{"username": "../demo"}, {"limit": 100}, {"username": "a..b"}]:
            self.assertTrue((await self.call("instagram_list_videos", **args))["isError"])
        for url in ["https://instagram.com.other/p/A-123/", "https://example.com/reel/A-123/",
                    "https://instagram.com/p/../", "file:///etc/passwd"]:
            self.assertTrue((await self.call("instagram_get_video", url=url))["isError"])

    @running
    async def test_graph_configuration_and_validation(self):
        result = await self.call("instagram_list_my_videos")
        self.assertTrue(result["isError"])
        self.assertIn("IG_ACCESS_TOKEN", result["content"][0]["text"])
        for args in [{"username": "bad)"}, {"username": "demo", "after": "foo).limit(5)"},
                     {"username": "name", "source": "unknown"}]:
            self.assertTrue((await self.call("instagram_list_author_videos", **args))["isError"])
        self.assertTrue((await self.call("instagram_get_video_insights", media_id="../me"))["isError"])

    @running
    async def test_analytics_arguments(self):
        for args in [{"limit": 51}, {"after": "../"}, {"media_id": "me"}]:
            result = await self.call("instagram_list_video_comments", **{"media_id": "123", **args})
            self.assertTrue(result["isError"])
            self.assertNotIn("IG_ACCESS_TOKEN", result["content"][0]["text"])
        for data in [{"retention_by_second": [101]}, {"replays": -1}, {"view_sources_percent": {"Feed": 102}},
                     {"completion_rate": True}, {"follows": 1.2},
                     {"follower_views_percent": 90, "non_follower_views_percent": 68},
                     {"view_sources_percent": {"Лента": 90, "Профиль": 90}},
                     {"demographics_percent": {"age": {"18-24": 90, "25-34": 60}}}]:
            result = await self.call("instagram_get_video_insights", media_id="101", app_data=data)
            self.assertTrue(result["isError"])
            self.assertNotIn("IG_ACCESS_TOKEN", result["content"][0]["text"])


class ConnectedMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_connected_history_to_insights(self):
        from src.Repositories.api.graph import InstagramGraph

        media_id = "17841400000000000"
        media = {"media_type": "VIDEO", "id": media_id, "username": "creator",
                 "permalink": "https://www.instagram.com/reel/Example/"}
        pages = {
            "me": {"username": "creator", "user_id": "123"},
            "media": {"data": [media]},
            media_id: media,
            "comments": {"data": [{"id": "99", "text": "Тест"}]},
            "insights": {"data": [{"name": "reach", "values": [{"value": 521}]}]},
        }

        def respond(request):
            if request.url.host == "www.instagram.com":
                self.assertNotIn("authorization", request.headers)
                self.assertEqual(request.url.path, "/p/Example/embed/")
                return httpx.Response(403)
            self.assertEqual(request.url.host, "graph.instagram.com")
            return httpx.Response(200, json=pages[request.url.path.split("/")[-1]])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
            history = ViewHistory(Path(self.enterContext(tempfile.TemporaryDirectory())) / "views.db")
            server = build_server(upstream, "different", graph=InstagramGraph(upstream, "private-token"), history=history)
            insights = next(t for t in await server.list_tools() if t.name == "instagram_get_video_insights")
            self.assertFalse(insights.annotations.readOnlyHint)
            self.assertFalse(insights.annotations.idempotentHint)
            app = http_app(server, TOKEN)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", headers=HEADERS
            ) as client:
                async def call(name, arguments):
                    result = await client.post("/mcp", json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    })
                    self.assertNotIn("private-token", result.text)
                    return result.json()["result"]["structuredContent"]

                listing = await call("instagram_list_my_videos", {})
                self.assertEqual(listing["profile"], "creator")
                video = listing["videos"][0]
                self.assertEqual(video["media_id"], media_id)
                report = await call("instagram_get_video_insights", {"media_id": video["media_id"]})
                self.assertEqual(report["metrics"]["reach"], 521)
                self.assertIsNone(report["video"]["duration_seconds"])
                self.assertTrue(any("виджет" in w for w in report["warnings"]))
                comments = await call("instagram_list_video_comments", {"media_id": media_id})
                self.assertEqual(comments["comments"][0]["text"], "Тест")
                audience = await call("instagram_get_account_audience", {"breakdown": "age"})
                self.assertEqual(audience["scope"], "account")
                report = await call("instagram_get_video_insights", {
                    "media_id": media_id,
                    "app_data": {"retention_by_second": [100, 80.5, 45, None, 5],
                                 "follows": 4, "completion_rate": 2, "view_sources_percent": {"Лента": 40},
                                 "demographics_percent": {"gender": {"A": 51, "B": 50}, "age": {"25-34": 40}}},
                })
                self.assertIsNone(report["metrics"]["follows"])
                self.assertEqual(report["app_data_source"], "user_chat")
                self.assertEqual(report["app_data"]["follows"], 4)
                self.assertEqual(report["app_data"]["completion_rate"], 2)
                self.assertEqual(report["largest_drop"], {"from_second": 1, "to_second": 2, "percentage_points": 35.5})
                self.assertEqual(len(report["retention_chart"]), 5)
                with patch.object(history, "observe", side_effect=ValueError("invalid time")):
                    report = await call("instagram_get_video_insights", {"media_id": media_id})
                    self.assertEqual(report["metrics"]["reach"], 521)
                    self.assertIsNone(report["view_trend"])
                    self.assertIsNone(report["app_data_source"])
                    self.assertTrue(any("История" in w for w in report["warnings"]))

    async def test_compare_public_and_owner_metrics(self):
        from src.Repositories.api.graph import InstagramGraph
        from src.Repositories.api.test_instagram import post

        metrics = dict(views=242, likes=6, comments=0, saved=0, shares=2, reposts=1, total_interactions=9)
        public = dict(video_duration=34.435, video_view_count=93)

        def respond(request):
            if request.url.host == "www.instagram.com":
                self.assertNotIn("authorization", request.headers)
                return post("Clip", **public)
            if request.url.path.endswith("/me"):
                return httpx.Response(200, json={"username": "creator", "user_id": "123"})
            if request.url.path.endswith("/insights"):
                return httpx.Response(200, json={"data": [{"name": k, "values": [{"value": v}]}
                                                           for k, v in metrics.items()]})
            return httpx.Response(200, json={"id": "42", "username": "creator", "media_type": "VIDEO",
                                              "permalink": "https://www.instagram.com/reel/Clip/"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
            server = build_server(upstream, graph=InstagramGraph(upstream, "private-token"))

            async def insights():
                result = await server.call_tool("instagram_get_video_insights", {"media_id": "42"})
                return result[1]

            report = await insights()
            self.assertEqual(report["video"]["duration_seconds"], 34.435)
            self.assertEqual(report["video"]["duration_source"], "embed.video_duration")
            self.assertEqual(report["metrics"]["views"], 242)
            self.assertEqual(report["views_source"], "insights.views")
            self.assertEqual(report["public_views"], 93)
            self.assertEqual(report["views_difference"], 149)
            self.assertEqual(report["metrics"]["total_interactions"], 9)
            self.assertEqual(report["interaction_check"]["sum_without_reposts"], 8)
            self.assertEqual(report["interaction_check"]["sum_with_reposts"], 9)
            self.assertEqual(report["interaction_check"]["difference_with_reposts"], 0)
            self.assertTrue(report["warnings"])

            metrics.update(views=242.0, likes=6.0, total_interactions=9.0)
            report = await insights()
            self.assertEqual(report["views_difference"], 149)
            self.assertEqual(report["interaction_check"]["difference_with_reposts"], 0)

            del metrics["views"]
            del metrics["saved"]
            report = await insights()
            self.assertIsNone(report["metrics"]["views"])
            self.assertIsNone(report["views_difference"])
            self.assertIsNone(report["interaction_check"]["sum_without_reposts"])
            self.assertIsNone(report["interaction_check"]["sum_with_reposts"])

            public.update(like_and_view_counts_disabled=True, video_duration=-1)
            report = await insights()
            self.assertIsNone(report["public_views"])
            self.assertIsNone(report["video"]["duration_seconds"])

    async def test_slow_widget_does_not_reorder_view_observations(self):
        import asyncio
        from unittest.mock import AsyncMock

        from src.presenter import Insights, Video

        history = ViewHistory(Path(self.enterContext(tempfile.TemporaryDirectory())) / "views.db")
        graph = AsyncMock()
        graph.insights.side_effect = [
            Insights(profile="owner", video=Video(code="clip"), metrics={"views": n}) for n in (242, 243)]
        started = asyncio.Event()
        finish = asyncio.Event()

        async def respond(request):
            if not started.is_set():
                started.set()
                await finish.wait()
            return httpx.Response(403)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
            server = build_server(upstream, graph=graph, history=history)
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                tasks.create_task(server.call_tool("instagram_get_video_insights", {"media_id": "42"}))
                await started.wait()
                await server.call_tool("instagram_get_video_insights", {"media_id": "42"})
                finish.set()
        self.assertEqual(history.observe("42", None).points[-1].views, 243)
