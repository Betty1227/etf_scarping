"""三秒试算与证据回放。python3 market.py --help"""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
from queue import Queue, Empty
from threading import Event, Thread
import time
from datetime import datetime
from urllib.parse import urlsplit, parse_qs

from market_feed import scan
from pcf_fetch import ROOT, OUT, TZ
from quotes import Engine, period, MAX_AGE, MAX_SKEW
from universe import export, quote_ids


def evidence(day):
    folder = ROOT / "evidence"
    old = folder / f"{day}-quotes.json"
    if old.exists():
        data = json.loads(old.read_text(), parse_float=str)
        ids = parse_qs(urlsplit(data["url"]).query)["secids"][0].split(",")
        # 早期样例不含 f13。只允许一一对应的四代码原始回放。
        if ids != ["1.510300", "0.159915", "1.000300", "0.399006"]:
            raise ValueError("未知旧版样本")
        for x in data["snapshots"]:
            if [r["f12"] for r in x["values"]] != [s[2:] for s in ids]:
                raise ValueError("旧样例顺序不符")
            yield dict(
                x,
                provider="em",
                ids=ids,
                legacy=True,
                values=[dict(r, f13=k[0]) for r, k in zip(x["values"], ids)],
            )
    path = folder / f"{day}-scan.jsonl"
    if path.exists():
        with path.open() as f:
            for line in f:
                yield json.loads(line, parse_float=str)


def atomic(path, snapshot):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def save(path, rows):
    if rows:
        export(path, list(rows[0]), rows)


def stats(values):
    if not values:
        return "无样本"
    s = sorted(values)
    return " / ".join(f"{s[math.ceil(len(s)*p)-1]:.3f}" for p in (0.5, 0.95, 1))


