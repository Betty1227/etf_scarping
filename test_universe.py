import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from inputs import load, SOURCE, FILES, split_code
from constituents import market, source, EVIDENCE
from universe import ACCEPT, CHECK, DROP, DAY, classify, run, quote_ids, export


class RuleTest(unittest.TestCase):
    def setUp(self):
        self.main = {"159919": [dict(A="159919", suffix="", line=5, B="测试ETF")]}
        self.link = {
            "159919": [
                dict(
                    A="159919.SZ",
                    B="宽",
                    suffix="SZ",
                    line=9,
                    C="测试ETF",
                    T="000300.SH",
                    U="沪深300",
                    X="深圳证券交易所",
                )
            ]
        }
        self.ev = {"000300.SH": dict(counts={"沪A": 2}, date=DAY, name="沪深300")}
        self.venues = {"159919.SZ": ["深市清单", ""]}

    def evaluate(self):
        return classify(self.main, self.link, self.ev, self.venues, DAY, DAY)[0]["处理"]

    def test_index_not_etf_market(self):
        self.assertEqual(self.evaluate(), ACCEPT)
        self.assertEqual(quote_ids("000300.SH"), ("1.000300", "sh000300"))
        self.assertEqual(quote_ids("h30269.CSI"), ("2.H30269", ""))
        self.assertEqual(split_code("321.0"), ("000321", ""))
        self.assertRaises(ValueError, split_code, "123456.BAD")

    def test_duplicate_mapping(self):
        self.link["159919"] *= 2
        self.assertEqual(self.evaluate(), CHECK)

    def test_duplicate_primary(self):
        self.main["159919"] *= 2
        self.assertEqual(self.evaluate(), CHECK)

    def test_unmatched(self):
        self.link.clear()
        self.assertEqual(self.evaluate(), CHECK)

    def test_market_conflict(self):
        self.link["159919"][0]["X"] = "上海证券交易所"
        self.assertEqual(self.evaluate(), CHECK)

    def test_unknown_type(self):
        self.link["159919"][0]["B"] = "?"
        self.assertEqual(self.evaluate(), CHECK)

    def test_no_sample(self):
        self.ev.clear()
        self.assertEqual(self.evaluate(), CHECK)

    def test_not_listed(self):
        self.venues.clear()
        self.assertEqual(self.evaluate(), CHECK)

    def test_dates(self):
        self.ev["000300.SH"]["date"] = "2026-12-24"
        self.assertRaises(ValueError, self.evaluate)

    def test_market_rules(self):
        for code, group in [
            ("302132", "深A"),
            ("689009", "存托凭证"),
            ("688001", "沪A"),
            ("900901", "B股"),
            ("920000", "北交所或股转"),
            ("00700", "疑似港股"),
        ]:
            self.assertEqual(market(code), group)
        self.assertIn("cnindex", source("399850.SZ"))
        self.assertEqual(market("000001", "上海证券交易所"), "待识别")

    def test_non_a_or_missing(self):
        for name, expected in [
            ("B股", DROP),
            ("香港证券交易所", DROP),
            ("北京证券交易所", DROP),
            ("存托凭证", CHECK),
            ("待识别", CHECK),
        ]:
            self.ev["000300.SH"]["counts"] = {"沪A": 2, name: 1}
            self.assertEqual(self.evaluate(), expected)

    def test_csv_safe(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "check.csv"
            export(path, ["名称"], [{"名称": "=4+4"}])
            self.assertIn("'=4+4", path.read_text(encoding="utf-8-sig"))


@unittest.skipUnless(all((SOURCE / f).exists() for f in FILES), "需要原始 Excel")
class SnapshotTest(unittest.TestCase):
    def test_default_export(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = run(output=root)

            def read(name):
                with (root / (name + ".csv")).open(encoding="utf-8-sig") as f:
                    return list(csv.DictReader(f))

            self.assertEqual(
                (summary["主表去重"], summary["关系表去重"], summary["仅关系表"]), (1727, 1760, 33)
            )
            self.assertEqual(
                summary["初筛"], {"初筛候选": 1285, "类型剔除": 344, "增强剔除": 55, "疑似跨市场": 43}
            )
            self.assertEqual(summary["判定"], {ACCEPT: 973, DROP: 659, CHECK: 95})
            by_code = {x["ETF代码"]: x for x in read("全部判定")}
            self.assertEqual(len(by_code), 1727)
            for status in (ACCEPT, DROP, CHECK):
                rows = read(status)
                self.assertEqual(len(rows), summary["判定"][status])
                for r in rows:
                    self.assertEqual(r, by_code[r["ETF代码"]])
                    self.assertEqual(r["处理"], status)
            for code in ["510300.SH", "159919.SZ", "159915.SZ", "512130.SH", "563020.SH"]:
                self.assertEqual(by_code[code]["处理"], ACCEPT)
            for code in [
                "562070.SH",
                "159677.SZ",
                "517160.SH",
                "159976.SZ",
                "159719.SZ",
                "510210.SH",
                "159066.SZ",
            ]:
                self.assertEqual(by_code[code]["处理"], DROP)
            self.assertEqual(by_code["510500.SH"]["处理"], CHECK)
            self.assertEqual(by_code["563020.SH"]["跟踪指数代码"], "h30269.CSI")
            self.assertEqual(by_code["512130.SH"]["名称提示"], "更名已核实")
            self.assertEqual(len(read("指数映射")), 373)
            selected = read("纳入指数")
            self.assertEqual(len({x["指数代码"] for x in selected}), 280)
            mapped = {}
            for row in selected:
                self.assertEqual(row["样本日"], DAY)
                for code in row["关联ETF"].split(" | "):
                    self.assertNotIn(code, mapped)
                    mapped[code] = row["指数代码"]
            self.assertEqual(mapped, {x["ETF代码"]: x["跟踪指数代码"] for x in read("纳入")})


if __name__ == "__main__":
    unittest.main()
