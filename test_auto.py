from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
from dashboard import automatic
from quotes import TZ


class TestAutomatic(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 29, 15, 0, tzinfo=TZ)
        self.server = SimpleNamespace(
            day="2026-12-29", staged=True, replay=[dict(i=i) for i in range(17)]
        )
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / self.server.day / "预采试算"
        self.root.mkdir(parents=True)
        mock = patch("dashboard.OUT", Path(tmp.name))
        mock.start()
        self.addCleanup(mock.stop)

    def test_loop(self):
        for i in range(35):
            d = automatic(self.server, self.now, i)
            self.assertEqual(d["i"], i % 17)
            self.assertIn("历史回放", d["展示"])

    def test_market(self):
        with patch("dashboard.current", return_value={}) as get:
            for h in (10, 13):
                self.assertEqual(
                    automatic(self.server, self.now.replace(hour=h), 5)["展示"], "盘中试算"
                )
            self.assertEqual(get.call_count, 2)
        with self.assertRaises(FileNotFoundError):
            automatic(self.server, self.now.replace(hour=10), 2)
        self.assertEqual(automatic(self.server, self.now.replace(hour=9), 1)["展示"], "开盘等待")

    def test_lunch(self):
        path = self.root / "morning.json"
        now = self.now.replace(hour=12)
        for day in ["2026-12-28", self.server.day]:
            path.write_text(json.dumps(dict(交易日=day, 预采=True, 时段="上午")))
            if day == self.server.day:
                self.assertEqual(automatic(self.server, now, 1)["展示"], "午休 · 上午快照")
            else:
                with self.assertRaises(ValueError):
                    automatic(self.server, now, 1)

    def test_archive(self):
        data = [dict(交易日=self.server.day, 预采=True, 时段="下午")]
        (self.root / "loop.json").write_text(json.dumps(data))
        self.assertEqual(automatic(self.server, self.now, 17)["count"], 1)
