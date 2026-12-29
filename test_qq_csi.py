import unittest
from datetime import datetime
from quotes import TZ
from qq_csi import validate


class TestBatch(unittest.TestCase):
    def setUp(self):
        self.recv = datetime(2026, 12, 29, 14, 47, 35, tzinfo=TZ)
        self.info = {"指数名称": "光伏产业", "样本表名称": "光伏产业"}
        self.row = ["cs931151", "光伏产业", "1762.78", "1807.58", "20261229144647", ""]

    def test_delayed_candidate(self):
        self.assertEqual(validate([self.row], self.recv, self.info, "1807.5795"), "候选")
        self.assertEqual(validate([self.row], self.recv, self.info, None), "缺对照昨收")
        self.assertEqual(validate([self.row], self.recv, self.info, "1807.586"), "昨收冲突")

    def test_invalid(self):
        for batch in [[], [self.row] * 2]:
            self.assertNotEqual(validate(batch, self.recv, self.info, "1807.58"), "候选")
        for i, value in [
            (1, "其他"),
            (2, "0"),
            (4, "20261228144647"),
            (4, "20261229144736"),
            (4, "20261229113000"),
        ]:
            row = self.row.copy()
            row[i] = value
            self.assertNotEqual(validate([row], self.recv, self.info, "1807.58"), "候选")
