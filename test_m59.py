import unittest
from unittest.mock import patch
from datetime import datetime
from quotes import TZ
from cni_feed import verify, unique_ticks
from session_health import gaps, sleeps, awake


class TestM59(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 29, 14, 36, tzinfo=TZ)

        def packet(t):
            return dict(
                indexCode="CN5082",
                indexName="测试",
                item=["timestamp", "current", "close", "chg", "percent"],
                data=[[int(t.timestamp() * 1000), 100, 100, 0, 0]],
            )

        self.old = packet(self.now.replace(day=28))
        self.tick = packet(self.now)
        self.tick["data"][0][1:] = [101, 0, 1, "0.01"]

    def check(self, ref=100):
        return verify("2026-12-29", "CN5082.CNI", "测试", self.old, self.tick, self.now, ref)

    def test_close(self):
        self.assertEqual(self.check(), (self.now, 101, 100))
        self.assertRaises(ValueError, self.check, 99)
        self.old["data"][0][0] -= 86400000
        self.assertRaises(ValueError, self.check)

    def test_bad_fields(self):
        for col, val in [(0, int(self.now.timestamp() * 1000) + 1000), (1, 0), (3, -1), (4, 1)]:
            with patch.dict(self.tick, data=[self.tick["data"][0][:]]):
                self.tick["data"][0][col] = val
                self.assertRaises(ValueError, self.check)
        for change in [
            dict(indexCode="CN5075"),
            dict(indexName="其他"),
            dict(data=[]),
            dict(item=["current"] * 5),
        ]:
            with patch.dict(self.tick, change):
                self.assertRaises(ValueError, self.check)

    def test_repeat(self):
        r = dict(
            状态="候选", 指数="X", 源时间=self.now.isoformat(), 最新=101, 昨收=100, 接收="14:37"
        )
        self.assertEqual(
            unique_ticks([r, dict(r, 接收="14:36")])[r["源时间"]]["X"]["接收"], "14:36"
        )
        self.assertRaises(ValueError, unique_ticks, [r, dict(r, 最新=102)])

    def test_gaps(self):
        log = "2026-12-29 14:36:02 +0800 Sleep Idle Sleep\n2026-12-29 14:36:19 +0800 Wake Wake from Normal Sleep"
        ticks = [
            dict(计算时间=self.now.replace(second=s).isoformat(), 时段="下午")
            for s in (0, 20, 23, 40)
        ]
        self.assertEqual([r["判定"] for r in gaps(ticks, sleeps(log))], ["与空闲休眠吻合", "待查"])
        self.assertFalse(list(sleeps(log.replace("Idle Sleep", "Clamshell Sleep"))))

    @patch("session_health.sys.platform", "darwin")
    @patch("session_health.subprocess.Popen")
    def test_cleanup(self, popen):
        with awake(False):
            popen.assert_not_called()
        popen.return_value.poll.return_value = None
        with self.assertRaises(RuntimeError), awake(True):
            raise RuntimeError()
        popen.return_value.terminate.assert_called_once()
        popen.return_value.wait.assert_called_once()
