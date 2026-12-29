"""隔离的昨收缓存与盘中批量点位诊断，不进入生产行情。"""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import time
from types import SimpleNamespace

from quotes import number, previous, period, readcsv, unique, OUT, TZ, Engine
from universe import export
from iopv_probe import collect
from index_gap import catalogue
import etfirst_review as er


def fetch(folder, engine, targets):
    rows = collect("qq", engine.indices, True, SimpleNamespace(rounds=1, interval=3), folder)
    export(folder / "腾讯.csv", list(rows[0]), rows)
    catalogue(folder, targets)
    headers = er._load_session()
    errors = 0
    with (folder / "direct.jsonl").open("x") as f:
        for i, key in enumerate(targets):
            code = key.split(".")[0].upper()
            start = datetime.now(TZ)
            if period(start) not in ("上午", "下午"):
                break
            tick = time.monotonic()
            r = dict(key=key, started=start.isoformat())
            try:
                reply = er._post(
                    headers, "/retail/product/getRealTimeData", dict(productCode=code, type="1")
                )
                q = reply.get("data") or {}
                r.update(
                    {
                        k: q.get(k)
                        for k in (
                            "tradingDay",
                            "time",
                            "closePrice",
                            "preClosePrice",
                            "percentageChange",
                            "productCode",
                        )
                    }
                )
                errors = 0
            except Exception as e:
                errors += 1
                r["error"] = next(
                    (x for x in ("429", "401", "403") if "HTTP " + x in str(e)), type(e).__name__
                )
            r.update(
                received=datetime.now(TZ).isoformat(), ms=round(1000 * (time.monotonic() - tick), 1)
            )
            print(json.dumps(r, ensure_ascii=False), file=f, flush=True)
            if i % 25 == 0:
                print(i + 1, r, flush=True)
            if errors >= 3 or r.get("error") in ("401", "403", "429"):
                break
            time.sleep(max(0.2, 1.1 - (time.monotonic() - tick)))


