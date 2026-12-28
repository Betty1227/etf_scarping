"""在临时目录测三秒计算调度。替换网络采集为空，不生成或写入盘中报价。"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import market
from quotes import Engine
from pcf_fetch import OUT, TZ


def verify():
    day = "2026-12-28"
    engine = Engine(day, True)
    start = datetime.now(TZ)
    events = list(market.evidence(day))
    for event in events[:6]:
        engine.ingest(event)
    clock = datetime.fromisoformat(events[5]["received"])

    def now(tz):
        return clock + (datetime.now(tz) - start)

    with TemporaryDirectory() as tmp, patch("market.OUT", Path(tmp)), patch(
        "market.scan", return_value=[]
    ), patch("market.datetime") as fake:
        fake.now.side_effect = now
        market.live(engine, 5)
        ticks = [
            json.loads(line)
            for line in (Path(tmp) / day / "预采试算/刷新记录.jsonl").read_text().splitlines()
        ]
    dates = [datetime.fromisoformat(r["计算时间"]) for r in ticks]
    intervals = [(t2 - t1).total_seconds() for t1, t2 in zip(dates, dates[1:])]
    report = {
        "类型": "离线调度测试，冻结真实峰值样本，不联网，无新增行情，计算时刻沿用回放时间轴",
        "测试开始": start.isoformat(),
        "间隔秒": intervals,
        "中位数 / P95 / 最大值": market.stats(intervals),
        "刷新记录": ticks,
    }
    assert len(ticks) == 5 and ticks[0]["试算数"] > 0 and ticks[-1]["试算数"] == 0
    print(report["中位数 / P95 / 最大值"])
    (OUT / day / "预采回放/调度验证.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    verify()
