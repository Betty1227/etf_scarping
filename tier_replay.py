"""将两份实测日志合并为独立的历史分级回放。"""

import argparse
import json
from pathlib import Path
from datetime import datetime, timedelta
from live_review import lines, verify_cash
from live_trial import TrialEngine
from market import atomic


def replay(engine, batch, feed):
    engine.enable_delayed()
    events = [
        dict(e, provider="qq", error="" if e["http"] == 200 else "请求失败") for e in lines(batch)
    ]
    start = datetime.fromisoformat(events[0]["received"])
    end = datetime.fromisoformat(events[-1]["received"])
    for e in lines(feed):
        at = datetime.fromisoformat(e["received"])
        if at > end + timedelta(seconds=3):
            break
        if start - timedelta(seconds=45) <= at <= end and not any(
            x.startswith("cs") for x in e["ids"]
        ):
            events.append(e)
    events.sort(key=lambda e: e["received"], reverse=True)
    now = start
    while now <= end:
        while events and datetime.fromisoformat(events[-1]["received"]) <= now:
            engine.ingest(events.pop())
        snap = engine.snapshot(now)
        for r in snap["明细"]:
            if r["试算现差元"] is not None:
                verify_cash(r)
        print(now, snap["近实时试算数"], snap["延迟试算数"], snap["暂不可用数"])
        yield snap
        now += timedelta(seconds=3)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    for arg in ("close", "batch", "feed"):
        p.add_argument(arg, type=Path)
    a = p.parse_args()
    engine = TrialEngine(a.day, True, json.loads(a.close.read_text())).prioritize()
    atomic(a.batch.parent / "分级回放.json", list(replay(engine, a.batch, a.feed)))
