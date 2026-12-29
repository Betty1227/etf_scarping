"""独立、限轮数的 ETF 与指数行情诊断。不会更新实时榜单。"""

import argparse
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import requests
from market_feed import QQ, fetch
from quotes import Engine, TZ, OUT, canonical, number, period
from universe import export, quote_ids

SINA = "https://hq.sinajs.cn/list="


def normalize(code):
    m = re.fullmatch(r"(\d{6})(?:\.(SH|SZ))?", code.strip().upper())
    if not m:
        raise ValueError(code)
    c, market = m.groups()
    venue = "SH" if c.startswith(("5", "6")) else "SZ"
    if market and market != venue:
        raise ValueError(code)
    return c + "." + venue


def symbol(k, src, index):
    if src == "em":
        return quote_ids(k)[0]
    c, m = k.upper().split(".")
    if m == "CSI" and not c.startswith("000"):
        return ""
    if m == "CNI" and not c.startswith(("97", "98")):
        return ""
    return (
        ("sh" if m in ("SH", "CSI") else "sz") + c + ("_iopv" if src == "sina" and not index else "")
    )


def parse(src, raw, index):
    if src == "em":
        for r in raw:
            yield str(r["f13"]) + "." + r["f12"], r["f14"], r["f2"], r["f18"], datetime.fromtimestamp(
                int(r["f124"]), TZ
            ).strftime("%Y%m%d%H%M%S"), str(r["f297"])
        return
    for sym, line in re.findall(r'(?:hq_str_|v_)(\w+)="([^"]*)"', raw):
        if not line:
            continue
        if src == "qq":
            f = line.split("~")
            if len(f) < (32 if index else 79) or f[2] != sym[2:]:
                continue
            if not index and "ETF" not in f[1].upper():
                continue
            yield sym, f[1], f[3] if index else f[78], f[4] if index else "", f[30], ""
        else:
            f = line.split(",")
            if len(f) < (32 if index else 3):
                continue
            d, t = f[30:32] if index else f[:2]
            yield sym, f[0] if index else "", f[3] if index else f[2], f[2] if index else "", (
                d + t
            ).replace("-", "").replace(":", ""), ""


def check(r, stamp, info):
    sym, name, v, prev, ts, day = r
    try:
        dt = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
        if len(ts) != 14 or dt.date() != stamp.date() or (day and ts[:8] != day):
            return "错日或时间异常"
        if dt > stamp:
            return "未来时间"
        number(v)
        if info:
            number(prev)
            if not name or canonical(name) not in [
                canonical(info[k]) for k in ("指数名称", "样本表名称")
            ]:
                return "名称待核验"
    except (ValueError, TypeError):
        return "字段无效"
    return "候选通过"


def request(s, src, ids, index):
    if src == "em":
        e = fetch(s, src, ids)
        return e.get("http"), e["values"], e.get("error", "")
    ref = "https://finance.sina.com.cn/" if src == "sina" else "https://gu.qq.com/"
    r = s.get(
        (SINA if src == "sina" else QQ) + ",".join(ids), headers={"Referer": ref}, timeout=(3, 6)
    )
    return (
        r.status_code,
        r.content.decode("gb18030", "replace"),
        "" if r.ok else "HTTP" + str(r.status_code),
    )


def collect(src, items, index, args, folder):
    lookup = {k: symbol(k, src, index) for k in items}
    keys = [k for k in items if lookup[k]]
    if len(set(lookup.values()) - {""}) != len(keys):
        raise ValueError("重复标识")
    results = []
    size = 150 if index else 180
    failures = 0
    start = time.monotonic()
    with requests.Session() as session, (folder / (src + ".jsonl")).open("x") as log:
        for n in range(args.rounds):
            if n:
                time.sleep(max(0, start + n * args.interval - time.monotonic()))
            for j in range(0, len(keys), size):
                if j:
                    time.sleep(0.5)
                group = keys[j : j + size]
                ids = [lookup[k] for k in group]
                sent = datetime.now(TZ)
                tic = time.monotonic()
                try:
                    status, raw, error = request(session, src, ids, index)
                except requests.RequestException as exc:
                    status, raw, error = None, None, type(exc).__name__
                recv = datetime.now(TZ)
                ms = round((time.monotonic() - tic) * 1000, 1)
                print(
                    json.dumps(
                        dict(
                            round=n,
                            ids=ids,
                            started=sent.isoformat(),
                            received=recv.isoformat(),
                            ms=ms,
                            http=status,
                            error=error,
                            raw=raw,
                        ),
                        ensure_ascii=False,
                    ),
                    file=log,
                    flush=True,
                )
                found = {}
                if raw and not error:
                    try:
                        for row in parse(src, raw, index):
                            if row[0] in ids:
                                found[row[0]] = None if row[0] in found else row
                    except (KeyError, TypeError, ValueError, OverflowError, OSError):
                        error = "响应异常"
                for k in group:
                    sym = lookup[k]
                    r = found.get(sym)
                    why = error or (
                        check(r, recv, items[k] if index else None)
                        if r
                        else ("重复" if sym in found else "未返回")
                    )
                    _, name, v, prev, ts, _ = r or ("",) * 6
                    age = ""
                    if why == "候选通过":
                        age = round(
                            (
                                recv - datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
                            ).total_seconds(),
                            3,
                        )
                    results.append(
                        dict(
                            轮=n,
                            代码=k,
                            源=src,
                            标识=sym,
                            名称=name,
                            数值=v,
                            昨收=prev,
                            行情时间=ts,
                            发送=sent.isoformat(),
                            接收=recv.isoformat(),
                            耗时毫秒=ms,
                            行情年龄秒=age,
                            时段=period(recv),
                            状态=why,
                        )
                    )
                failures = failures + 1 if error else 0
                if status in (401, 403, 429) or failures >= 3:
                    return results
                if failures:
                    time.sleep(2**failures)
    return results


