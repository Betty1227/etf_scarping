from datetime import datetime, timedelta
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
import json

from quotes import TZ, calculate
from live_trial import TrialEngine, freshness, run
from live_feed import read_batch, stream, plan
from live_review import review

DAY = "2026-12-29"
ETF = "510300.SH"
IDX = "000300.SH"
T = datetime(2026, 12, 29, 10, 0, 3, tzinfo=TZ)


def inputs(*args):
    p = {
        "ETF名称": "样本ETF",
        "跟踪指数代码": IDX,
        "跟踪指数名称": "沪深300",
        "隔离": "",
        "清单": {
            "交易日": DAY,
            "净值日": "2026-12-28",
            "昨日单位净值": "4",
            "最小申赎单位": "900000",
        },
    }
    return "2026-12-25", {ETF: p}, {IDX: {"指数名称": "沪深300", "样本表名称": ""}}


def packet(src="sina", value="4.02", last="101", prev="100", sec=0):
    etf = "sh510300_iopv" if src == "sina" else "sh510300"
    ts = (T + timedelta(seconds=sec - 1)).strftime("%Y%m%d%H%M%S")
    return dict(
        provider=src,
        ids=[etf, "sh000300"],
        received=(T + timedelta(seconds=sec)).isoformat(),
        values=[
            [etf, "" if src == "sina" else "样本ETF", value, "", ts, ""],
            ["sh000300", "沪深300", last, prev, ts, ""],
        ],
        started=T.isoformat(),
        cycle=0,
        batch=0,
        ms=100,
        http=200,
        error="",
        halt=False,
    )