def records(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def baseline(day, root, engine):
    base = previous(day)
    rows = unique(readcsv(root / "合并复核.csv"), "ETF代码")
    if set(rows) != set(engine.products):
        raise ValueError("名单不一致")
    closes = {}
    for k, r in rows.items():
        key = r["指数"]
        if engine.products[k]["跟踪指数代码"] != key:
            raise ValueError("跟踪关系不符")
        if not r["指数源"]:
            continue
        src = {"腾讯": "qq", "etfirst": "etfirst"}[r["指数源"]]
        stamp = r["指数时间"]
        dt = datetime.strptime(stamp, "%Y%m%d%H%M%S" + ("%f" if src == "etfirst" else ""))
        if dt.date().isoformat() != base or dt.hour < 15:
            raise ValueError("前收时点异常")
        value = number(r["指数最新"])
        if closes.setdefault((src, key), value) != value:
            raise ValueError("同源收盘冲突")
    return closes


def check(day, key, src, row, old):
    if not row:
        return "未获取", None
    if row.get("error"):
        return row["error"], None
    try:
        recv = datetime.fromisoformat(row["received"]).astimezone(TZ)
        if src == "etfirst":
            if row.get("productCode") and row["productCode"] != key.split(".")[0].upper():
                return "代码异常", None
            stamp = str(row["tradingDay"]) + str(row["time"]).zfill(9)
            if len(stamp) != 17:
                return "时间缺失", None
            dt = datetime.strptime(stamp, "%Y%m%d%H%M%S%f").replace(tzinfo=TZ)
            last = number(row["closePrice"]) / 10000
            prev = number(row["preClosePrice"]) / 10000
            pct = Decimal(str(row["percentageChange"]))
            if not pct.is_finite() or abs((last / prev - 1) * 100 - pct) > Decimal(".005"):
                return "涨幅不符", None
        elif src in ("qq", "sina"):
            if row["状态"] != "候选通过":
                return row["状态"], None
            dt = datetime.strptime(row["行情时间"], "%Y%m%d%H%M%S").replace(tzinfo=TZ)
            last, prev = number(row["数值"]), number(row["昨收"])
        else:
            return "来源异常", None
        if dt.date().isoformat() != day or recv.date() != dt.date() or dt > recv:
            return "时点异常", None
        if period(dt) not in ("上午", "下午") or period(dt) != period(recv):
            return "非同一连续交易时段", None
        data = dict(
            previous=str(prev),
            last=str(last),
            source_time=dt.isoformat(),
            received=recv.isoformat(),
            age=round((recv - dt).total_seconds(), 3),
        )
        if old is None:
            return "无前日同源基准", data
        if prev != old:
            return "前收差异待查", data
        return "一致", data
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "字段异常", None


def cached_close(cache, day, key, src, kind="价格指数", observed=None):
    if cache["day"] != day or cache["previous_day"] != previous(day) or cache["kind"] != kind:
        raise ValueError("缓存日期或口径不符")
    record = cache["sources"][src][key]
    value = number(record["previous"])
    if observed is not None and value != number(observed):
        raise ValueError("昨收调整，需重建")
    return value


def catalogue_rows(folder):
    return unique([r for page in records(folder / "catalogue.jsonl") for r in page["rows"]], "indexCd")


def compare(day, history, folder, cache):
    from probe_review import read_run
    from statistics import median

    old = read_run(history, previous(day))
    stats = {}
    for src in ("sina", "qq"):
        rows = readcsv(folder / "批量对照" / (src + ".csv"))
        rounds = {r["轮"] for r in rows}
        ages = []
        keys = Counter()
        durations = {}
        consistent = {}
        for r in rows:
            k = r["代码"]
            if r["源"] != src:
                raise ValueError("来源不符")
            durations[r["轮"]] = float(r["耗时毫秒"])
            ref = old.get((src, k))
            if not ref:
                continue
            why, data = check(day, k, src, dict(r, received=r["接收"]), number(ref["数值"]))
            if why != "一致":
                consistent[k] = None
                continue
            keys[k] += 1
            ages.append(data["age"])
            if consistent.get(k, True):
                consistent[k] = data
        valid = {k: d for k, d in consistent.items() if d and keys[k] == len(rounds)}
        for k in consistent:
            cache["sources"].setdefault(src, {}).pop(k, None)
        cache["sources"].setdefault(src, {}).update(valid)
        stats[src] = dict(
            轮数=len(rounds),
            全轮昨收一致=len(valid),
            记录=len(rows),
            通过=len(ages),
            三秒内=sum(v <= 3 for v in ages),
            行情年龄中位秒=median(ages) if ages else None,
            最大秒=max(ages, default=None),
            请求中位毫秒=median(durations.values()),
        )
    return stats


def build(day, base_dir, folder, history=None):
    base = previous(day)
    engine = Engine(base, True)
    closes = baseline(day, base_dir, engine)
    et = unique(records(folder / "direct.jsonl"), "key")
    qq = unique(readcsv(folder / "腾讯.csv"), "代码")
    today = catalogue_rows(folder)
    yesterday = catalogue_rows(base_dir)
    cache = dict(day=day, previous_day=base, kind="价格指数", sources={"etfirst": {}, "qq": {}})
    checks = []
    for key, info in engine.indices.items():
        src = (
            "etfirst"
            if key in et or (key.split(".")[0].upper() in yesterday and ("qq", key) not in closes)
            else "qq"
        )
        old = closes.get((src, key))
        row = et.get(key) if src == "etfirst" else qq.get(key)
        meta = {}
        same = changed = None
        if src == "qq" and row:
            row = dict(row, received=row["接收"])
        status, data = check(day, key, src, row, old)
        if src == "etfirst":
            code = key.split(".")[0].upper()
            meta = today.get(code, {})
            ref = yesterday.get(code, {})
            if (
                not meta
                or not ref
                or any(not meta.get(k) or meta[k] != ref[k] for k in ("indexFullName", "indexName"))
            ):
                status = "列表身份待核验"
            else:
                same = meta.get("closePrice") == ref.get("closePrice")
                changed = meta.get("yield") != ref.get("yield")
        if status == "一致":
            cache["sources"][src][key] = data
        checks.append(
            dict(
                指数=key,
                名称=info["指数名称"],
                关联数=info["纳入数"],
                来源=src,
                前日收盘=old,
                当日昨收=(data or {}).get("previous"),
                当日点位=(data or {}).get("last"),
                源时刻=(data or {}).get("source_time"),
                接收=(row or {}).get("received"),
                行情年龄秒=(data or {}).get("age"),
                列表点位=meta.get("closePrice"),
                列表点位与昨天相同=same,
                列表涨幅变化=changed,
                状态=status,
            )
        )
    export(folder / "昨收核对.csv", list(checks[0]), checks)
    comparison = compare(day, history, folder, cache) if history else {}
    tmp = folder / "close.tmp"
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
    tmp.replace(folder / "close.json")
    stats = dict(
        批量对照=comparison,
        核对=Counter(r["状态"] for r in checks),
        缓存数={k: len(v) for k, v in cache["sources"].items()},
        关联上期ETF=sum(int(r["关联数"]) for r in checks if r["状态"] == "一致"),
        列表点位与昨天相同=sum(r["列表点位与昨天相同"] is True for r in checks),
        列表涨幅变化=sum(r["列表涨幅变化"] is True for r in checks),
        列表缺源时刻=sum(not r.get("time") for r in today.values()),
    )
    for src, values in cache["sources"].items():
        ages = sorted(v["age"] for v in values.values())
        if ages:
            stats[src] = dict(
                样本=len(ages),
                三秒内=sum(x <= 3 for x in ages),
                中位秒=ages[(len(ages) - 1) // 2],
                最大秒=max(ages),
            )
    print(stats)
    (folder / "统计.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    p.add_argument("--history", type=Path, help="同源前日盘后指数探测目录，用于五轮对照")
    p.add_argument("base_dir", type=Path)
    m = p.add_mutually_exclusive_group(required=True)
    m.add_argument("--replay", type=Path)
    m.add_argument("--fetch", action="store_true")
    args = p.parse_args()
    folder = args.replay
    if args.fetch:
        now = datetime.now(TZ)
        if args.day != now.date().isoformat() or period(now) not in ("上午", "下午"):
            p.error("请在当日交易时段运行")
        folder = OUT / args.day / "昨收验证" / now.strftime("%H%M%S%f")
        folder.mkdir(parents=True)
        engine = Engine(previous(args.day), True)
        targets = unique(readcsv(args.base_dir / "指数补测.csv"), "指数")
        fetch(folder, engine, targets)
        if args.history:
            from concurrent.futures import ThreadPoolExecutor

            sub = folder / "批量对照"
            sub.mkdir()
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = {
                    src: pool.submit(
                        collect, src, engine.indices, True, SimpleNamespace(rounds=5, interval=3), sub
                    )
                    for src in ("qq", "sina")
                }
                for src, job in jobs.items():
                    rows = job.result()
                    export(sub / (src + ".csv"), list(rows[0]), rows)
    build(args.day, args.base_dir, folder, args.history)
