import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from csi_gap import validate
from csi_review import match
from live_feed import PriorityPlan
from quotes import TZ


class GapTest(unittest.TestCase):
    def test_csi(self):
        day = "2026-12-29"
        k = "h30199.CSI"
        info = dict(指数名称="电力指数", 样本表名称="")
        base = dict(tradeDate=day, indexCode="H30199")
        e = dict(
            key=k,
            received=day + "T10:00:05+08:00",
            identity=dict(base, indexName="电力指数"),
            header=dict(base, current="110", closePre="100", change="10", tradeTime="10:00:00"),
        )
        self.assertEqual(validate(day, k, info, e, "100.004"), ("候选", 5))
        self.assertIsNone(validate(day, k, info, e, "100.006")[1])
        for change in (
            dict(indexCode="931151"),
            dict(tradeDate="2026-12-28"),
            dict(tradeTime="10:01:00"),
            dict(current="0"),
            dict(change="1"),
        ):
            self.assertIsNone(
                validate(day, k, info, dict(e, header=dict(e["header"], **change)))[1]
            )
        self.assertIsNone(validate(day, k, info, dict(e, identity=dict(base, indexName="其他")))[1])

    def test_history(self):
        now = datetime(2026, 12, 29, 10, tzinfo=TZ)
        later = now + timedelta(seconds=1)
        first = ("sina", now, now, Decimal("1.2"))
        self.assertEqual(match(now, now, [first])[0], first[:2] + (first[3],))
        for event in [
            ("qq", later, later, 1),
            ("qq", now, later, 1),
            ("qq", now - timedelta(seconds=6), now, 1),
        ]:
            self.assertIsNone(match(now, now, [event])[0])
        self.assertEqual(match(now, now, [first, ("qq", now, now, 1)])[1], "同秒估值冲突")

    def test_rotation(self):
        products = {f"{510300+i}.SH": {"跟踪指数代码": "000300.SH"} for i in range(10)}
        plan = PriorityPlan(products, ["000300.SH"], "sina", {"510300.SH"}, size=4)
        reached = set()
        for i in range(5):
            groups = plan.for_cycle(i)
            codes = [k for b in groups for k in b]
            self.assertIn("sh510300_iopv", codes)
            self.assertIn("sh000300", codes)
            self.assertEqual(len(set(codes)), 4)
            reached.update(codes)
        self.assertEqual(len(reached), 11)
