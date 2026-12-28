"""调度、预采与目录故障恢复。所有联网调用均为替身。"""

import csv
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import venues
import pcf_stage
import pcf_schedule
import pcf_fetch as fetch

DAY = "2026-12-28"


def page(code):
    result = MagicMock()
    result.json.return_value = [
        dict(metadata={"recordcount": 2}, data=[{"jjdm": f"ETF{code}申购赎回清单({DAY})"}])
    ]
    return result


class ScheduledTests(unittest.TestCase):
    @patch("venues.time.sleep")
    def test_catalogue_resume(self, sleep):
        with TemporaryDirectory() as root:
            dest = Path(root) / "SZ.partial"
            session = MagicMock()
            session.get.side_effect = [page("159915"), TimeoutError("test"), page("159919")]
            self.assertRaises(TimeoutError, venues.catalogue, DAY, "SZ", session, dest)
            self.assertEqual(json.loads(dest.read_text())["page"], 2)
            self.assertEqual(
                set(venues.catalogue(DAY, "SZ", session, dest)), {"159915.SZ", "159919.SZ"}
            )
            self.assertFalse(dest.exists())
            self.assertEqual(session.get.call_args.kwargs["params"]["tab1PAGENO"], 2)

    @patch("pcf_schedule.execute")
    def test_slot_only_once(self, call):
        with TemporaryDirectory() as folder, patch.object(pcf_schedule, "ARCHIVE", Path(folder)):
            clock = datetime(2026, 12, 28, 9, 1, tzinfo=fetch.TZ)
            pcf_schedule.tick(clock)
            pcf_schedule.tick(clock)
            call.assert_called_once_with(clock, "09:00")
            pcf_schedule.tick(clock.replace(minute=16))
            self.assertEqual(call.call_count, 2)

    @patch("pcf_schedule.prepare", side_effect=ValueError("同日样本缺失"))
    @patch("pcf_schedule.daily")
    def test_no_market_data_no_release(self, daily, prepare):
        with patch.object(pcf_schedule, "datetime") as dt:
            now = datetime(2026, 12, 28, 9, 1, tzinfo=fetch.TZ)
            dt.now.return_value = now
            self.assertRaises(ValueError, pcf_schedule.execute, now, None)
            daily.assert_not_called()

    def test_monday_official_samples(self):
        for k in ("510300.SH", "159915.SZ"):
            raw, _ = fetch.archived(fetch.ARCHIVE, DAY, k)
            self.assertEqual(fetch.check(raw, k, DAY).findtext("PreTradingDay"), "20261225")
            self.assertRaises(ValueError, fetch.check, raw, k, "2026-12-25")

    def test_unit_change_and_dividend(self):
        pool = fetch.pool("2026-12-25")
        a = pcf_stage.evaluate(DAY, pool["512010.SH"], fetch.ARCHIVE, {})
        self.assertEqual(
            (a["前日最小申赎单位"], a["最小申赎单位"], a["单位变更"], a["状态"]),
            (1000000, 3000000, "是", "通过"),
        )
        b = pcf_stage.evaluate(DAY, pool["159919.SZ"], fetch.ARCHIVE, {})
        self.assertEqual((b["红利金额"], b["原因"], b["状态"]), ("45900.00", "当日分红", "待核验"))

    def test_staging_does_not_write_daily(self):
        p = fetch.pool("2026-12-25")
        sub = {"510300.SH": p["510300.SH"], "159915.SZ": p["159915.SZ"]}
        with TemporaryDirectory() as t, patch.object(pcf_stage, "OUT", Path(t)), patch.object(
            pcf_stage, "watchlist", return_value=("2026-12-25", sub, sub)
        ):
            rows = pcf_stage.stage(DAY)
            self.assertTrue(all(r["状态"] == "仅预采" and r["交易日"] == DAY for r in rows))
            self.assertFalse((Path(t) / "pcf.sqlite3").exists())
            self.assertFalse((Path(t) / DAY / "pcf" / "计算输入.csv").exists())


if __name__ == "__main__":
    unittest.main()
