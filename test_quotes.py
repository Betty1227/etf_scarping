import copy
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch
from pathlib import Path
import tempfile

from market import evidence, live
from market_feed import batches, parse_qq, scan
from pcf_fetch import TZ
from quotes import Engine, calculate, pcf_issue, period, unique

DAY = "2026-12-28"


class CashTest(unittest.TestCase):
    def test_regression(self):
        self.assertEqual(calculate("3902.84", "3929.50", "4.0073", "3.9823", 900000)[1], "-1969.06")
        self.assertEqual(calculate("2189.33", "2238.04", "2.2539", "2.2035", 1000000)[1], "1344.81")
        self.assertEqual(calculate(1, 1, 1, 1, "1000000.00"), ("0", "0.00"))
        self.assertEqual(calculate(1, 1, 1, "1.005", 1)[1], "-0.01")
        self.assertEqual(calculate(1, 3, 3, "0.995", 1)[1], "0.01")

    def test_invalid(self):
        for x in [None, "-", "NaN", "Infinity", "", 0, -2]:
            for j in range(5):
                args = [1] * 5
                args[j] = x
                with self.assertRaises(ValueError):
                    calculate(*args)
        with self.assertRaises(ValueError):
            calculate(1, 1, 1, 1, "100.5")

    def test_ambiguous_mapping(self):
        with self.assertRaises(ValueError):
            unique([{"code": "1"}, {"code": "1"}], "code")

    def test_clock(self):
        for hour, minute, expected in [
            (9, 29, "开盘等待"),
            (9, 30, "上午"),
            (11, 30, "午休"),
            (13, 0, "下午"),
            (15, 0, "收盘"),
        ]:
            self.assertEqual(period(datetime(2026, 12, 28, hour, minute, tzinfo=TZ)), expected)
        self.assertEqual(period(datetime(2026, 12, 27, 11, tzinfo=TZ)), "非交易日")

    def test_qq(self):
        line = "~".join(
            ["1", "沪深300", "000300", "3902.84", "3929.50"] + [""] * 25 + ["20261225161409"]
        )
        self.assertEqual(parse_qq(f'v_sh000300="{line}";'.encode("gb18030"))[0]["prev"], "3929.50")


class TrialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Engine(DAY, True)

    def setUp(self):
        self.e = copy.copy(self.source)
        self.e.cache = {}
        self.e.issues = {}
        from collections import Counter

        self.e.rejected = Counter()
        self.x = next(evidence(DAY))
        self.t = datetime.fromisoformat(self.x["received"])

    def row(self, t=None, k="510300.SH"):
        snap = self.e.snapshot(t or self.t)
        self.assertEqual(snap["正式实时数"], 0)
        return next(x for x in snap["明细"] if x["ETF代码"] == k)

    def test_staged(self):
        self.assertEqual(len(self.e.products), 973)
        self.assertEqual(sum(not v["隔离"] for v in self.e.products.values()), 940)
        self.assertIn("分红", self.row(k="159919.SZ")["状态"])
        p = self.e.products["510300.SH"]

        def check(**changes):
            return pcf_issue(dict(p["清单"], **changes), p, DAY, "2026-12-25", True)

        self.assertEqual(check(), "")
        for change in [
            dict(交易日="2026-12-25"),
            dict(净值日="2026-12-27"),
            dict(发布IOPV="否"),
            dict(跟踪指数代码="x"),
            dict(当日目录="未匹配"),
            dict(最小申赎单位="0"),
        ]:
            self.assertTrue(check(**change))
        self.assertTrue(pcf_issue({}, p, DAY, "2026-12-25", False))

    def test_same_day_db(self):
        formal = Engine("2026-12-25", False)
        self.assertEqual(len(formal.products), 973)
        self.assertEqual(formal.products["510300.SH"]["清单"]["昨日单位净值"], "4.0073")

    def test_samples(self):
        for x, pair in zip(
            evidence(DAY),
            [("330.97", "198.24"), ("1469.09", "244.71"), ("1973.90", "404.25")],
            strict=False,
        ):
            self.e.ingest(x)
            now = datetime.fromisoformat(x["received"])
            self.assertEqual(
                tuple(self.row(now, k)["试算现差元"] for k in ("510300.SH", "159915.SZ")), pair
            )

    def test_resume(self):
        self.e.ingest(self.x)
        self.assertIsNotNone(self.row()["试算现差元"])
        self.assertIsNone(self.row(self.t + timedelta(seconds=12))["试算现差元"])
        x = copy.deepcopy(self.x)
        x["received"] = (self.t + timedelta(seconds=12)).isoformat()
        for r in x["values"]:
            r["f124"] += 12
        self.e.ingest(x)
        self.e.ingest(self.x)
        self.assertEqual(self.e.rejected["乱序"], 4)
        self.assertEqual(self.row(self.t + timedelta(seconds=12))["试算现差元"], "330.97")
        self.assertIn("午休", self.row(self.t.replace(hour=12))["状态"])
        with self.assertRaises(ValueError):
            self.e.snapshot(self.t + timedelta(days=1))
        self.assertFalse(self.e.cache)

    def test_date_and_identity(self):
        for delta in [
            dict(f13=0),
            dict(f124=int(self.t.timestamp()) + 10),
            dict(f297=20261225),
            dict(f441="-"),
        ]:
            self.e.cache.clear()
            x = copy.deepcopy(self.x)
            x["values"][0].update(delta)
            self.e.ingest(x)
            self.assertIsNone(self.row()["试算现差元"])
        self.x["values"][2]["f14"] = "其他指数"
        self.e.ingest(self.x)
        self.assertIn("名称待核验", self.row()["状态"])

    def test_duplicate(self):
        self.x["values"].append(self.x["values"][0])
        self.e.ingest(self.x)
        self.assertIn("重复", self.row()["状态"])

    def test_skew(self):
        self.x["values"][0]["f124"] -= 5
        old = self.t.replace(minute=31)
        self.x["received"] = old.isoformat()
        for r in self.x["values"]:
            r["f124"] += 60
        self.e.ingest(self.x)
        self.assertIn("时差过大", self.row(old)["状态"])
        self.assertIsNone(self.row(old)["试算现差元"])

    def test_batch_scope(self):
        keys = [k for group in batches(self.e.products, "em") for k in group]
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(len(keys), 973 + 278)

    def test_full_synthetic_in_memory(self):
        ids = []
        rows = []
        for (provider, symbol), key in self.e.mapping.items():
            if provider != "em":
                continue
            ids.append(symbol)
            name = self.e.indices[key]["指数名称"] if key in self.e.indices else "样本ETF"
            rows.append(
                dict(
                    f13=symbol[0],
                    f12=symbol[2:],
                    f14=name,
                    f124=int(self.t.timestamp()),
                    f297=20261228,
                    f441=1,
                    f2=1,
                    f18=1,
                )
            )
        self.e.ingest(dict(self.x, ids=ids, values=rows))
        snap = self.e.snapshot(self.t)
        self.assertEqual(len(snap["明细"]), 973)
        self.assertEqual(
            snap["试算数"],
            sum(
                not p["隔离"] and (p["跟踪指数代码"], "em") in self.e.cache
                for p in self.e.products.values()
            ),
        )

    def test_stop_on_limit(self):
        from threading import Event

        with patch("market_feed.fetch", return_value={"http": 429, "error": "HTTPError"}):
            self.assertEqual(len(list(scan(self.e.products, "em", Event()))), 1)

    def test_publish(self):
        with tempfile.TemporaryDirectory() as tmp, patch("market.OUT", Path(tmp)), patch(
            "market.scan", return_value=[]
        ), patch("market.datetime") as clock:
            clock.now.return_value = self.t
            live(self.e, 1)
            data = json.loads((Path(tmp) / DAY / "预采试算/latest.json").read_text())
            self.assertEqual(data["试算数"], 0)
            self.assertEqual(data["总数"], 973)

    def test_dashboard_freshness(self):
        from dashboard import current

        self.e.ingest(self.x)
        snap = self.e.snapshot(self.t)
        with tempfile.TemporaryDirectory() as tmp, patch("dashboard.OUT", Path(tmp)):
            dest = Path(tmp) / DAY / "预采试算"
            dest.mkdir(parents=True)
            path = dest / "latest.json"
            path.write_text(json.dumps(snap))
            self.assertEqual(current(DAY, True, self.t)["试算数"], 2)
            with self.assertRaises(ValueError):
                current(DAY, True, self.t + timedelta(seconds=7))
            snap["计算时间"] = (self.t + timedelta(seconds=8)).isoformat()
            path.write_text(json.dumps(snap))
            self.assertEqual(current(DAY, True, self.t + timedelta(seconds=10))["试算数"], 0)

    def test_missing_new_value(self):
        self.e.ingest(self.x)
        self.x["values"] = self.x["values"][1:]
        self.e.ingest(self.x)
        self.assertIsNone(self.row()["试算现差元"])
