"""按真实回包时间复核分层样本，或逐帧复核双源试算。不会写入看板缓存。"""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from fractions import Fraction
from live_trial import TrialEngine, PROVIDERS
from market import stats, save
from quotes import number, TZ


def lines(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


def verify_cash(r):
    """用输入字符串构造有理数，独立核算至分，正负半分均远离零。"""
    last, prev, nav, iopv, cu = (
        Fraction(str(r[k]))
        for k in ("指数最新", "指数昨收", "昨日单位净值", "IOPV候选值", "最小申赎单位")
    )
    exact = (last / prev * nav - iopv) * cu * 100
    cents = int(abs(exact) + Fraction(1, 2))
    if Fraction(r["试算现差元"]) * 100 != (-cents if exact < 0 else cents):
        raise ValueError("独立复算不符 " + r["ETF代码"])


def review(engine, folder):
    sample = (folder / "样本.json").exists()
    if sample:
        keys = json.loads((folder / "样本.json").read_text())
        if any(engine.products[k]["跟踪指数代码"] != v for k, v in keys.items()):
            raise ValueError("抽样跟踪关系变化")
        engine.products = {k: engine.products[k] for k in keys}
        engine.indices = {k: engine.indices[k] for k in set(keys.values())}
        events = sorted(
            (e for src in PROVIDERS for e in lines(folder / (src + ".jsonl"))),
            key=lambda e: e["received"],
        )
        # 每对同轮请求取晚到时刻为检查点，缺源也保留。按时间推进，禁止引用后续回包。
        marks = {}
        for e in events:
            marks[e["cycle"]] = e["received"]
        ticks = [dict(计算时间=t) for t in sorted(marks.values())]
    else:
        events = list(lines(folder / "行情.jsonl"))
        ticks = list(lines(folder / "刷新记录.jsonl"))
    if not ticks or not events:
        raise ValueError("无可核验记录")
    if ticks[0].get("分级采集") and not engine.delayed:
        engine.prioritize().enable_delayed()
    metrics = defaultdict(list)
    errors = Counter()
    requests = Counter()
    timing = defaultdict(list)
    joined = defaultdict(dict)
    for e in events:
        src = e["provider"]
        received = datetime.fromisoformat(e["received"])
        if received.date().isoformat() != engine.day or received.tzinfo is None:
            raise ValueError("接收日期错误")
        requests[src] += 1
        if e["error"]:
            errors[src] += 1
        metrics[src + "请求耗时毫秒"].append(e["ms"])
        timing[src, e["cycle"]].append(e)
        for code, _, value, _, stamp, _ in e["values"]:
            if engine.delayed and src == "qq" and code in engine.delayed.batch:
                key, index = engine.delayed.batch[code]
            else:
                key, index = engine.lookup[src][code]
            try:
                at = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
                v = number(value)
            except (ValueError, TypeError):
                continue
            if at.date() != received.date() or at > received:
                continue
            metrics[src + ("指数" if index else "估值侧") + "接收年龄秒"].append(
                (received - at).total_seconds()
            )
            if sample and not index:
                joined[e["cycle"], key][src] = (at, v)
    for (src, _), parts in timing.items():
        if len(parts) == parts[0].get("planned", 1 if sample else len(engine.plans[src])):
            metrics[src + "完整轮耗时秒"].append(
                (
                    datetime.fromisoformat(parts[-1]["received"])
                    - datetime.fromisoformat(parts[0]["started"])
                ).total_seconds()
            )
    paired = Counter()
    for pair in joined.values():
        if len(pair) == 2:
            (a, x), (b, y) = pair.values()
            paired[("同秒" if a == b else "异秒") + ("同值" if x == y else "异值")] += 1
    frames = []
    coverage = {k: Counter() for k in engine.products}
    counts = Counter()
    i = 0
    last = None
    for t in ticks:
        now = datetime.fromisoformat(t["计算时间"])
        if last:
            metrics["复核间隔秒"].append((now - last).total_seconds())
        last = now
        while i < len(events) and (
            events[i]["received"] <= t["计算时间"] if sample else i < t["已处理批次"]
        ):
            engine.ingest(events[i])
            i += 1
        snap = engine.snapshot(now)
        if not sample and any(
            snap[k] != t[k]
            for k in ("总数", "试算数", "两路三秒内数", "正式实时数", "可用估值数", "可用指数数")
        ):
            raise ValueError("计数无法复现 " + t["计算时间"])
        frames.append(
            {
                k: snap[k]
                for k in (
                    "计算时间",
                    "总数",
                    "清单可用数",
                    "可用估值数",
                    "可用指数数",
                    "试算数",
                    "近实时试算数",
                    "延迟试算数",
                    "两路三秒内数",
                    "仅ETF时标数",
                    "正式实时数",
                )
            }
        )
        for r in snap["明细"]:
            c = coverage[r["ETF代码"]]
            c[r["状态"]] += 1
            counts[r["状态"]] += 1
            if r["试算现差元"] is None:
                continue
            verify_cash(r)
            for f in ("ETF年龄秒", "指数年龄秒", "时差秒"):
                metrics["试算" + f].append(r[f])
            c["合格"] += 1
            c["三秒"] += int(r["两路三秒内"])
    save(folder / "逐轮复核.csv", frames)
    detail = []
    for k, p in engine.products.items():
        c = coverage[k]
        detail.append(
            dict(
                ETF代码=k,
                跟踪指数代码=p["跟踪指数代码"],
                清单异常=p["隔离"],
                总轮数=len(ticks),
                可试算轮数=c["合格"],
                双时标三秒内轮数=c["三秒"],
                隔离原因及次数=json.dumps(
                    {
                        a: b
                        for a, b in c.items()
                        if a not in ("合格", "三秒") and not a.startswith("试算")
                    },
                    ensure_ascii=False,
                ),
            )
        )
    save(folder / "逐只复核.csv", detail)
    info = dict(
        交易日=engine.day,
        名单日=engine.baseline,
        口径="样本同轮最后回包时复核" if sample else "后端实际计算时刻复核",
        起始=ticks[0]["计算时间"],
        结束=ticks[-1]["计算时间"],
        产品数=len(engine.products),
        指数数=len(engine.indices),
        请求数=requests,
        失败数=errors,
        轮数=len(ticks),
        状态次数=counts,
        曾试算=sum(c["合格"] > 0 for c in coverage.values()),
        曾双时标三秒内=sum(c["三秒"] > 0 for c in coverage.values()),
        估值对照=paired,
    )
    for key in (
        "清单可用数",
        "可用估值数",
        "可用指数数",
        "试算数",
        "两路三秒内数",
        "仅ETF时标数",
        "正式实时数",
    ):
        values = [f[key] for f in frames]
        info[key] = dict(最低=min(values), 中位=median(values), 峰值=max(values), 累计=sum(values))
    info["分布"] = {
        k: dict(
            样本=len(v),
            中位_P95_最大=stats(v),
            三秒内=sum(x <= 3 for x in v) if k.endswith("秒") and not k.endswith("毫秒") else None,
        )
        for k, v in metrics.items()
    }
    (folder / "盘中复核.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
    return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--staged", action="store_true")
    parser.add_argument("--close", type=Path)
    args = parser.parse_args()
    e = TrialEngine(
        args.day, args.staged, json.loads(args.close.read_text()) if args.close else None
    )
    print(json.dumps(review(e, args.folder), ensure_ascii=False, indent=2))
