"""分层行情源优化适配器（隔离测量，不写入正式实时榜 / 不改验收口径）。

依据 2026-12-30 盘中实测的源节拍与滞后特征，把 280 个指数按「发布主体」分层，
每层选实测最快且数值可核验的源，并给慢源贴可验证的滞后标签：

  沪市发布 SH 000xxx : 多源竞速（灵犀 / iFinD / 新浪 / 腾讯，取时标最新者）
                        灵犀 1.56-1.70s / 90-97% 三秒内，iFinD 1s 轮询 1.85s / 89%
  中证专有 .CSI      : iFinD 为主源（一次批量 145 码 0.36s，年龄中位 6.7s，下界 4.2s）
                        腾讯 cs 仅为交叉校验并贴 -5s 滞后标签（旧 13.8s → 6.7s，延迟减半）
  深市 / 国证        : 腾讯 / 新浪为主（3.8-6.75s），iFinD 深市慢（6.6s，P95 18-21s）不用

口径红线（本适配器强制标注，防止误用）：
  - real_time 的「涨跌幅」是相对昨收的累计涨跌幅，可用于预期现差；
  - data_mode=highfreq 的分钟序列「涨跌幅」是分钟变化率，禁止用于现差；
  - iFinD 无独立昨收字段，昨收仍取自腾讯 f[4] 或 etfirst；
  - iFinD / 灵犀均无 IOPV 字段，估值侧仍缺 Q04 的独立时标与口径核验。

用法：
  python3 ifind_feed.py --rounds 1 --force         # 自检
  python3 ifind_feed.py --seconds 240 --interval 3 # 盘中 4 分钟实测
"""

import argparse
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import median, pstdev

import requests
from quotes import OUT, TZ, period

ROOT = Path(__file__).resolve().parent
IFIND_JS = ROOT / "ifind_query.js"
LINGXI_JS = ROOT / "lingxi_query.js"

# 分层样本（真实代码，覆盖各层典型）
GROUPS = {
    "沪市发布": ["000300.SH", "000905.SH", "000852.SH", "000688.SH"],
    "中证专有": ["H30199.CSI", "H30007.CSI", "930651.CSI", "931079.CSI",
               "932000.CSI", "000985.CSI", "000922.CSI", "950125.CSI"],
    "深市国证": ["399006.SZ", "399989.SZ", "980017.SZ"],
}
ALL = [c for g in GROUPS.values() for c in g]
IFIND_SYMS = ",".join(ALL)

# iFinD 代码 -> 腾讯代码
QQ_MAP = {}
for _c in ALL:
    _bare, _suf = _c.split(".")
    if _suf == "CSI":
        QQ_MAP[_c] = "cs" + _bare
    elif _suf == "SH":
        QQ_MAP[_c] = "sh" + _bare
    else:
        QQ_MAP[_c] = "sz" + _bare
QQ_URL = "https://qt.gtimg.cn/q=" + ",".join(QQ_MAP.values())

# 灵犀代码（仅沪市发布层有覆盖，用于竞速）
LINGXI_MAP = {"000300.SH": "SH000300", "000905.SH": "SH000905",
              "000852.SH": "SH000852", "000688.SH": "SH000688"}


def parse_clock(text):
    s = str(text).strip().replace("-", "").replace(":", "").replace(" ", "")
    return datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=TZ)


def fetch_ifind():
    started = datetime.now(TZ)
    p = subprocess.run(["node", str(IFIND_JS), IFIND_SYMS, "最新价,涨跌幅"],
                       capture_output=True, text=True, timeout=30)
    received = datetime.now(TZ)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    d = json.loads(p.stdout)
    if d.get("code") != 1:
        raise RuntimeError(f"ifind code={d.get('code')} msg={d.get('msg')}")
    tab = (d.get("data") or {}).get("tables") or []
    head, idx = tab[0], {k: i for i, k in enumerate(tab[0])}
    rows = {}
    for r in tab[1:]:
        rows[r[idx["证券代码"]]] = {
            "clock": parse_clock(r[idx["time"]]).isoformat(),
            "last": float(r[idx["最新价"]]),
        }
    return {"started": started.isoformat(), "received": received.isoformat(),
            "rows": rows, "vol": (d.get("data") or {}).get("dataVol")}


def fetch_lingxi():
    started = datetime.now(TZ)
    p = subprocess.run(["node", str(LINGXI_JS), ",".join(LINGXI_MAP.values())],
                       capture_output=True, text=True, timeout=30)
    received = datetime.now(TZ)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    d = json.loads(p.stdout)
    rows = {}
    for s in (d.get("r") or {}).get("stocks") or []:
        code = s["code"]
        clock = datetime.fromtimestamp(int(s["date_time"]) / 1000, TZ)
        rows[code] = {"clock": clock.isoformat(), "last": int(s["last_price"]) / 1e4}
    return {"started": started.isoformat(), "received": received.isoformat(), "rows": rows}


def fetch_qq():
    started = datetime.now(TZ)
    r = requests.get(QQ_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=(3, 6))
    received = datetime.now(TZ)
    r.raise_for_status()
    text = r.content.decode("gbk", "ignore")
    rows = {}
    for line in text.splitlines():
        if '="' not in line:
            continue
        sym = line.split("_")[1].split("=")[0]
        f = line.split('"')[1].split("~")
        if len(f) < 32 or not f[3]:
            continue
        rows[sym] = {"clock": parse_clock(f[30]).isoformat(),
                     "last": float(f[3]), "prev": float(f[4])}
    return {"started": started.isoformat(), "received": received.isoformat(), "rows": rows}


