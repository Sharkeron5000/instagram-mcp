import unittest
from src.presenter import Video, summarize


class StatisticsTests(unittest.TestCase):
    def test_only_known_values_contribute(self):
        items = [
            Video(code="ABC1234", likes=0, views=None, plays=100, comments=3),
            Video(code="XYZ1234", likes=10, views=80, comments=None),
        ]
        result = summarize(items)
        self.assertEqual(result.likes.average, 5)
        self.assertEqual(result.likes.known, 2)
        self.assertEqual(result.views.average, 80)
        self.assertEqual(result.plays.total, 100)
        self.assertEqual(result.comments.known, 1)
        self.assertIsNone(summarize([]).views.total)


class AnalyticsTests(unittest.TestCase):
    def test_percentages_keep_decimal_precision_at_boundaries(self):
        from src.presenter import AppData, Insights

        data = AppData(retention_by_second=[0.0000001, 0])
        result = Insights(profile="example", video=Video(code="example"), metrics={}, app_data=data)
        self.assertEqual(result.largest_drop.percentage_points, 0.0000001)
        sources = {"A": 0.4, "B": 32.2, "C": 68.4}
        self.assertEqual(AppData(view_sources_percent=sources).view_sources_percent, sources)
