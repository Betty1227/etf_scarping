"""核对刷新断档与 macOS 空闲休眠。只保存相关时点，不保存系统日志原文。"""

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from quotes import TZ
from universe import export


@contextmanager
def awake(enabled):
    if not enabled:
        yield
        return
    if sys.platform != "darwin":
        raise ValueError("--keep-awake 仅支持 macOS")
    proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
    try:
        yield
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait()


def sleeps(log):
    start = None
    for line in log.splitlines():
        m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})\s+(Sleep|Wake)\s+(.+)", line)
        if not m:
            continue
        t = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S %z").astimezone(TZ)
        if m[2] == "Sleep":
            start = t if "Idle Sleep" in m[3] else None
        elif start and "Wake from" in m[3]:
            yield start, t
            start = None


def gaps(ticks, windows):
    windows = list(windows)
    last = None
    for tick in ticks:
        t = datetime.fromisoformat(tick["计算时间"])
        if last is not None and (t - last).total_seconds() > 10:
            match = next(
                (
                    (a, b)
                    for a, b in windows
                    if abs((a - last).total_seconds()) <= 6 and abs((b - t).total_seconds()) <= 6
                ),
                None,
            )
            yield dict(
                上帧=last.isoformat(),
                恢复=t.isoformat(),
                间隔秒=round((t - last).total_seconds(), 3),
                时段=tick["时段"],
                休眠=match[0].isoformat() if match else "",
                唤醒=match[1].isoformat() if match else "",
                判定="与空闲休眠吻合" if match else "待查",
            )
        last = t


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    args = p.parse_args()
    log = subprocess.check_output(["/usr/bin/pmset", "-g", "log"], text=True, errors="replace")
    with (args.folder / "刷新记录.jsonl").open() as f:
        rows = list(gaps(map(json.loads, f), sleeps(log)))
    export(
        args.folder / "断档核验.csv",
        ["上帧", "恢复", "间隔秒", "时段", "休眠", "唤醒", "判定"],
        rows,
    )
    print(len(rows), "断档，匹配", sum(bool(r["休眠"]) for r in rows))