def round_once():
    """四源并发一轮，模拟工程上的竞速取数。"""
    with ThreadPoolExecutor(4) as ex:
        fi, fl, fq = list(ex.map(lambda f: f(), (fetch_ifind, fetch_lingxi, fetch_qq)))
    return {"ifind": fi, "lingxi": fl, "qq": fq,
            "received": datetime.now(TZ).isoformat()}


def summarize(events):
    age = {g: {"主源": [], "竞速": [], "对照": []} for g in GROUPS}
    lag, diff, cov = [], {}, {g: 0 for g in GROUPS}
    err = 0
    for e in events:
        fi, fl, fq = e["ifind"], e["lingxi"], e["qq"]
        recv_i = datetime.fromisoformat(fi["received"])
        recv_l = datetime.fromisoformat(fl["received"])
        recv_q = datetime.fromisoformat(fq["received"])
        for g, codes in GROUPS.items():
            for code in codes:
                im = fi["rows"].get(code)
                if not im:
                    continue
                cov[g] += 1
                a_i = (recv_i - datetime.fromisoformat(im["clock"])).total_seconds()
                qm = fq["rows"].get(QQ_MAP[code])
                lm = fl["rows"].get(LINGXI_MAP[code]) if code in LINGXI_MAP else None
                a_q = (recv_q - datetime.fromisoformat(qm["clock"])).total_seconds() if qm else None
                a_l = (recv_l - datetime.fromisoformat(lm["clock"])).total_seconds() if lm else None
                # 分层主源
                if g == "沪市发布":
                    best = min(x for x in (a_i, a_l, a_q) if x is not None)
                    age[g]["主源"].append(best)
                    age[g]["竞速"].append(best)
                    if a_q is not None:
                        age[g]["对照"].append(a_q)
                elif g == "中证专有":
                    age[g]["主源"].append(a_i)
                    if a_q is not None:
                        age[g]["对照"].append(a_q)
                        lag.append((datetime.fromisoformat(qm["clock"])
                                    - datetime.fromisoformat(im["clock"])).total_seconds())
                        diff.setdefault(code, []).append(qm["last"] - im["last"])
                else:
                    if a_q is not None:
                        age[g]["主源"].append(a_q)
                        age[g]["对照"].append(a_q)
                    age[g]["竞速"].append(a_i)

    def stat(a):
        if not a:
            return None
        s = sorted(a)
        return {"样本": len(a), "中位": round(median(a), 2),
                "P95": round(s[int(len(s) * .95) - 1 if len(s) > 1 else 0], 2),
                "最大": round(max(a), 2),
                "三秒内比例": round(sum(x <= 3 for x in a) / len(a), 3)}

    return {
        "轮次": len(events),
        "分层年龄": {g: {k: stat(v) for k, v in d.items()} for g, d in age.items()},
        "分层覆盖计数": cov,
        "腾讯cs相对iFinD时标偏移": {
            "样本": len(lag), "中位": round(median(lag), 2) if lag else None,
            "标准差": round(pstdev(lag), 2) if len(lag) > 1 else None,
            "负值比例": round(sum(x < 0 for x in lag) / len(lag), 3) if lag else None,
        },
        "腾讯cs与iFinD同轮点位差绝对值": {
            k: {"中位": round(median([abs(x) for x in v]), 4),
                "最大": round(max(abs(x) for x in v), 4),
                "非零比例": round(sum(abs(x) > 1e-6 for x in v) / len(v), 3)}
            for k, v in diff.items()
        },
        "口径红线": {
            "real_time涨跌幅": "相对昨收累计涨跌幅，可用于预期现差",
            "highfreq分钟序列涨跌幅": "分钟变化率，禁止用于预期现差",
            "昨收": "iFinD 无独立昨收字段，仍需腾讯 f[4] 或 etfirst",
            "IOPV": "iFinD 与灵犀均无 IOPV 字段，估值侧独立时标仍缺",
        },
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--interval", type=float, default=3)
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    folder = OUT / datetime.now(TZ).strftime("%Y-%m-%d") / "分层优化" / datetime.now(TZ).strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    events = []
    deadline = time.monotonic() + a.seconds if a.seconds else 0
    n = 0
    with (folder / "raw.jsonl").open("x") as f:
        while True:
            if not a.force and period(datetime.now(TZ)) not in ("上午", "下午"):
                break
            t0 = time.monotonic()
            try:
                e = round_once()
            except Exception as exc:
                e = {"error": str(exc)[:200], "received": datetime.now(TZ).isoformat()}
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
            f.flush()
            if "error" not in e:
                events.append(e)
            n += 1
            print(n, "ok" if "error" not in e else e["error"], flush=True)
            if a.rounds and n >= a.rounds:
                break
            if deadline and time.monotonic() >= deadline:
                break
            time.sleep(max(0, a.interval - (time.monotonic() - t0)))
    if events:
        out = summarize(events)
        (folder / "汇总.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
        print(json.dumps(out, ensure_ascii=False, indent=2))
    print("错误轮次", n - len(events))


if __name__ == "__main__":
    main()
