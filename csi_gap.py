"""M5.8 中证官网缺口补测。只写诊断目录，不将延迟数据写入实时看板。"""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import time

import requests
from quotes import OUT, TZ, Engine, number, period, canonical, MAX_AGE, previous
from iopv_probe import symbol
from universe import export

URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf-oneday"


def gaps(engine):
    return Counter(
        p["跟踪指数代码"]
        for p in engine.products.values()
        if not p["隔离"] and not symbol(p["跟踪指数代码"], "qq", True)
    )


def fetch(day, counts, folder):
    failures = 0
    with requests.Session() as session, (folder / "headers.jsonl").open("x") as log:
        for n, (key, _) in enumerate(counts.most_common()):
            if not key.endswith(".CSI"):
                continue
            now = datetime.now(TZ)
            if now.date().isoformat() != day or period(now) not in ("上午", "下午"):
                break
            e = dict(key=key, started=now.isoformat())
            try:
                r = session.get(
                    URL, params={"indexCode": key.split(".")[0].upper()}, timeout=(3, 6)
                )
                e.update(http=r.status_code, received=datetime.now(TZ).isoformat())
                r.raise_for_status()
                data = r.json(parse_float=str)["data"]
                e.update(header=data["intraDayHeader"], identity=data["intraDayPerfList"][0])
                failures = 0
            except (requests.RequestException, KeyError, TypeError, IndexError, ValueError) as exc:
                e["error"] = type(exc).__name__
                failures += 1
            print(json.dumps(e, ensure_ascii=False), file=log, flush=True)
            if e.get("http") in (401, 403, 429) or failures >= 3:
                break
            time.sleep(2**failures if failures else 1)


def validate(day, key, info, e, reference=None):
    if not e or e.get("error"):
        return (e or {}).get("error", "未采集"), None
    try:
        h, i = e["header"], e["identity"]
        code = key.split(".")[0].upper()
        if e["key"] != key or any(x["indexCode"] != code or x["tradeDate"] != day for x in (h, i)):
            return "代码或交易日不符", None
        if not i["indexName"] or canonical(i["indexName"]) not in [
            canonical(info[x]) for x in ("指数名称", "样本表名称")
        ]:
            return "名称待核", None
        recv = datetime.fromisoformat(e["received"])
        at = datetime.strptime(day + " " + h["tradeTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        if (
            recv.tzinfo is None
            or recv.astimezone(TZ).date() != at.date()
            or at > recv
            or period(at) not in ("上午", "下午")
            or period(recv) != period(at)
        ):
            return "时点异常", None
        last, prev = number(h["current"]), number(h["closePre"])
        change = Decimal(str(h["change"]))
        if not change.is_finite() or abs(last - prev - change) > Decimal(".01"):
            return "涨跌额冲突", None
        if reference is not None and abs(prev - number(reference)) > Decimal(".005"):
            return "跨源昨收冲突", None
        return "候选", (recv - at).total_seconds()
    except (TypeError, KeyError, ValueError, ArithmeticError):
        return "字段无效", None


def report(engine, counts, folder, cache):
    if (
        cache["day"] != engine.day
        or cache["previous_day"] != previous(engine.day)
        or cache["kind"] != "价格指数"
    ):
        raise ValueError("对照缓存日期或口径不符")
    events = {
        e["key"]: e for e in map(json.loads, (folder / "headers.jsonl").read_text().splitlines())
    }
    rows = []
    for k, n in counts.most_common():
        e = events.get(k, {})
        h = e.get("header") or {}
        ref = cache["sources"]["etfirst"].get(k, {}).get("previous")
        state, age = validate(engine.day, k, engine.indices[k], e, ref)
        rows.append(
            dict(
                指数=k,
                名称=engine.indices[k]["指数名称"],
                关联ETF=n,
                状态=state if k.endswith(".CSI") else "非中证",
                点位=h.get("current"),
                昨收=h.get("closePre"),
                对照昨收=ref,
                源时间=h.get("tradeTime"),
                接收=e.get("received"),
                年龄秒=age,
                三秒内=age is not None and age <= 3,
                十秒内=age is not None and age <= MAX_AGE,
            )
        )
    export(folder / "指数缺口.csv", list(rows[0]), rows)
    print(Counter(r["状态"] for r in rows))
    print(
        "覆盖",
        sum(r["关联ETF"] for r in rows if r["状态"] == "候选"),
        "三秒内",
        sum(r["三秒内"] for r in rows),
        "十秒内",
        sum(r["十秒内"] for r in rows),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    p.add_argument("--close", type=Path, required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fetch", action="store_true")
    mode.add_argument("--replay", type=Path)
    args = p.parse_args()
    engine = Engine(args.day, True)
    counts = gaps(engine)
    folder = args.replay
    if args.fetch:
        folder = OUT / args.day / "中证缺口" / datetime.now(TZ).strftime("%H%M%S%f")
        folder.mkdir(parents=True)
        print(folder, flush=True)
        fetch(args.day, counts, folder)
    report(engine, counts, folder, json.loads(args.close.read_text()))