def replay(engine):
    dest = OUT / engine.day / ("预采回放" if engine.staged else "行情回放")
    dest.mkdir(parents=True, exist_ok=True)
    etfs = set()
    idx = set()
    eligible = {}
    peak = None
    ticks = []
    samples = []
    lags = {"指数": [], "ETF": [], "时差": []}
    attempts = Counter()
    errors = Counter()
    last = None
    for event in evidence(engine.day):
        now = datetime.fromisoformat(event["received"])
        if last and now < last:
            raise ValueError("证据时间逆序")
        last = now
        engine.ingest(event)
        attempts[event["provider"]] += 1
        if event.get("error"):
            errors[event["error"]] += 1
        snap = engine.snapshot(now)
        rows = snap["明细"]
        if peak is None or snap["试算数"] > peak["试算数"]:
            peak = snap
        good = [r for r in rows if r["试算现差元"] is not None]
        if event.get("legacy"):
            samples.extend(good)
        for r in good:
            eligible[r["ETF代码"]] = r
            lags["时差"].append(r["时差秒"])
        for (key, provider), q in engine.cache.items():
            if q.received != now:
                continue
            is_idx = key in engine.indices
            lags["指数" if is_idx else "ETF"].append((now - q.at).total_seconds())
            if engine.inspect(key, provider, now)[1] not in ("", "过期"):
                continue
            (idx if is_idx else etfs).add(key)
        within = sum(
            all(
                (now - datetime.fromisoformat(r[f])).total_seconds() <= 3
                for f in ("指数行情时间", "ETF行情时间")
            )
            for r in good
        )
        ticks.append(
            dict(
                接收时间=now.isoformat(),
                来源=event["provider"],
                请求数=len(event["ids"]),
                返回数=len(event["values"]),
                异常=event.get("error", ""),
                当刻可试算=len(good),
                双行情时间三秒内=within,
                正式实时数=0,
            )
        )
    if not ticks:
        raise ValueError("缺少该日证据")
    atomic(dest / "peak.json", peak)
    save(dest / "峰值时点.csv", peak["明细"])
    save(dest / "逐批统计.csv", ticks)
    save(dest / "开盘回放.csv", samples)
    details = []
    for key, x in engine.indices.items():
        row = dict(
            指数代码=key,
            指数名称=x["指数名称"],
            影响ETF数=x["纳入数"],
            曾通过行情核对="是" if key in idx else "否",
        )
        for provider, code in zip(("em", "qq"), quote_ids(key)):
            q = engine.cache.get((key, provider))
            reason = engine.inspect(key, provider, q.received if q else last)[1]
            row.update(
                {
                    provider + "候选": code,
                    provider + "返回名称": q.name if q else "",
                    provider + "核对": reason or "通过",
                    provider + "时点": q.at.isoformat() if q else "",
                    provider + "点位": q.price if q else "",
                    provider + "昨收": q.prev if q else "",
                }
            )
        details.append(row)
    save(dest / "指数核对.csv", details)
    gaps = []
    for r in engine.snapshot(last)["明细"]:
        k = r["ETF代码"]
        q = engine.cache.get((k, "em"))
        status = engine.inspect(k, "em", q.received if q else last)[1]
        code = r["跟踪指数代码"]
        gaps.append(
            dict(
                ETF代码=k,
                ETF名称=r["ETF名称"],
                跟踪指数代码=code,
                清单隔离=engine.products[k]["隔离"],
                ETF行情核对=status or "通过",
                曾有候选值="是" if k in etfs else "否",
                指数曾核对="是" if code in idx else "否",
                最近可试算时间=eligible.get(k, {}).get("计算时间", ""),
                末次状态=r["状态"],
                正式限制="IOPV口径与独立时标未核实",
            )
        )
    save(dest / "产品覆盖.csv", gaps)
    n = len(engine.products)
    count = len(engine.indices)
    no_code = sum(int(r["影响ETF数"]) for r in details if not r["em候选"] and not r["qq候选"])
    covered = sum(int(r["影响ETF数"]) for r in details if r["曾通过行情核对"] == "是")
    attempted = sum(
        (k, "em") in engine.cache or (k, "em") in engine.issues for k in engine.products
    )
    attempted_idx = sum(
        any((k, p) in engine.cache or (k, p) in engine.issues for p in ("em", "qq"))
        for k in engine.indices
    )
    report = f"""# {engine.day} 盘中行情覆盖与现差试算

名单日 {engine.baseline}，{'仅预采，未通过同日产品池验收' if engine.staged else '同日产品池'}。按实际回包时刻重放，包含分散的采样窗口。以下累计覆盖不代表同时在线。

| 观察项 | 结果 |
|---|---:|
| 发出过候选代码请求的 ETF，含请求失败 | {attempted} / {n} |
| 发出过候选代码请求的指数，含请求失败 | {attempted_idx} / {count} |
| 当日曾返回正数 f441 的 ETF | {len(etfs)} / {n} |
| 代码、名称、日期与点位曾通过检查的指数 | {len(idx)} / {count} |
| 上述指数关联 ETF | {covered} / {n} |
| 曾可试算 | {len(eligible)} / {n} |
| 同刻可试算峰值 | {peak['试算数']} / {n} |
| 两路行情时间均在三秒内的试算峰值 | {max(t['双行情时间三秒内'] for t in ticks)} / {n} |
| 有独立时间且口径已核验的 IOPV | 0 / {n} |
| 正式实时现差 | 0 / {n} |

[峰值明细](峰值时点.csv)对应 {peak['计算时间']}，每笔可用原始点位、昨收、昨日单位净值、f441、申赎单位复算。先算后按元取两位小数。[开盘样例](开盘回放.csv)的市场标识由原四代码请求顺序还原，限回放。

- [逐批统计](逐批统计.csv)包含东财 {attempts['em']} 批、腾讯 {attempts['qq']} 批。请求失败 {sum(errors.values())} 批，{dict(errors)}。记录拒收 {dict(engine.rejected)}。没有请求到、缺漏、错名等情况见[指数核对](指数核对.csv)和[产品覆盖](产品覆盖.csv)。无候选代码影响 {no_code} 只。
- 暂定行情年龄上限 {MAX_AGE} 秒，时差上限 {MAX_SKEW} 秒。ETF 行情时间不能代表 IOPV 更新时间，独立时间未知比例 100%。旧值失效后不再参与试算。
- 接收时行情年龄的中位数 / P95 / 最大值（秒），ETF 为 {stats(lags['ETF'])}，指数为 {stats(lags['指数'])}。按每次回包后可试算记录统计，两路行情时差为 {stats(lags['时差'])} 秒。
- 采样间隔不等于页面刷新间隔。缺少完整交易日、午休恢复和独立 IOPV 时效证据。仅供本地验证。
"""
    (dest / "行情覆盖报告.md").write_text(report)
    print(report)


