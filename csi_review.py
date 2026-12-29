"""把中证分时样本与本地同期估值逐只核对，仅作延迟历史试算。"""

import argparse
from collections import defaultdict, Counter
from datetime import datetime
from pathlib import Path
from statistics import median

from quotes import Engine, TZ, readcsv, calculate, MAX_SKEW, MAX_AGE, number
from live_review import lines, verify_cash
from iopv_probe import symbol
from universe import export


def match(at, recv, history):
    # 每个来源仅选择在指数时刻之前（含）且在指数回包前已收到的最新估值。
    choices = {}
    for src, stamp, received, value in history:
        if not (stamp <= received <= recv and 0 <= (at - stamp).total_seconds() <= MAX_SKEW):
            continue
        if (received - stamp).total_seconds() > MAX_AGE:
            continue
        if src not in choices or stamp > choices[src][0]:
            choices[src] = (stamp, value)
        elif stamp == choices[src][0] and value != choices[src][1]:
            choices[src] = (stamp, None)
    if not choices:
        return None, "无同期估值"
    latest = max(dt for dt, v in choices.values())
    values = {v for dt, v in choices.values() if dt == latest}
    if None in values or len(values) != 1:
        return None, "同秒估值冲突"
    src = next(k for k in ("sina", "qq") if k in choices and choices[k][0] == latest)
    return (src, latest, choices[src][1]), ""


def review(engine, folder, feed):
    table = {r["指数"]: r for r in readcsv(folder / "指数缺口.csv")}
    rows = match_rows(engine, table, feed)
    export(folder / "历史复核.csv", list(rows[0]), rows)
    print(Counter(r["状态"] for r in rows))
    print(
        "指数接收年龄中位秒",
        median(float(r["年龄秒"]) for r in table.values() if r["状态"] == "候选"),
    )


def match_rows(engine, table, feed):
    targets = {
        k: p for k, p in engine.products.items() if not p["隔离"] and p["跟踪指数代码"] in table
    }
    lookup = {(src, symbol(k, src, False)): k for k in targets for src in ("sina", "qq")}
    history = defaultdict(list)
    good = [r for r in table.values() if r["状态"] == "候选"]
    if not good:
        raise ValueError("没有可复核的指数行情")
    start = min(r["源时间"] for r in good)
    earliest = datetime.fromisoformat(engine.day + "T" + start).replace(tzinfo=TZ)
    end = max(r["接收"] for r in good)
    for event in lines(feed / "行情.jsonl"):
        src = event["provider"]
        if event["error"] or event["received"] > end:
            continue
        recv = datetime.fromisoformat(event["received"])
        if recv.date().isoformat() != engine.day or (earliest - recv).total_seconds() > MAX_SKEW:
            continue
        repeats = Counter(v[0] for v in event["values"])
        for code, name, v, _, stamp, _ in event["values"]:
            k = lookup.get((src, code))
            if not k or code not in event["ids"] or repeats[code] != 1:
                continue
            try:
                t = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
                value = number(v)
            except (TypeError, ValueError):
                continue
            history[k].append((src, t, recv, value))
    rows = []
    for k, p in targets.items():
        key = p["跟踪指数代码"]
        r = table[key]
        pcf = p["清单"]
        row = dict(
            ETF代码=k,
            指数=key,
            指数时间=r["源时间"],
            指数接收=r["接收"],
            指数最新=r["点位"],
            指数昨收=r["昨收"],
            昨日单位净值=pcf["昨日单位净值"],
            最小申赎单位=pcf["最小申赎单位"],
            估值源="",
            估值时间="",
            IOPV候选值="",
            时差秒="",
            历史复核元="",
            状态=r["状态"],
        )
        if r["状态"] == "候选":
            at = datetime.fromisoformat(engine.day + "T" + r["源时间"]).replace(tzinfo=TZ)
            q, err = match(at, datetime.fromisoformat(r["接收"]), history[k])
            if q:
                src, t, value = q
                cash = calculate(
                    r["点位"], r["昨收"], row["昨日单位净值"], value, row["最小申赎单位"]
                )[1]
                row.update(
                    估值源=src,
                    估值时间=t.isoformat(),
                    IOPV候选值=value,
                    时差秒=(at - t).total_seconds(),
                    历史复核元=cash,
                    状态="仅历史复核",
                )
                verify_cash(dict(row, 试算现差元=cash))
            else:
                row["状态"] = err
        rows.append(row)
    return rows


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day")
    p.add_argument("folder", type=Path)
    p.add_argument("feed", type=Path)
    args = p.parse_args()
    review(Engine(args.day, True), args.folder, args.feed)
