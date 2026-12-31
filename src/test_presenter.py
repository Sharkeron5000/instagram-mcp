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
