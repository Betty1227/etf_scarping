"""国证官网分时与前日收盘核对。仅限隔离测量。"""

import argparse
import json
import time
from pathlib import Path
from datetime import datetime
from decimal import Decimal
from collections import Counter
import requests
from quotes import Engine, OUT, TZ, previous, period, number, canonical
from universe import export
from csi_review import match_rows

BASE = "https://www.cnindex.com.cn/market/market/"


def collect(keys, folder, rounds):
    todo = [("getIndexDailyData", dict(indexCode=k.split(".")[0])) for k in keys]
    todo.extend(
        [
            (
                "getLatestRealTimeDataByIndexCodes",
                dict(indexCodes=";".join(k.split(".")[0] for k in keys)),
            )
        ]
        * rounds
    )
    failures = 0
    with requests.Session() as s, (folder / "raw.jsonl").open("x") as f:
        for j, (method, params) in enumerate(todo):
            if j:
                time.sleep(15 if j > len(keys) else 1.5)
            now = datetime.now(TZ)
            if (
                period(now) not in ("上午", "下午")
                or now.date().isoformat() != folder.parent.parent.name
            ):
                break
            e = dict(started=now.isoformat(), params=params)
            try:
                r = s.get(BASE + method, params=params, timeout=(3, 8))
                e.update(http=r.status_code, received=datetime.now(TZ).isoformat())
                r.raise_for_status()
                body = r.json(parse_float=str)
                if body["code"] != 200:
                    raise ValueError()
                data = body["data"]
                if "indexCode" in params:
                    data["data"] = data["data"][-4:]
                e["data"] = data
                failures = 0
            except (ValueError, TypeError, KeyError, requests.RequestException) as exc:
                e["error"] = type(exc).__name__
                failures += 1
            print(json.dumps(e, ensure_ascii=False), file=f, flush=True)
            if e.get("http") in (401, 403, 429) or failures >= 3:
                break


def fields(row, key, name):
    if (
        row["indexCode"] != key.split(".")[0]
        or not name
        or canonical(row["indexName"]) != canonical(name)
    ):
        raise ValueError("标识不符")
    cols = row["item"]
    if len(set(cols)) != len(cols):
        raise ValueError("重复字段")
    for values in row["data"] or []:
        d = dict(zip(cols, values, strict=True))
        yield datetime.fromtimestamp(int(d["timestamp"]) / 1000, TZ), d


def verify(day, key, name, history, tick, recv, reference):
    prev_day = previous(day)
    (old,) = [d for t, d in fields(history, key, name) if t.date().isoformat() == prev_day]
    prev = number(old["close"])
    if number(old["current"]) != prev or number(reference) != prev:
        raise ValueError("昨收冲突")
    ((stamp, d),) = list(fields(tick, key, name))
    if (
        recv.tzinfo is None
        or stamp.date().isoformat() != day
        or recv.astimezone(TZ).date() != stamp.date()
        or stamp > recv
        or period(stamp) != period(recv)
        or period(stamp) not in ("上午", "下午")
    ):
        raise ValueError("时点异常")
    last = number(d["current"])
    delta = Decimal(str(d["chg"]))
    rate = Decimal(str(d["percent"]))
    if (
        not delta.is_finite()
        or not rate.is_finite()
        or abs(last - prev - delta) > Decimal("0.0001")
        or abs(last / prev - 1 - rate) > Decimal("0.000001")
    ):
        raise ValueError("涨跌冲突")
    return stamp, last, prev


def targets(engine, cache):
    if (
        cache["day"] != engine.day
        or cache["previous_day"] != previous(engine.day)
        or cache["kind"] != "价格指数"
    ):
        raise ValueError("昨收文件不匹配")
    return {
        k: cache["sources"]["etfirst"][k]["previous"]
        for k in engine.indices
        if k.endswith(".CNI")
        and k in cache["sources"]["etfirst"]
        and not any(k in cache["sources"][s] for s in ("qq", "sina"))
    }


def review(engine, keys, folder):
    history = {}
    rows = []
    for line in (folder / "raw.jsonl").read_text().splitlines():
        e = json.loads(line)
        if "indexCode" in e["params"]:
            history[e["params"]["indexCode"]] = e.get("data")
            continue
        data = e.get("data") or []
        for key, reference in keys.items():
            code = key.split(".")[0]
            name = engine.indices[key]["指数名称"]
            row = dict(
                指数=key,
                名称=name,
                关联ETF=engine.indices[key]["纳入数"],
                接收=e.get("received"),
                源时间="",
                最新="",
                昨收="",
                年龄秒="",
                状态="候选",
            )
            try:
                (item,) = [x for x in data if x["indexCode"] == code]
                recv = datetime.fromisoformat(e["received"])
                stamp, last, prev = verify(
                    engine.day, key, name, history[code], item, recv, reference
                )
                row.update(
                    源时间=stamp.isoformat(),
                    最新=last,
                    昨收=prev,
                    年龄秒=(recv - stamp).total_seconds(),
                )
            except (TypeError, ValueError, KeyError, ArithmeticError, OSError) as exc:
                row["状态"] = e.get("error") or str(exc)[:60] or "字段异常"
            rows.append(row)
    if not rows:
        raise ValueError("无批量回包，请核对采集日志")
    export(folder / "国证复核.csv", list(rows[0]), rows)
    print(Counter(r["状态"] for r in rows))
    return rows


def unique_ticks(rows):
    groups = {}
    for r in rows:
        if r["状态"] != "候选":
            continue
        table = groups.setdefault(r["源时间"], {})
        old = table.get(r["指数"])
        if old:
            if (old["最新"], old["昨收"]) != (r["最新"], r["昨收"]):
                raise ValueError("同一指数同一时点报价冲突")
            if old["接收"] <= r["接收"]:
                continue
        table[r["指数"]] = dict(
            r, 点位=r["最新"], 源时间=datetime.fromisoformat(r["源时间"]).strftime("%H:%M:%S")
        )
    return groups


def historical(engine, rows, feed, folder):
    result = []
    for stamp, table in unique_ticks(rows).items():
        for row in match_rows(engine, table, feed):
            row["指数时间"] = stamp
            row["接收时最老输入秒"] = ""
            if row["估值时间"]:
                row["接收时最老输入秒"] = (
                    datetime.fromisoformat(row["指数接收"])
                    - datetime.fromisoformat(row["估值时间"])
                ).total_seconds()
            result.append(row)
    if not result:
        raise ValueError("没有可匹配的产品")
    export(folder / "国证历史复核.csv", list(result[0]), result)
    print(
        Counter(r["状态"] for r in result),
        "匹配ETF",
        len({r["ETF代码"] for r in result if r["估值时间"]}),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    p.add_argument("--close", type=Path, required=True)
    m = p.add_mutually_exclusive_group(required=True)
    m.add_argument("--fetch", action="store_true")
    m.add_argument("--replay", type=Path)
    p.add_argument("--feed", type=Path)
    args = p.parse_args()
    e = Engine(args.day, True)
    keys = targets(e, json.loads(args.close.read_text()))
    folder = args.replay
    if args.fetch:
        folder = OUT / e.day / "国证补测" / datetime.now(TZ).strftime("%H%M%S%f")
        folder.mkdir(parents=True)
        print(folder, keys, flush=True)
        collect(keys, folder, 5)
    rows = review(e, keys, folder)
    if args.feed:
        historical(e, rows, args.feed, folder)
