"""iFinD 高频行情 vs 腾讯 cs 中证接口 的盘中延迟校准（隔离诊断，不写入实时榜）。

每轮同时采：
  1. 同花顺 iFinD `security_highfreq_quotes`（real_time，Level-1，返回秒级 time）
  2. 腾讯 qt.gtimg.cn 批量（cs 前缀中证专有码 + sh/sz 常规码，字段 30 行情时刻）

统计：
  - 各源「接收年龄 = 本机接收时刻 - 源自身时标」的中位/P95/最大/三秒内比例
  - 同轮「腾讯时标 - iFinD 时标」的偏移分布，判断腾讯 cs 的滞后是否恒定
  - 同轮点位差，判断两源是否指向同一时点的数值

用法：
  python3 ifind_calib.py --start-at 09:31:00 --seconds 600 --interval 3
  python3 ifind_calib.py --rounds 1 --force          # 盘前/盘后自检
"""

import argparse
import json
import subprocess
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from statistics import median, pstdev

import requests
from quotes import OUT, TZ, period

ROOT = Path(__file__).resolve().parent
NODE = ROOT / "ifind_query.js"

# iFinD 代码 -> 腾讯代码
SAMPLES = {
    "H30199.CSI": "csH30199",
    "H30007.CSI": "csH30007",
    "930651.CSI": "cs930651",
    "931079.CSI": "cs931079",
    "932000.CSI": "cs932000",
    "000985.CSI": "cs000985",
    "000922.CSI": "cs000922",
    "950125.CSI": "cs950125",
    "000300.SH": "sh000300",
    "000905.SH": "sh000905",
    "000852.SH": "sh000852",
    "000688.SH": "sh000688",
    "399006.SZ": "sz399006",
    "399989.SZ": "sz399989",
    "980017.SZ": "sz980017",
}
QQ_URL = "https://qt.gtimg.cn/q=" + ",".join(SAMPLES.values())


def parse_clock(text):
    """接受 YYYYMMDDHHMMSS 或 'YYYY-MM-DD HH:MM:SS'。"""
    s = str(text).strip().replace("-", "").replace(":", "").replace(" ", "")
    return datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=TZ)


def ifind():
    started = datetime.now(TZ)
    p = subprocess.run(
        ["node", str(NODE), ",".join(SAMPLES), "最新价,涨跌幅"],
        capture_output=True, text=True, timeout=30,
    )
    received = datetime.now(TZ)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    d = json.loads(p.stdout)
    if d.get("code") != 1:
        raise RuntimeError(f"ifind code={d.get('code')} msg={d.get('msg')}")
    rows = []
    tab = (d.get("data") or {}).get("tables") or []
    if tab:
        head = tab[0]
        idx = {k: i for i, k in enumerate(head)}
        for r in tab[1:]:
            rows.append({
                "code": r[idx["证券代码"]],
                "name": r[idx["证券简称"]],
                "clock": parse_clock(r[idx["time"]]).isoformat(),
                "last": r[idx["最新价"]],
                "change": r[idx.get("涨跌幅", len(r) - 1)] if "涨跌幅" in idx else "",
            })
    return {"started": started, "received": received, "rows": rows, "vol": (d.get("data") or {}).get("dataVol")}


def qq():
    started = datetime.now(TZ)
    r = requests.get(QQ_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=(3, 6))
    received = datetime.now(TZ)
    r.raise_for_status()
    text = r.content.decode("gbk", "ignore")
    rows = []
    for sym, body in __import__("re").findall(r'(?:hq_str_|v_)(\w+)="([^"]*)"', text):
        if not body:
            continue
        f = body.split("~")
        if len(f) < 32 or f[2] != sym[2:]:
            continue
        rows.append({
            "sym": sym,
            "name": f[1],
            "clock": parse_clock(f[30]).isoformat(),
            "last": f[3],
            "previous_close": f[4],
        })
    return {"started": started, "received": received, "rows": rows}


def one_round(n):
    e = {"round": n, "requested": datetime.now(TZ).isoformat()}
    for name, fn in (("ifind", ifind), ("qq", qq)):
        try:
            r = fn()
            e[name] = {
                "started": r["started"].isoformat(),
                "received": r["received"].isoformat(),
                "rows": r["rows"],
                **({"vol": r["vol"]} if "vol" in r else {}),
            }
        except Exception as exc:
            e[name] = {"error": f"{type(exc).__name__}: {str(exc)[:150]}"}
    return e


def dist(a):
    if not a:
        return {}
    s = sorted(a)
    return {
        "样本": len(s),
        "中位": round(median(s), 3),
        "P95": round(s[min(len(s) - 1, int(len(s) * 0.95))], 3),
        "最大": round(s[-1], 3),
        "最小": round(s[0], 3),
        "标准差": round(pstdev(s), 3) if len(s) > 1 else 0,
        "三秒内": sum(x <= 3 for x in s),
        "三秒内比例": round(sum(x <= 3 for x in s) / len(s), 4),
        "负年龄": sum(x < 0 for x in s),
    }


