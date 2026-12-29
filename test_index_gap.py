from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
import tempfile
import json
import index_gap as ig


class IndexGapTest(TestCase):
    def setUp(self):
        self.meta = dict(
            indexCd="931151",
            indexName="光伏产业",
            indexFullName="中证光伏产业指数",
            closePrice="1807.58",
            dataDate="20261228",
            yieldDate="20261228",
        )
        self.meta["yield"] = 0.54
        self.detail = dict(
            code="931151",
            name="中证光伏产业指数",
            tradingDay="20261228",
            time="161447000",
            closePrice="18075795",
            preClosePrice="17979547",
            percentageChange="0.54",
            received="2026-12-29T09:14:37+08:00",
        )

    def verify(self, **changes):
        return ig.validate(
            "2026-12-28", "931151.CSI", "光伏产业", self.meta, dict(self.detail, **changes)
        )

    def test_date(self):
        self.assertEqual(self.verify(), "盘后候选通过")
        self.assertEqual(self.verify(tradingDay="20261229"), "日期不符")
        self.assertEqual(self.verify(time="142500000"), "非收盘数据")
        self.assertEqual(self.verify(time=None), "缺详情行情字段")

    def test_code_name(self):
        self.assertEqual(self.verify(code="931150"), "代码不符")
        self.assertEqual(self.verify(name="其他指数"), "全称待核验")
        self.meta["indexName"] = "错误简称"
        self.assertEqual(self.verify(), "简称待核验")

    def test_precision(self):
        self.assertEqual(self.verify(closePrice="18070000"), "点位差异")
        self.assertEqual(self.verify(preClosePrice="0"), "字段异常")
        self.assertEqual(self.verify(percentageChange="0.55"), "涨幅差异")
        self.assertEqual(self.verify(percentageChange="NaN"), "涨幅差异")

    def test_stop(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ig, "OUT", Path(tmp)), patch.object(
            ig.er, "_load_session", return_value={}
        ), patch.object(ig.er, "_post", side_effect=RuntimeError("HTTP 429")) as req:
            folder = ig.collect(["931151.CSI", "930050.CSI"])
            self.assertEqual(req.call_count, 1)
            self.assertEqual(json.loads((folder / "samples.jsonl").read_text())["error"], "429")
