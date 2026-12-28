import csv
from datetime import datetime
import gzip
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, MagicMock

import requests
import pcf
import pcf_fetch as fetch
from pcf_schedule import due

DAY = "2026-12-25"
SH = "510300.SH"
SZ = "159915.SZ"


class CalendarTests(unittest.TestCase):
    def test_weekend_holiday_and_year(self):
        self.assertEqual(fetch.previous("2026-12-28"), DAY)
        self.assertEqual(fetch.previous("2026-02-24"), "2026-02-13")
        self.assertEqual(fetch.previous("2027-01-04"), "2026-12-31")
        self.assertEqual(fetch.previous("2026-01-05"), "2025-12-31")
        for bad in ["2026-12-26", "2027-01-01", "2028-01-03"]:
            self.assertRaises(ValueError, fetch.previous, bad)

    def test_missed_slots(self):
        self.assertEqual(due(datetime(2026, 12, 26, 10), []), [])
        self.assertEqual(due(datetime(2026, 12, 25, 8, 29), []), [])
        self.assertEqual(due(datetime(2026, 12, 25, 9, 1), ["08:30"]), ["09:00"])


class PcfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sh = fetch.archived(fetch.ARCHIVE, DAY, SH)[0]
        cls.sz = fetch.archived(fetch.ARCHIVE, DAY, SZ)[0]

    def test_live_samples(self):
        a = pcf.parse(self.sh, SH, DAY, "000300.SH")
        b = pcf.parse(self.sz, SZ, DAY, "399006.SZ")
        for r, expected in [
            (a, ("4.0073", 900000, "30143.45", "31553.45")),
            (b, ("2.2539", 1000000, "2867.96", "-168.04")),
        ]:
            self.assertEqual(r["状态"], pcf.OK)
            self.assertEqual(
                tuple(r[k] for k in ["昨日单位净值", "最小申赎单位", "昨日现金差额", "预估现金部分"]),
                expected,
            )

    def test_refuse_invalid_download(self):
        for old, new in [
            (b"20261225", b"20261224"),
            (b"20261224", b"20261223"),
            (b"510300", b"510301"),
        ]:
            self.assertRaises(ValueError, fetch.check, self.sh.replace(old, new, 1), SH, DAY)
        self.assertRaises(ValueError, fetch.check, b"<html>404</html>", SH, DAY)

    def test_bad_numbers_and_count(self):
        for old, new in [
            (b"4.0073", b"NaN"),
            (b"900000", b"1.2"),
            (b"4.0073", b"0"),
            (b"<RecordNumber>300", b"<RecordNumber>299"),
        ]:
            self.assertRaises(
                ValueError, pcf.parse, self.sh.replace(old, new, 1), SH, DAY, "000300.SH"
            )

    def test_status_and_conflict(self):
        for code, want in [("0", "否否"), ("1", "是是"), ("2", "是否"), ("3", "否是")]:
            a = self.sh.replace(
                b"<CreationRedemptionSwitch>1", b"<CreationRedemptionSwitch>" + code.encode()
            )
            r = pcf.parse(a, SH, DAY, "000300.SH")
            self.assertEqual(r["允许申购"] + r["允许赎回"], want)
        self.assertEqual(pcf.parse(self.sz, SZ, DAY, "000300.SH")["状态"], pcf.REVIEW)
        for old, new in [
            (b"<Publish>Y", b"<Publish>N"),
            (b"<DividendPerCU>0", b"<DividendPerCU>1"),
            (b"<NAV>2.2539", b"<NAV>1.4539"),
        ]:
            self.assertEqual(
                pcf.parse(self.sz.replace(old, new, 1), SZ, DAY, "399006.SZ")["状态"], pcf.REVIEW
            )

    def test_code_source(self):
        code = "159330.SZ"
        raw = fetch.archived(fetch.ARCHIVE, DAY, code)[0]
        idx = "000300.SH"
        self.assertEqual(pcf.parse(raw, code, DAY, idx, "different")["状态"], pcf.REVIEW)
        self.assertEqual(pcf.parse(raw, code, DAY, idx, pcf.hashes(DAY)[idx])["状态"], pcf.OK)
        self.assertEqual(
            pcf.parse(fetch.archived(fetch.ARCHIVE, DAY, "159673.SZ")[0], "159673.SZ", DAY, idx)[
                "指数核对"
            ],
            "官方沪深双代码",
        )

    def test_repeat_revision_and_integrity(self):
        with TemporaryDirectory() as t:
            folder = Path(t)
            for raw, version in [(self.sh, 1), (self.sh, 1), (self.sh + b"\n", 2), (self.sh, 3)]:
                self.assertEqual(fetch.save(folder, DAY, SH, raw, "test")["version"], version)
            raw, meta = fetch.archived(folder, DAY, SH)
            self.assertEqual(raw, self.sh)
            base = fetch.folder(folder, DAY, SH)
            self.assertEqual(len(list(base.glob("*.gz"))), 2)
            (base / (meta["sha256"] + ".xml.gz")).write_bytes(gzip.compress(b"bad"))
            self.assertRaises(ValueError, fetch.archived, folder, DAY, SH)

    @patch("pcf_fetch.time.sleep")
    def test_recover_network_and_skip(self, sleep):
        with TemporaryDirectory() as t:
            session = MagicMock()
            get = session.return_value.__enter__.return_value.get
            get.side_effect = requests.ConnectionError("offline")
            args = DAY, [SH], Path(t)
            self.assertIn(SH, fetch.collect(*args, session_factory=session))
            self.assertEqual(get.call_count, 3)
            get.side_effect = None
            get.return_value = MagicMock(status_code=200, content=self.sh)
            self.assertEqual(fetch.collect(*args, session_factory=session), {})
            self.assertEqual(fetch.collect(*args, session_factory=session), {})
            self.assertEqual(get.call_count, 4)
            get.return_value.status_code = 429
            errs = fetch.collect(
                DAY, [SH, "510050.SH"], Path(t), refresh=True, session_factory=session
            )
            self.assertEqual(len(errs), 2)
            self.assertEqual(get.call_count, 5)

    def test_replay_db_and_missing(self):
        with TemporaryDirectory() as t:
            out = Path(t)
            products = fetch.pool(DAY)
            rows = pcf.report(DAY, products, out, out)
            self.assertTrue(all(x["状态"] == pcf.MISSING for x in rows))
            full = pcf.report(DAY, products, fetch.ARCHIVE, out)
            self.assertEqual(len(full), 973)
            self.assertEqual({r["状态"] for r in full}, {pcf.OK})
            self.assertEqual(sum(bool(r["精度提示"]) for r in full), 4)
            with (out / DAY / "pcf" / "计算输入.csv").open(encoding="utf-8-sig") as f:
                data = list(csv.DictReader(f))
            with sqlite3.connect(out / "pcf.sqlite3") as db:
                dbrows = db.execute(
                    "SELECT etf,nav,unit,sha256 FROM pcf_ready WHERE day=? ORDER BY etf", (DAY,)
                ).fetchall()
            self.assertEqual(
                dbrows,
                sorted(
                    (r["ETF代码"], r["昨日单位净值"], int(r["最小申赎单位"]), r["SHA256"])
                    for r in data
                ),
            )
            self.assertTrue(any(r["昨日现金差额"].startswith("-") for r in data))
            self.assertEqual(len(data), 973)


if __name__ == "__main__":
    unittest.main()