class TrialTests(TestCase):
    def setUp(self):
        mock = patch("quotes.load_inputs", side_effect=inputs)
        mock.start()
        self.addCleanup(mock.stop)
        self.engine = TrialEngine(DAY, True)

    def row(self, when=T):
        return self.engine.snapshot(when)["明细"][0]

    def test_single_and_fallback(self):
        self.engine.ingest(packet("qq"))
        self.assertEqual(self.row()["估值时标"], "仅ETF行情时刻")
        self.engine.ingest(packet())
        r = self.row()
        self.assertEqual(r["估值源"], "sina")
        self.assertEqual(r["试算现差元"], "18000.00")
        self.assertIsNone(r["IOPV独立时间"])
        self.engine.ingest(dict(packet(), error="HTTP429", values=[]))
        self.assertEqual(self.row()["估值源"], "qq")
        self.assertEqual(self.engine.snapshot(T)["正式实时数"], 0)

    def test_time_conflict(self):
        self.engine.ingest(packet())
        self.engine.ingest(packet("qq", value="4"))
        self.assertIn("同秒估值冲突", self.row()["状态"])
        self.assertIsNone(self.row()["试算现差元"])
        self.engine.ingest(packet("qq", last="101.02"))
        self.assertIn("同秒点位冲突", self.row()["状态"])
        self.engine.ingest(packet("qq", prev="99"))
        self.assertIn("昨收冲突", self.row()["状态"])

    def test_clock(self):
        self.engine.ingest(packet())
        self.engine.ingest(packet(value="1", sec=-1))
        self.assertEqual(self.row()["试算现差元"], "18000.00")
        self.assertTrue(self.row()["两路三秒内"])
        snap = self.engine.snapshot(T)
        freshness(snap, T + timedelta(seconds=3))
        self.assertEqual((snap["试算数"], snap["两路三秒内数"]), (1, 0))
        freshness(snap, T + timedelta(seconds=10))
        self.assertEqual(snap["试算数"], 0)
        self.assertIsNone(snap["明细"][0]["试算现差元"])
        self.assertIsNone(self.row(T.replace(hour=12))["试算现差元"])
        self.engine.ingest(packet(sec=12))
        self.assertIsNotNone(self.row(T + timedelta(seconds=12))["试算现差元"])

    def test_invalid(self):
        for v in ("-", "0", "NaN"):
            self.engine.ingest(packet(value=v))
            self.assertIsNone(self.row()["试算现差元"])
        for stamp in ("20261228100000", "20261229100009", ""):
            event = packet()
            event["values"][0][4] = stamp
            self.engine.ingest(event)
            self.assertIsNone(self.row()["试算现差元"])
        event = packet()
        event["values"].append(event["values"][0])
        self.engine.ingest(event)
        self.assertIn("重复", self.row()["状态"])
        with self.assertRaises(ValueError):
            self.engine.ingest(dict(event, ids=["sh000999"]))

    def test_strict_close(self):
        closes = dict(
            day=DAY,
            previous_day="2026-12-28",
            kind="价格指数",
            sources={"sina": {IDX: {"previous": "100"}}},
        )
        self.engine = TrialEngine(DAY, True, closes)
        self.engine.ingest(packet(prev="99"))
        self.engine.ingest(packet())
        self.assertIn("昨收变动", self.row()["状态"])
        self.assertIsNone(self.row()["试算现差元"])
        with self.assertRaises(ValueError):
            TrialEngine(DAY, True, dict(closes, day="2026-12-28"))

    def test_same_provider_index(self):
        self.engine.ingest(packet())
        self.engine.ingest(packet("qq", last="101.23", prev="100.01", sec=1))
        r = self.row(T + timedelta(seconds=1))
        self.assertEqual((r["估值源"], r["指数源"]), ("sina", "qq"))
        self.assertEqual(r["试算现差元"], calculate("101.23", "100.01", "4", "4.02", 900000)[1])

    def test_pair_plan(self):
        products = {ETF: {"跟踪指数代码": IDX}, "159919.SZ": {"跟踪指数代码": IDX}}
        groups = plan(products, [IDX, "950333.CSI"], "sina")
        self.assertEqual(list(groups[0]), ["sh000300", "sh510300_iopv", "sz159919_iopv"])
        f = ["沪深300", "1", "100", "101"] + [""] * 26 + ["2026-12-29", "10:00:02"]
        raw = (
            'var hq_str_sh000300="'
            + ",".join(f)
            + '";var hq_str_sh510300_iopv="2026-12-29,10:00:02,4.02";'
        )
        with patch("live_feed.request", return_value=(200, raw, "")):
            packet1 = read_batch(None, "sina", groups[0])
        self.assertEqual(len(packet1["values"]), 2)
        self.assertEqual(packet1["values"][0][2:4], ("101", "100"))

    def test_halt(self):
        for status, n in ((429, 1), (403, 1), (500, 3)):
            results = []
            with patch("live_feed.datetime") as dt, patch(
                "live_feed.read_batch", return_value={"http": status, "error": "HTTP"}
            ), patch.object(Event, "wait", return_value=False):
                dt.now.return_value = T
                stream(DAY, "sina", [1, 2, 3, 4], Event(), results.append, cycles=2)
            self.assertEqual(len(results), n)
            self.assertTrue(results[-1]["halt"])

    def test_run_replay(self):
        def emit(day, src, batches, stop, push):
            push(packet(src))
            stop.wait(2)

        with TemporaryDirectory() as tmp, patch("live_trial.OUT", Path(tmp)), patch(
            "live_trial.stream", side_effect=emit
        ), patch("live_trial.datetime", wraps=datetime) as dt:
            dt.now.return_value = T
            folder = run(self.engine, 1)
            snap = json.loads((folder / "peak.json").read_text())
            self.assertEqual(snap["试算数"], 1)
            report = review(TrialEngine(DAY, True), folder)
            self.assertEqual(report["曾试算"], 1)

    def test_watch_reconnect_and_halt(self):
        replies = [dict(http=None, error="Timeout")] * 8 + [
            packet(),
            dict(http=429, error="HTTP429"),
        ]
        seen = []
        with patch("live_feed.datetime") as dt, patch(
            "live_feed.read_batch", side_effect=replies
        ), patch.object(Event, "wait", return_value=False) as wait:
            dt.now.return_value = T
            stream(DAY, "sina", list(range(10)), Event(), seen.append, cycles=1, watch=True)
        self.assertEqual(len(seen), 10)
        self.assertFalse(seen[-2]["halt"])
        self.assertTrue(seen[-1]["halt"])
        self.assertEqual(max(c.args[0] for c in wait.call_args_list), 60)

    def test_lunch_resume(self):
        events = []
        noon = T.replace(hour=12)
        pm = T.replace(hour=13)
        with patch("live_feed.datetime") as dt, patch(
            "live_feed.read_batch", return_value=packet()
        ) as read, patch.object(Event, "wait", return_value=False):
            dt.now.side_effect = [noon, pm, pm, pm.replace(hour=15)]
            stream(DAY, "sina", [1], Event(), events.append, watch=True)
        read.assert_called_once()

    def test_watch_close(self):
        def emit(day, src, batches, stop, push, watch):
            push(packet(src))
            stop.wait(4)

        with TemporaryDirectory() as tmp, patch("live_trial.OUT", Path(tmp)), patch(
            "live_trial.stream", side_effect=emit
        ), patch("live_trial.datetime", wraps=datetime) as dt:
            dt.now.side_effect = [T, T, T.replace(hour=12), T.replace(hour=13), T.replace(hour=15)]
            folder = run(self.engine, None, seconds=0.01)
            ticks = [
                json.loads(line) for line in (folder / "刷新记录.jsonl").read_text().splitlines()
            ]
            self.assertEqual([t["时段"] for t in ticks], ["上午", "午休", "下午", "收盘"])
            self.assertEqual([t["试算数"] for t in ticks], [1, 0, 0, 0])
            self.assertEqual(
                json.loads((folder.parent / "morning.json").read_text())["时段"], "上午"
            )
            self.assertEqual(len(json.loads((folder.parent / "loop.json").read_text())), 2)
            self.assertEqual(json.loads((folder / "close.json").read_text())["时段"], "下午")
            self.assertEqual(
                (folder / "close.json").read_bytes(), (folder.parent / "recorded.json").read_bytes()
            )
