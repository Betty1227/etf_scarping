import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime
import iopv_probe as p


class ProbeTest(unittest.TestCase):
    def test_market(self):
        self.assertEqual(p.normalize("510300.SH"), p.normalize("510300"))
        self.assertEqual(p.normalize("159915.sz"), "159915.SZ")
        with self.assertRaises(ValueError):
            p.normalize("510300.SZ")
        self.assertFalse(p.symbol("930997.CSI", "qq", True))

    def test_prev(self):
        fields = (
            ["沪深300", "3891.6091", "3902.8422", "3899.9587"] + [""] * 26 + ["2026-12-28", "15:35:38"]
        )
        raw = 'var hq_str_sh000300="' + ",".join(fields) + '";'
        r = next(p.parse("sina", raw, True))
        self.assertEqual(r[2:4], ("3899.9587", "3902.8422"))
        t = datetime(2026, 12, 28, 16, tzinfo=p.TZ)
        self.assertEqual(p.check(r, t, {"指数名称": "沪深300", "样本表名称": ""}), "候选通过")
        self.assertIn("错日", p.check(r, t.replace(day=29), None))
        self.assertIn("名称", p.check(r, t, {"指数名称": "其他", "样本表名称": ""}))

    def test_qq(self):
        f = [""] * 82
        for n, v in [
            (1, "沪深300ETF"),
            (2, "510300"),
            (30, "20261228150000"),
            (78, "3.9741"),
            (81, "3.98"),
        ]:
            f[n] = v
        raw = 'v_sh510300="' + "~".join(f) + '";'
        self.assertEqual(next(p.parse("qq", raw, False))[2], "3.9741")
        self.assertEqual(list(p.parse("qq", raw.replace("v_sh510300", "v_sh510301"), False)), [])

    def run_source(self, reply, count=1):
        with tempfile.TemporaryDirectory() as tmp, patch(
            "iopv_probe.request", return_value=reply
        ) as req, patch("iopv_probe.time.sleep"):
            rows = p.collect(
                "sina",
                {f"{510300+i}.SH": {} for i in range(count)},
                False,
                SimpleNamespace(rounds=1, interval=3),
                Path(tmp),
            )
            return rows, req.call_count

    def test_limits(self):
        rows, n = self.run_source((429, "", "HTTP429"), 200)
        self.assertEqual(n, 1)
        self.assertEqual(rows[0]["状态"], "HTTP429")
        rows, n = self.run_source((200, "", ""), 200)
        self.assertEqual((n, len(rows)), (2, 200))

    def test_duplicate(self):
        raw = 'var hq_str_sh510300_iopv="2026-12-28,15:00:00,1";'
        self.assertEqual(self.run_source((200, raw * 2, ""))[0][0]["状态"], "重复")

    def test_session(self):
        with tempfile.TemporaryDirectory() as tmp, patch(
            "etfirst_review._load_session", side_effect=SystemExit
        ):
            p.review(["510300.SH"], Path(tmp))
            self.assertIn("unavailable", (Path(tmp) / "etfirst.jsonl").read_text())
