from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch
from test_live_trial import DAY, T, inputs, ETF, IDX, packet
from live_trial import TrialEngine, freshness


class TierTest(TestCase):
    def setUp(self):
        day, products, indices = inputs()
        self.key = "931151.CSI"
        products["510301.SH"] = dict(products[ETF], 跟踪指数代码=self.key, 跟踪指数名称="光伏产业")
        indices[self.key] = {"指数名称": "光伏产业", "样本表名称": ""}
        cache = dict(
            day=DAY,
            previous_day="2026-12-28",
            kind="价格指数",
            sources={"etfirst": {self.key: {"previous": "100"}}, "qq": {IDX: {}}},
        )
        with patch("quotes.load_inputs", return_value=(day, products, indices)):
            self.e = TrialEngine(DAY, True, cache).prioritize()
            self.e.enable_delayed()
        self.tick = dict(
            provider="qq",
            ids=["cs931151"],
            received=(T + timedelta(seconds=15)).isoformat(),
            values=[["cs931151", "光伏产业", "101", "100", T.strftime("%Y%m%d%H%M%S"), ""]],
        )
        self.etf = packet()
        self.etf.update(
            ids=["sh510301_iopv"],
            values=[
                [
                    "sh510301_iopv",
                    "",
                    "4.02",
                    "",
                    (T - timedelta(seconds=1)).strftime("%Y%m%d%H%M%S"),
                    "",
                ]
            ],
        )

    def frame(self):
        self.e.ingest(self.etf)
        self.e.ingest(self.tick)
        return self.e.snapshot(T + timedelta(seconds=15))

    def test_expiry(self):
        data = self.frame()
        self.assertEqual(data["延迟试算数"], 1)
        self.assertEqual(data["正式实时数"], 0)
        self.assertEqual(freshness(data, T + timedelta(seconds=29))["试算数"], 1)
        self.assertEqual(freshness(data, T + timedelta(seconds=29.01))["试算数"], 0)

    def test_no_lookahead(self):
        self.etf["received"] = (T + timedelta(seconds=2)).isoformat()
        self.etf["values"][0][4] = (T + timedelta(seconds=1)).strftime("%Y%m%d%H%M%S")
        self.assertEqual(self.frame()["试算数"], 0)

    def test_conflict(self):
        self.frame()
        self.tick["values"][0][2] = "102"
        self.assertEqual(self.frame()["试算数"], 0)

    def test_quarantine(self):
        self.e.products["510301.SH"]["隔离"] = "清单异常"
        self.assertEqual(self.frame()["试算数"], 0)

    def test_plan(self):
        for i in range(5):
            batches = self.e.plans["qq"].for_cycle(i)
            self.assertEqual(any("cs931151" in b for b in batches), i % 4 == 0)