def summarize(folder):
    entries = [json.loads(x) for x in (folder / "raw.jsonl").read_text(encoding="utf-8").splitlines()]
    ages = {"ifind": {}, "qq": {}}
    offsets, price_diffs, durations = {}, {}, []
    errors = {"ifind": 0, "qq": 0}
    for e in entries:
        fi, fq = e.get("ifind") or {}, e.get("qq") or {}
        if fi.get("error"):
            errors["ifind"] += 1
        if fq.get("error"):
            errors["qq"] += 1
        ti = datetime.fromisoformat(fi["received"]) if fi.get("received") else None
        tq = datetime.fromisoformat(fq["received"]) if fq.get("received") else None
        if ti and fi.get("started"):
            durations.append((ti - datetime.fromisoformat(fi["started"])).total_seconds())
        imap = {r["code"]: r for r in fi.get("rows") or []}
        qmap = {next((k for k, v in SAMPLES.items() if v == r["sym"]), None): r for r in fq.get("rows") or []}
        for code, ir in imap.items():
            ages["ifind"].setdefault(code, []).append((ti - datetime.fromisoformat(ir["clock"])).total_seconds())
        for code, qr in qmap.items():
            if not code or not tq:
                continue
            ages["qq"].setdefault(code, []).append((tq - datetime.fromisoformat(qr["clock"])).total_seconds())
            ir = imap.get(code)
            if ir:
                off = (datetime.fromisoformat(qr["clock"]) - datetime.fromisoformat(ir["clock"])).total_seconds()
                offsets.setdefault(code, []).append(off)
                try:
                    price_diffs.setdefault(code, []).append(float(Decimal(qr["last"]) - Decimal(ir["last"])))
                except Exception:
                    pass
    group = lambda code: "中证专有(.CSI)" if code.endswith(".CSI") else "交易所口径(.SH/.SZ)"
    out = {
        "轮次": len(entries),
        "错误轮次": errors,
        "iFinD请求耗时": dist(durations),
        "接收年龄": {src: {k: {"腾讯码": SAMPLES.get(k), **dist(v)} for k, v in sorted(dct.items())} for src, dct in ages.items()},
        "腾讯相对iFinD时标偏移": {
            k: {"分组": group(k), "腾讯码": SAMPLES.get(k), **dist(v)} for k, v in sorted(offsets.items())
        },
        "分组偏移": {},
        "同轮点位差": {k: {"样本": len(v), "非零": sum(abs(x) > 1e-6 for x in v),
                        "绝对最大": round(max((abs(x) for x in v), default=0), 4)}
                    for k, v in sorted(price_diffs.items())},
    }
    for g in ("中证专有(.CSI)", "交易所口径(.SH/.SZ)"):
        vals = [x for k, v in offsets.items() if group(k) == g for x in v]
        if vals:
            out["分组偏移"][g] = dist(vals)
            out["分组偏移"][g]["说明"] = "正数=腾讯时标更新，负数=腾讯滞后"
    (folder / "汇总.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def wait_until(hhmmss):
    if not hhmmss:
        return
    h, m, s = (int(x) for x in hhmmss.split(":"))
    now = datetime.now(TZ)
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    if target < now:
        target = target.replace(day=target.day + 1) if False else None
    if target and target > now:
        print(f"等待至 {target.isoformat()}", flush=True)
        time.sleep((target - datetime.now(TZ)).total_seconds())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-at", default="")
    ap.add_argument("--seconds", type=int, default=600)
    ap.add_argument("--interval", type=float, default=3)
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    wait_until(a.start_at)
    folder = OUT / datetime.now(TZ).strftime("%Y-%m-%d") / "iFinD校准" / datetime.now(TZ).strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    rounds = a.rounds or (0 if a.seconds else 1)
    start = time.monotonic()
    n = 0
    with (folder / "raw.jsonl").open("x") as f:
        while True:
            if rounds and n >= rounds:
                break
            if not rounds and time.monotonic() - start >= a.seconds:
                break
            if n and not a.force:
                time.sleep(max(0, start + n * a.interval - time.monotonic()))
            now = datetime.now(TZ)
            if not a.force and period(now) not in ("上午", "下午"):
                print("非交易时段，停止", now.isoformat(), flush=True)
                break
            e = one_round(n)
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
            f.flush()
            fi, fq = e.get("ifind") or {}, e.get("qq") or {}
            print(now.strftime("%H:%M:%S"), "ifind", len(fi.get("rows") or []),
                  fi.get("error", ""), "qq", len(fq.get("rows") or []), fq.get("error", ""), flush=True)
            n += 1
    out = summarize(folder)
    print(json.dumps({"轮次": out["轮次"], "iFinD请求耗时": out["iFinD请求耗时"],
                      "分组偏移": out["分组偏移"]}, ensure_ascii=False, indent=2), flush=True)
    return folder


if __name__ == "__main__":
    main()
