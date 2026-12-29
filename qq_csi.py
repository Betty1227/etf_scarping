"""腾讯中证批量补测，隔离于实时行情。"""

import json
import time
import argparse
from datetime import datetime
from pathlib import Path
from collections import Counter
from decimal import Decimal
import requests
from csi_gap import gaps
from quotes import Engine, OUT, TZ, previous, period, number
from iopv_probe import request, parse, check
from universe import export
from csi_review import match_rows


def symbols(engine):
    return {"cs" + k.split(".")[0].upper(): k for k in gaps(engine) if k.endswith(".CSI")}


def collect(engine):
    ids = list(symbols(engine))
    folder = OUT / engine.day / "腾讯中证" / datetime.now(TZ).strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    with requests.Session() as session, (folder / "batch.jsonl").open("x") as f:
        for i in range(5):
            now = datetime.now(TZ)
            if now.date().isoformat() != engine.day or period(now) not in ("上午", "下午"):
                break
            status, raw, error = request(session, "qq", ids, True)
            received = datetime.now(TZ).isoformat()
            values = list(parse("qq", raw, True)) if not error else []
            print(
                json.dumps(
                    dict(
                        ids=ids,
                        received=received,
                        started=now.isoformat(),
                        http=status,
                        values=values,
                    ),
                    ensure_ascii=False,
                ),
                file=f,
                flush=True,
            )
            print(received, status, len(values), flush=True)
            if error or not values:
                break
            if i < 4:
                time.sleep(12)
    return folder


def validate(values, recv, info, ref):
    if len(values) != 1:
        return "重复或缺失"
    v = values[0]
    state = check(v, recv, info)
    if state != "候选通过":
        return state
    if not ref:
        return "缺对照昨收"
    if abs(number(v[3]) - number(ref)) > Decimal("0.005"):
        return "昨收冲突"
    t = datetime.strptime(v[4], "%Y%m%d%H%M%S").replace(tzinfo=TZ)
    if period(t) != period(recv) or period(t) not in ("上午", "下午"):
        return "非同期"
    return "候选"


def review(engine, folder, cache, feed):
    if (
        cache["day"] != engine.day
        or cache["previous_day"] != previous(engine.day)
        or cache["kind"] != "价格指数"
    ):
        raise ValueError("昨收文件不匹配")
    counts = gaps(engine)
    mapping = symbols(engine)
    rows = []
    tables = {}
    seen = {}
    for line in (folder / "batch.jsonl").read_text().splitlines():
        e = json.loads(line)
        recv = datetime.fromisoformat(e["received"])
        if (
            recv.tzinfo is None
            or recv.astimezone(TZ).date().isoformat() != engine.day
            or Counter(e["ids"]) != Counter(mapping.keys())
        ):
            raise ValueError("批次日期或代码不符")
        recv = recv.astimezone(TZ)
        for sym, k in mapping.items():
            info = engine.indices[k]
            ref = cache["sources"]["etfirst"].get(k, {}).get("previous")
            values = [v for v in e["values"] if v[0] == sym] if e["http"] == 200 else []
            state = validate(values, recv, info, ref)
            _, name, last, prev, stamp, _ = values[0] if len(values) == 1 else [""] * 6
            row = dict(
                指数=k,
                名称=info["指数名称"],
                返回名称=name,
                关联ETF=counts[k],
                状态=state,
                点位=last,
                昨收=prev,
                对照昨收=ref,
                源时间=stamp,
                接收=e["received"],
                年龄秒="",
            )
            rows.append(row)
            if state != "候选":
                continue
            t = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
            row.update(源时间=t.strftime("%H:%M:%S"), 年龄秒=(recv - t).total_seconds())
            old = seen.get((k, stamp))
            if old:
                if (old["点位"], old["昨收"]) != (last, prev):
                    raise ValueError("同秒指数冲突")
                continue
            seen[k, stamp] = row
            tables.setdefault(e["received"], {})[k] = row
    if not rows:
        raise ValueError("无批次")
    export(folder / "指数复核.csv", list(rows[0]), rows)
    print(Counter(r["状态"] for r in rows))
    if feed:
        history = [r for table in tables.values() for r in match_rows(engine, table, feed)]
        if history:
            export(folder / "历史复核.csv", list(history[0]), history)
            print(
                Counter(r["状态"] for r in history),
                len({r["ETF代码"] for r in history if r["估值时间"]}),
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    p.add_argument("--close", required=True, type=Path)
    p.add_argument("--feed", type=Path)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fetch", action="store_true")
    mode.add_argument("--replay", type=Path)
    args = p.parse_args()
    engine = Engine(args.day, True)
    review(engine, args.replay or collect(engine), json.loads(args.close.read_text()), args.feed)