def review(keys, folder):
    import etfirst_review as er

    with (folder / "etfirst.jsonl").open("x") as f:
        try:
            headers = er._load_session()
        except (SystemExit, Exception):
            print(json.dumps({"error": "session unavailable"}), file=f)
            return
        for k in keys:
            e = dict(code=k, sent=datetime.now(TZ).isoformat())
            try:
                e["data"] = er.to_meta(er.fetch_realtime(headers, k[:6], attempts=1))
            except Exception as exc:
                e["error"] = type(exc).__name__
            e["received"] = datetime.now(TZ).isoformat()
            print(json.dumps(e, default=str), file=f, flush=True)
            if "error" in e:
                break


def report(items, index, sources, rows, args, folder):
    export(folder / "探测明细.csv", list(rows[0]), rows)
    stats = []
    mapping = []
    by = {(r["轮"], r["代码"], r["源"]): r for r in rows}
    for n in range(args.rounds):
        good = Counter()
        for k, item in items.items():
            row = dict(
                轮=n,
                代码=k,
                名称=item.get("指数名称" if index else "ETF名称", ""),
                关联ETF数=int(item["纳入数"]) if index else 1,
            )
            valid = {}
            for src in sources:
                r = by.get((n, k, src), {})
                sym = symbol(k, src, index)
                row[src + "代码"] = sym
                row[src + "状态"] = r.get("状态", "已停采" if sym else "无候选")
                if r.get("状态") == "候选通过":
                    good[src] += 1
                    valid[src] = r
            row["有候选通过"] = int(bool(valid))
            row["双源时差秒"] = row["新浪腾讯差值"] = ""
            if "sina" in valid and "qq" in valid:
                a, b = valid["sina"], valid["qq"]
                row["双源时差秒"] = abs(
                    (
                        datetime.strptime(a["行情时间"], "%Y%m%d%H%M%S")
                        - datetime.strptime(b["行情时间"], "%Y%m%d%H%M%S")
                    ).total_seconds()
                )
                row["新浪腾讯差值"] = str(number(a["数值"]) - number(b["数值"]))
                good["双源"] += 1
                good["同值"] += int(number(a["数值"]) == number(b["数值"]))
            if valid:
                good["任一源"] += 1
                good["关联ETF"] += row["关联ETF数"]
            mapping.append(row)
        for src in sources:
            part = [r for r in rows if r["轮"] == n and r["源"] == src]
            if part:
                good[src + "轮耗时秒"] = round(
                    (
                        datetime.fromisoformat(part[-1]["接收"])
                        - datetime.fromisoformat(part[0]["发送"])
                    ).total_seconds(),
                    3,
                )
        stats.append(dict(轮=n, 总数=len(items), **good))
    export(folder / "覆盖.csv", list(mapping[0]), mapping)
    gaps = [r for r in mapping if not r["有候选通过"]]
    export(folder / "缺口.csv", list(mapping[0]), gaps)
    summary = json.dumps(stats, ensure_ascii=False, indent=2)
    (folder / "汇总.json").write_text(summary)
    print(folder, summary)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--day", help="预采名单日期，默认当天")
    p.add_argument("--codes")
    p.add_argument("--index", action="store_true")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--interval", type=float, default=3)
    p.add_argument("--etfirst", type=int, default=0, help="单独抽样，最多 5 只")
    p.add_argument("--out", type=Path)
    args = p.parse_args(argv)
    if (
        not 1 <= args.rounds <= 100
        or not 3 <= args.interval <= 3600
        or not 0 <= args.etfirst <= 5
        or args.limit < 0
    ):
        p.error("参数超出范围")
    if args.index and (args.codes or args.etfirst):
        p.error("指数模式不接受 ETF 参数")
    now = datetime.now(TZ)
    if args.codes:
        items = {normalize(k): {} for k in args.codes.split(",")}
    else:
        e = Engine(args.day or now.date().isoformat(), True)
        items = (
            dict(sorted(e.indices.items(), key=lambda x: -int(x[1]["纳入数"])))
            if args.index
            else e.products
        )
    if args.limit:
        items = dict(list(items.items())[: args.limit])
    folder = (args.out or OUT / now.date().isoformat() / "替代源探测") / (
        now.strftime("%H%M%S%f") + ("-指数" if args.index else "-ETF")
    )
    folder.mkdir(parents=True)
    sources = ["sina", "qq"] + (["em"] if args.index else [])
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(collect, s, items, args.index, args, folder) for s in sources]
        if args.etfirst:
            pool.submit(review, list(items)[: args.etfirst], folder)
        rows = [r for job in jobs for r in job.result()]
    report(items, args.index, sources, rows, args, folder)


if __name__ == "__main__":
    main()
