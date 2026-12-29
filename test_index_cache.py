import unittest
from index_cache import cached_close, check
from decimal import Decimal


class CloseTest(unittest.TestCase):
    day = "2026-12-29"
    key = "931151.CSI"

    def verify(self, old="1807.5795", **changes):
        row = dict(
            tradingDay="20261229",
            time="093312000",
            closePrice="17950130",
            preClosePrice="18075795",
            percentageChange="-0.70",
            received="2026-12-29T09:33:27.456447+08:00",
        )
        return check(
            self.day, self.key, "etfirst", dict(row, **changes), Decimal(old) if old else None
        )

    def test_scale(self):
        state, data = self.verify()
        self.assertEqual(state, "一致")
        self.assertEqual(data["previous"], "1807.5795")
        self.assertGreater(data["age"], 3)

    def test_stale(self):
        for bad in [
            dict(tradingDay="20261228"),
            dict(time="093400000"),
            dict(time="091000000"),
            dict(time=None),
        ]:
            self.assertNotEqual(self.verify(**bad)[0], "一致")

    def test_invalid(self):
        for bad in [
            dict(preClosePrice=0),
            dict(closePrice="NaN"),
            dict(productCode="999999"),
            dict(percentageChange=1),
        ]:
            self.assertNotEqual(self.verify(**bad)[0], "一致")
        self.assertNotEqual(self.verify(None)[0], "一致")
        self.assertNotEqual(self.verify("1807.58")[0], "一致")

    def test_lookup(self):
        cache = dict(
            day=self.day,
            previous_day="2026-12-28",
            kind="价格指数",
            sources={"etfirst": {self.key: self.verify()[1]}},
        )
        self.assertEqual(cached_close(cache, self.day, self.key, "etfirst"), Decimal("1807.5795"))
        for day, src, kind, seen in [
            ("2026-12-30", "etfirst", "价格指数", None),
            (self.day, "qq", "价格指数", None),
            (self.day, "etfirst", "全收益", None),
            (self.day, "etfirst", "价格指数", "1807.58"),
        ]:
            with self.assertRaises((ValueError, KeyError)):
                cached_close(cache, day, self.key, src, kind, seen)