def live(engine, rounds, seconds=3):
    dest = OUT / engine.day / ("预采试算" if engine.staged else "行情试算")
    dest.mkdir(parents=True, exist_ok=True)
    stop = Event()
    queue = Queue()

    def collect():
        while not stop.is_set():
            now = datetime.now(TZ)
            if now.date().isoformat() != engine.day:
                return
            if period(now) not in ("上午", "下午"):
                stop.wait(seconds)
                continue
            for source in ("em", "qq"):
                failed = 0
                for x in scan(engine.products, source, stop):
                    queue.put(x)
                    failed = failed + 1 if x.get("error") else 0
                    if x.get("http") in (401, 403, 429) or failed >= 3:
                        return
                    if period(datetime.now(TZ)) not in ("上午", "下午"):
                        break
                if stop.is_set() or period(datetime.now(TZ)) not in ("上午", "下午"):
                    break
            stop.wait(seconds)

    worker = Thread(target=collect, daemon=True)
    worker.start()
    deadline = time.monotonic()
    try:
        for _ in range(rounds):
            time.sleep(max(0, deadline - time.monotonic()))
            while True:
                try:
                    event = queue.get_nowait()
                except Empty:
                    break
                engine.ingest(event)
                with (dest / "行情.jsonl").open("a") as f:
                    print(json.dumps(event, ensure_ascii=False), file=f)
            snap = engine.snapshot(datetime.now(TZ))
            snap["采集线程"] = "运行" if worker.is_alive() else "已停止"
            atomic(dest / "latest.json", snap)
            with (dest / "刷新记录.jsonl").open("a") as f:
                print(
                    json.dumps({k: v for k, v in snap.items() if k != "明细"}, ensure_ascii=False),
                    file=f,
                )
            print(snap["计算时间"], snap["时段"], snap["试算数"], snap["采集线程"], flush=True)
            deadline += seconds
            if deadline < time.monotonic():
                deadline = time.monotonic() + seconds
    finally:
        stop.set()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("replay", "live"))
    parser.add_argument("day")
    parser.add_argument("--staged", action="store_true", help="显式读取预采表，仅试算")
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument("--rounds", type=int, default=5)
    duration.add_argument("--watch", action="store_true", help="双源持续运行至当日收盘")
    parser.add_argument(
        "--source",
        choices=("public", "em"),
        default="public",
        help="live 默认新浪和腾讯，em 为旧版东财试算",
    )
    parser.add_argument("--close", type=Path, help="live 可选，当日同源昨收核对缓存")
    parser.add_argument(
        "--priority", action="store_true", help="优先有批量指数及合格清单的 ETF，其余轮询"
    )
    parser.add_argument(
        "--keep-awake", action="store_true", help="macOS 当日采集期间临时防止空闲休眠"
    )
    parser.add_argument("--delayed", action="store_true", help="补采腾讯中证并匹配同期估值")
    args = parser.parse_args()
    if args.delayed and not (
        args.priority and args.close and args.mode == "live" and args.source == "public"
    ):
        parser.error("--delayed 需要双源 live --priority --close")
    if args.keep_awake and not args.watch:
        parser.error("--keep-awake 仅与 --watch 配合使用")
    if args.priority and (args.mode != "live" or args.source != "public"):
        parser.error("--priority 仅用于双源 live")
    if args.mode == "live" and (
        args.day != datetime.now(TZ).date().isoformat() or args.rounds <= 0
    ):
        parser.error("仅允许当日且轮数为正")
    if args.watch and (
        args.mode != "live" or args.source != "public" or period(datetime.now(TZ)) == "收盘"
    ):
        parser.error("--watch 仅支持收盘前的双源 live")
    if args.close and (args.mode != "live" or args.source != "public"):
        parser.error("仅双源盘中模式支持昨收核对缓存")
    if args.mode == "replay":
        replay(Engine(args.day, args.staged))
    elif args.source == "em":
        live(Engine(args.day, args.staged), args.rounds)
    else:
        from live_trial import TrialEngine, run

        cache = json.loads(args.close.read_text()) if args.close else None
        engine = TrialEngine(args.day, args.staged, cache)
        if args.priority:
            engine.prioritize()
        if args.delayed:
            engine.enable_delayed()
        from session_health import awake

        with awake(args.keep_awake):
            run(engine, None if args.watch else args.rounds)
