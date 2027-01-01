import tempfile
import unittest
from pathlib import Path

from src.Repositories.views import ViewHistory


class ViewTests(unittest.TestCase):
    def test_persistent_history_distinguishes_plateau_from_missing_and_correction(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "views.db"
        history = ViewHistory(path)
        history.observe("101", 0, 1000)
        history.observe("102", 87, 1100)
        history.observe("101", 7, 2000)
        history.observe("101", 7, 3000)
        trend = ViewHistory(path).observe("101", None, 4000)
        self.assertEqual([p.views for p in trend.points], [0, 7, 7])
        self.assertEqual([p.delta for p in trend.points], [None, 7, 0])
        self.assertEqual(trend.unchanged_since.timestamp(), 2000)
        trend = history.observe("101", 6, 5000)
        self.assertEqual(trend.points[-1].delta, -1)
        self.assertIsNone(trend.unchanged_since)

    def test_same_second_replaced_and_history_bounded(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "views.db"
        history = ViewHistory(path)
        for t in range(170):
            history.observe("101", t, t)
        trend = history.observe("101", 999, 169)
        self.assertEqual(len(trend.points), 168)
        self.assertEqual(trend.points[0].views, 2)
        self.assertEqual(trend.points[-1].views, 999)
