"""国泰海通灵犀（Lingxi）指数行情隔离探测。

只写诊断目录，不进入实时看板、试算或正式榜单。
每次请求经 lingxi_query.js 调 Skill 的 marketdata-tool，
按返回的 date_time（毫秒时标）计算“接收年龄 = 本机接收时刻 - 源时标”。

用法：
  python3 lingxi_probe.py --seconds 900            # 盘中每 3 秒一轮
  python3 lingxi_probe.py --rounds 5 --force       # 盘后冒烟
"""

import argparse
import json
import subprocess
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from statistics import median

from quotes import OUT, TZ, period

ROOT = Path(__file__).resolve().parent
NODE = ROOT / "lingxi_query.js"
DEFAULT_CODES = (
    "SH000300",
    "SH000905",
    "SH000852",
    "SH000688",
    "SH000016",
    "SH000015",
    "SH000510",
    "SH000680",
    "SZ399006",
    "SZ399001",
    "SZ399989",
    "SZ980017",
)


def query(codes):
    started = datetime.now(TZ)
    p = subprocess.run(
        ["node", str(NODE), ",".join(codes)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    received = datetime.now(TZ)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    return started, received, json.loads(p.stdout)


def rows(payload):
    out = []
    for s in payload.get("r", {}).get("stocks", []) or []:
        places = int(s.get("price_decimal_places") or 0)
        scale = Decimal(10) ** places
        out.append(
            {
                "code": s.get("code"),
                "name": s.get("name"),
                "date_time": s.get("date_time"),
                "last": str(Decimal(s["last_price"]) / scale),
                "previous_close": str(Decimal(s["previous_close_price"]) / scale),
                "change_rate": s.get("change_rate"),
            }
        )
    return out


def probe(codes, seconds, interval, rounds, force):
    began = time.monotonic()
    folder = OUT / datetime.now(TZ).date().isoformat() / "替代源探测" / (
        "lingxi-" + datetime.now(TZ).strftime("%H%M%S%f")[:-3]
    )
    folder.mkdir(parents=True)
    n = 0
    with (folder / "raw.jsonl").open("x") as log:
        while True:
            now = datetime.now(TZ)
            if not force and period(now) not in ("上午", "下午"):
                print("非连续交易时段，停止。加 --force 可在盘后冒烟。")
                break
            entry = {"round": n, "requested": now.isoformat()}
            try:
                started, received, payload = query(codes)
                entry.update(
                    started=started.isoformat(),
                    received=received.isoformat(),
                    rows=rows(payload),
                )
            except (subprocess.SubprocessError, ValueError, RuntimeError) as exc:
                entry["error"] = str(exc)
            print(
                json.dumps(
                    {
                        "round": n,
                        "received": entry.get("received"),
                        "rows": len(entry.get("rows", [])),
                        "error": entry.get("error"),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            print(json.dumps(entry, ensure_ascii=False), file=log, flush=True)
            n += 1
            if rounds and n >= rounds:
                break
            if seconds and time.monotonic() - began >= seconds:
                break
            time.sleep(interval)
    return folder


def summarize(folder):
    samples = {}
    rounds = 0
    for line in (folder / "raw.jsonl").read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        rounds += 1
        if e.get("error"):
            continue
        recv = datetime.fromisoformat(e["received"])
        for r in e.get("rows", []):
            try:
                at = datetime.fromtimestamp(int(r["date_time"]) / 1000, TZ)
            except (TypeError, ValueError, OverflowError):
                continue
            age = (recv - at).total_seconds()
            item = samples.setdefault(r["code"], {"name": r["name"], "ages": []})
            item["name"] = r["name"]
            item["ages"].append(round(age, 3))

    summary = {"轮次": rounds, "指数": {}}
    for code, item in sorted(samples.items()):
        ages = sorted(item["ages"])
        summary["指数"][code] = {
            "名称": item["name"],
            "样本": len(ages),
            "年龄中位": round(median(ages), 3),
            "年龄P95": ages[min(len(ages) - 1, int(len(ages) * 0.95))],
            "年龄最大": ages[-1],
            "三秒内": sum(a <= 3 for a in ages),
            "负年龄": sum(a < 0 for a in ages),
        }
    (folder / "汇总.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default=",".join(DEFAULT_CODES))
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    codes = [c.strip() for c in a.codes.split(",") if c.strip()]
    folder = probe(
        codes,
        a.seconds,
        a.interval,
        a.rounds or (0 if a.seconds else 1),
        a.force,
    )
    print(json.dumps(summarize(folder), ensure_ascii=False, indent=2))
    print("目录:", folder)


if __name__ == "__main__":
    main()
