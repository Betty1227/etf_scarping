"""盘中多源对照实测（隔离诊断，不写入实时看板/正式榜单）。

每轮同时采集：
  1. 国泰海通灵犀 Skill：12 只分层指数，返回 date_time（毫秒时标）
  2. 上交所官方快照：000300，date+time（秒级时标）
  3. 新浪：sh000300，日期+时间
  4. 腾讯：sh000300，字段 30 的行情时刻

统一按「接收年龄 = 本机接收时刻 - 源时标」统计中位、P95、最大和三秒内比例。
所有时标均来自各源自身返回，不用接收时间补齐。

用法：
  python3 lingxi_trial.py --start-at 09:31:00 --seconds 900 --interval 3
  python3 lingxi_trial.py --rounds 1 --force        # 盘前/盘后自检
"""

import argparse
import json
import subprocess
import time
from datetime import datetime, time as dtime
from decimal import Decimal
from pathlib import Path
from statistics import median

import requests
from quotes import OUT, TZ, period

ROOT = Path(__file__).resolve().parent
NODE = ROOT / "lingxi_query.js"
CODES = (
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
SSE = "http://yunhq.sse.com.cn:32041/v1/sh1/snap/000300?list=name,last,prev_close,date,time"
SINA = "https://hq.sinajs.cn/list=sh000300"
QQ = "https://qt.gtimg.cn/q=sh000300"


def lingxi():
    started = datetime.now(TZ)
    p = subprocess.run(
        ["node", str(NODE), ",".join(CODES)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    received = datetime.now(TZ)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    d = json.loads(p.stdout)
    out = []
    for s in d.get("r", {}).get("stocks", []) or []:
        places = int(s.get("price_decimal_places") or 0)
        scale = Decimal(10) ** places
        out.append(
            {
                "code": s["code"],
                "name": s.get("name"),
                "source_time": int(s["date_time"]),
                "last": str(Decimal(s["last_price"]) / scale),
                "previous_close": str(Decimal(s["previous_close_price"]) / scale),
            }
        )
    return {"started": started, "received": received, "rows": out}


def parse_clock(day, date_str, time_str):
    date_str = str(date_str).strip()
    time_str = str(time_str).strip().replace(":", "").zfill(6)
    if len(date_str) == 8 and "-" not in date_str:
        date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    return datetime.strptime(
        f"{date_str} {time_str[:2]}:{time_str[2:4]}:{time_str[4:6]}",
        "%Y-%m-%d %H:%M:%S",
    ).replace(tzinfo=TZ)


def sse():
    started = datetime.now(TZ)
    r = requests.get(
        SSE,
        headers={"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"},
        timeout=(3, 6),
    )
    received = datetime.now(TZ)
    r.raise_for_status()
    d = r.json()
    snap = d["snap"]
    return {
        "started": started,
        "received": received,
        "clock": parse_clock(d["date"], d["date"], d["time"]),
        "last": str(snap[5]),
        "previous_close": str(snap[1]),
    }


def sina():
    started = datetime.now(TZ)
    r = requests.get(SINA, headers={"Referer": "https://finance.sina.com.cn"}, timeout=(3, 6))
    received = datetime.now(TZ)
    r.raise_for_status()
    text = r.content.decode("gbk", "ignore")
    body = text.split('"')[1]
    parts = body.split(",")
    return {
        "started": started,
        "received": received,
        "clock": parse_clock(None, parts[30], parts[31]),
        "last": parts[3],
        "previous_close": parts[2],
    }


def qq():
    started = datetime.now(TZ)
    r = requests.get(QQ, headers={"User-Agent": "Mozilla/5.0"}, timeout=(3, 6))
    received = datetime.now(TZ)
    r.raise_for_status()
    a = r.content.decode("gbk", "ignore").split('"')[1].split("~")
    return {
        "started": started,
        "received": received,
        "clock": parse_clock(None, a[30][:8], a[30][8:]),
        "last": a[3],
        "previous_close": a[4],
    }


def one_round(n):
    e = {"round": n, "requested": datetime.now(TZ).isoformat()}
    for name, fn in (("lingxi", lingxi), ("sse", sse), ("sina", sina), ("qq", qq)):
        try:
            r = fn()
            clock = r.pop("clock", None)
            e[name] = {
                "started": r["started"].isoformat(),
                "received": r["received"].isoformat(),
                **({"clock": clock.isoformat()} if clock else {}),
                **{k: v for k, v in r.items() if k not in ("started", "received")},
            }
        except Exception as exc:
            e[name] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    return e


def dist(ages):
    if not ages:
        return {}
    s = sorted(ages)
    return {
        "样本": len(s),
        "中位": round(median(s), 3),
        "P95": round(s[min(len(s) - 1, int(len(s) * 0.95))], 3),
        "最大": round(s[-1], 3),
        "三秒内": sum(a <= 3 for a in s),
        "三秒内比例": round(sum(a <= 3 for a in s) / len(s), 4),
        "负年龄": sum(a < 0 for a in s),
    }


def summarize(folder):
    entries = [json.loads(x) for x in (folder / "raw.jsonl").read_text(encoding="utf-8").splitlines()]
    ages = {"sse": [], "sina": [], "qq": []}
    ling = {}
    durations = []
    diffs = []
    for e in entries:
        recv = lambda src: datetime.fromisoformat(e[src]["received"])
        for src in ("sse", "sina", "qq"):
            b = e.get(src) or {}
            if b.get("clock") and not b.get("error"):
                ages[src].append((recv(src) - datetime.fromisoformat(b["clock"])).total_seconds())
        b = e.get("lingxi") or {}
        if b.get("rows"):
            t = datetime.fromisoformat(b["received"])
            durations.append((t - datetime.fromisoformat(b["started"])).total_seconds())
            for r in b["rows"]:
                at = datetime.fromtimestamp(r["source_time"] / 1000, TZ)
                item = ling.setdefault(r["code"], {"名称": r["name"], "ages": []})
                item["ages"].append((t - at).total_seconds())
        # 同轮点位一致性（灵犀 000300 与上交所快照）
        a = (e.get("lingxi") or {}).get("rows") or []
        lv = next((x["last"] for x in a if x["code"] == "SH000300"), None)
        sv = (e.get("sse") or {}).get("last")
        if lv and sv:
            try:
                diffs.append(float(Decimal(lv) - Decimal(sv)))
            except Exception:
                pass
    out = {
        "轮次": len(entries),
        "灵犀请求耗时": dist(durations),
        "对照源年龄": {k: dist(v) for k, v in ages.items()},
        "灵犀逐指数年龄": {
            k: {"名称": v["名称"], **dist(v["ages"])} for k, v in sorted(ling.items())
        },
        "同轮点位差": {
            "样本": len(diffs),
            "非零": sum(abs(x) > 1e-8 for x in diffs),
            "绝对最大": round(max((abs(x) for x in diffs), default=0), 4),
        },
    }
    (folder / "汇总.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def wait_until(hhmmss):
    if not hhmmss:
        return
    h, m, s = (int(x) for x in hhmmss.split(":"))
    now = datetime.now(TZ)
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    left = (target - now).total_seconds()
    if left > 0:
        print(f"等待至 {target.isoformat()}，剩余 {left:.0f} 秒", flush=True)
        time.sleep(left)
    print("开始采集", datetime.now(TZ).isoformat(), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-at", default="")
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    wait_until(a.start_at)
    folder = OUT / datetime.now(TZ).date().isoformat() / "盘中对照" / (
        "lingxi-" + datetime.now(TZ).strftime("%H%M%S%f")[:-3]
    )
    folder.mkdir(parents=True)
    print("目录:", folder, flush=True)
    began = time.monotonic()
    n = 0
    with (folder / "raw.jsonl").open("x") as log:
        while True:
            now = datetime.now(TZ)
            if not a.force and period(now) not in ("上午", "下午"):
                print("非连续交易时段，停止", flush=True)
                break
            e = one_round(n)
            print(
                json.dumps(
                    {
                        "round": n,
                        "at": e["requested"],
                        "lingxi": len((e.get("lingxi") or {}).get("rows", [])),
                        "err": {k: v.get("error") for k, v in e.items() if isinstance(v, dict) and v.get("error")},
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            print(json.dumps(e, ensure_ascii=False), file=log, flush=True)
            n += 1
            if a.rounds and n >= a.rounds:
                break
            if a.seconds and time.monotonic() - began >= a.seconds:
                break
            time.sleep(a.interval)
    print(json.dumps(summarize(folder), ensure_ascii=False, indent=2), flush=True)
    print("完成", folder, flush=True)


if __name__ == "__main__":
    main()
