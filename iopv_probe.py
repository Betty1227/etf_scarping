"""盘中替代源探测：同刻抓 新浪 _iopv / 腾讯 f78 / etfirst iopv，记录时间戳、时差与一致性。

用途：验证（1）各源盘中是否按秒刷新；（2）三路 IOPV 是否同值；（3）能否在不依赖东财的情况下凑出 3 秒一轮。
只写 outputs 下的探测文件，不改正式榜单。

用法：
    python3 iopv_probe.py --codes 510300,510050,159915 --rounds 30 --interval 3
    python3 iopv_probe.py --day 2026-12-28 --limit 20 --rounds 30
"""

import argparse
import csv
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
SINA = "https://hq.sinajs.cn/list="
QQ = "https://qt.gtimg.cn/q="
SINA_REF = "https://finance.sina.com.cn/"
QQ_REF = "https://gu.qq.com/"
ETFIRST_SESSION = "~/.cli_anything/etfapp/session.json"


def _sym(code, market=None):
    """code 形如 510300（纯代码）或 510300.SH。"""
    if "." in code:
        c, m = code.split(".")
        return ("sh" if m == "SH" else "sz") + c
    if market:
        return ("sh" if market == "SH" else "sz") + code
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


def _get(url, ref):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": ref})
    return urllib.request.urlopen(req, timeout=10).read().decode("gb18030", "ignore")


def fetch_sina(codes):
    """返回 {pure_code: (date, time, iopv)}。"""
    out = {}
    q = ",".join(_sym(c) + "_iopv" for c in codes)
    body = _get(SINA + q, SINA_REF)
    for line in body.strip().split("\n"):
        if "_iopv=" not in line:
            continue
        k = line.split("=")[0].replace("var hq_str_", "").replace("_iopv", "")
        parts = line.split('"')[1].split(",")
        if len(parts) >= 3 and parts[0].strip():
            out[k[2:]] = (parts[0], parts[1], parts[2])
    return out


def fetch_qq(codes):
    """返回 {pure_code: {last, prev, time, f78, f81}}。"""
    out = {}
    q = ",".join(_sym(c) for c in codes)
    body = _get(QQ + q, QQ_REF)
    for line in body.strip().split("\n"):
        if "=" not in line or "~" not in line:
            continue
        f = line.split("~")
        if len(f) < 82:
            continue
        out[f[2]] = {"last": f[3], "prev": f[4], "time": f[30], "f78": f[78], "f81": f[81]}
    return out


def fetch_etfirst(codes):
    """尽力而为：调用 etfirst 的 HTTP 接口，失败返回空 dict。"""
    try:
        import etfirst_review as er  # noqa: F401
    except Exception:
        return {}
    out = {}
    try:
        headers = er._load_session()
    except Exception:
        return out
    for c in codes:
        try:
            row = er.fetch_realtime(headers, c)
            if row:
                out[c] = {
                    "iopv": str(row.get("iopv", "")),
                    "time": str(row.get("time", "")),
                    "tradingDay": str(row.get("tradingDay", "")),
                }
        except Exception:
            pass
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", help="逗号分隔代码（510300,159915 或 510300.SH）")
    ap.add_argument("--day", help="从 outputs/<day>/预采回放/peak.json 取代码")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--out", help="输出目录，默认 outputs/<today>/替代源探测")
    args = ap.parse_args(argv)

    if args.codes:
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    elif args.day:
        p = f"outputs/{args.day}/预采回放/peak.json"
        rows = json.load(open(p, encoding="utf-8-sig"))["明细"]
        codes = [r["ETF代码"] for r in rows if r.get("试算现差元") is not None]
        if args.limit:
            codes = codes[: args.limit]
    else:
        ap.error("需要 --codes 或 --day")

    outdir = args.out or f"outputs/{datetime.now(TZ):%Y-%m-%d}/替代源探测"
    import os
    os.makedirs(outdir, exist_ok=True)
    recs = []
    t_start = time.time()
    for rnd in range(args.rounds):
        recv = datetime.now(TZ).isoformat(timespec="milliseconds")
        sina = fetch_sina(codes)
        qq = fetch_qq(codes)
        et = fetch_etfirst(codes) if rnd == 0 else {}
        for c in codes:
            s = sina.get(c, ("", "", ""))
            q = qq.get(c) or {}
            e = et.get(c, {})
            recs.append({
                "round": rnd, "recv": recv, "code": c,
                "sina_date": s[0], "sina_time": s[1], "sina_iopv": s[2],
                "qq_time": q.get("time", ""), "qq_f78": q.get("f78", ""),
                "qq_f81": q.get("f81", ""), "qq_last": q.get("last", ""),
                "etfirst_iopv": e.get("iopv", ""), "etfirst_time": e.get("time", ""),
            })
        if rnd + 1 < args.rounds:
            # 固定节拍
            spent = time.time() - t_start - (rnd * args.interval)
            wait = args.interval - spent
            if wait > 0:
                time.sleep(wait)

    # 逐步汇总
    unlike = {}
    same = 0
    for r in recs:
        if r["sina_iopv"] and r["qq_f78"]:
            if r["sina_iopv"] == r["qq_f78"]:
                same += 1
            else:
                key = (r["sina_iopv"], r["qq_f78"])
                unlike[key] = unlike.get(key, 0) + 1
    distinct_sina = len({r["sina_time"] for r in recs if r["sina_time"]})
    distinct_qq = len({r["qq_time"] for r in recs if r["qq_time"]})
    csv_path = os.path.join(outdir, "探测明细.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(recs[0].keys()))
        w.writeheader(); w.writerows(recs)
    summary = {
        "采样": {"轮数": args.rounds, "间隔秒": args.interval, "代码数": len(codes),
                 "开始": recs[0]["recv"], "结束": recs[-1]["recv"]},
        "新浪_时间戳种类": distinct_sina, "腾讯_时间戳种类": distinct_qq,
        "新浪=腾讯样本": same, "新浪≠腾讯": sum(unlike.values()), "不一致对": list(unlike.items())[:5],
    }
    with open(os.path.join(outdir, "汇总.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("明细 ->", csv_path)


if __name__ == "__main__":
    main()
