"""按前次缺口逐只核对 etfirst 指数，仅供诊断。"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import time
from decimal import Decimal
from collections import Counter
from quotes import OUT, TZ, readcsv, number, calculate, unique
from universe import export
import etfirst_review as er
from quotes import canonical
from probe_review import read_run
from statistics import median


def collect(targets):
    headers = er._load_session()
    now = datetime.now(TZ)
    folder = OUT / now.date().isoformat() / "指数补测" / now.strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    fails = 0
    with (folder / "samples.jsonl").open("x") as f:
        for j, key in enumerate(targets):
            code = key.split(".")[0].upper()
            entry = dict(key=key, started=datetime.now(TZ).isoformat())
            tick = time.monotonic()
            stop = False
            try:
                payload = er._post(
                    headers,
                    "/retail/wj-skill/indexDetail/aggregate",
                    dict(indexCode=code, indexType="2", netInflowType="major"),
                )
                data = (payload.get("data") or {}).get("results") or {}
                meta = data.get("queryIndexDetail") or {}
                quote = data.get("getRealTimeData") or {}
                entry.update(code=meta.get("indexCode"), name=meta.get("indexName"))
                entry.update(
                    {
                        k: quote.get(k)
                        for k in (
                            "tradingDay",
                            "time",
                            "closePrice",
                            "preClosePrice",
                            "percentageChange",
                        )
                    }
                )
                if not data:
                    entry["error"] = "空响应"
            except Exception as exc:
                status = next((x for x in ("401", "403", "429") if "HTTP " + x in str(exc)), None)
                entry["error"] = status or type(exc).__name__
                stop = bool(status)
            entry.update(
                received=datetime.now(TZ).isoformat(), ms=round((time.monotonic() - tick) * 1000, 1)
            )
            print(json.dumps(entry, ensure_ascii=False), file=f, flush=True)
            fails = fails + 1 if entry.get("error") else 0
            if stop or fails >= 3:
                break
            if j % 20 == 0:
                print(j + 1, entry.get("name"), entry.get("tradingDay"), flush=True)
            time.sleep(max(0.25, 1.05 - (time.monotonic() - tick)))
    return folder


def catalogue(folder, targets):
    """读取指数列表中目标代码的全称和简称，禁止用列表涨幅替代点位。"""
    codes = {k.split(".")[0].upper() for k in targets}
    headers = er._load_session()
    with (folder / "catalogue.jsonl").open("x") as log:
        previous = set()
        for page in range(1, 21):
            tick = time.monotonic()
            reply = er._post(
                headers,
                "/retail/wj-skill/indexBase/indexEtfList",
                dict(type="1", pageNo=page, pageSize=100),
            )
            data = reply.get("data") or {}
            rows = data.get("dataList") or []
            if not rows:
                break
            if page == 1:
                print(data.keys(), list(rows[0]), flush=True)
            ids = {r["indexCd"] for r in rows}
            if ids <= previous:
                break
            previous.update(ids)
            selected = [
                {
                    k: r.get(k)
                    for k in (
                        "indexCd",
                        "indexName",
                        "indexFullName",
                        "closePrice",
                        "yield",
                        "dataDate",
                        "yieldDate",
                        "time",
                        "preClosePrice",
                    )
                }
                for r in rows
                if r["indexCd"] in codes
            ]
            print(
                json.dumps(
                    dict(
                        page=page,
                        count=len(rows),
                        ms=round((time.monotonic() - tick) * 1000, 1),
                        received=datetime.now(TZ).isoformat(),
                        rows=selected,
                    ),
                    ensure_ascii=False,
                ),
                file=log,
                flush=True,
            )
            print(page, len(rows), len(codes & previous), flush=True)
            if codes <= previous or len(rows) < 100:
                break
            time.sleep(1.5)


# 人工对照同码的指数简称与全称，限本次候选核验。
ALIASES = {
    "399966.SZ": ("中证800证保", "800证保", "中证800证券保险指数"),
    "h30184.CSI": ("中证全指半导体", "半导体", "中证全指半导体产品与设备指数"),
}


def validate(day, key, title, meta, q):
    if not q:
        return "未采集"
    if q.get("error"):
        return q["error"]
    if not meta:
        return "列表无记录"
    code = key.split(".")[0].upper()
    if q.get("code") != code or meta.get("indexCd") != code:
        return "代码不符"
    full = meta.get("indexFullName")
    short = meta.get("indexName")
    if not full or not short or canonical(q.get("name")) != canonical(full):
        return "全称待核验"
    if canonical(title) not in (
        canonical(short),
        canonical(full),
        canonical(full.removesuffix("指数")),
    ) and ALIASES.get(key) != (title, short, full):
        return "简称待核验"
    if any(
        q.get(f) in (None, "")
        for f in ("time", "tradingDay", "closePrice", "preClosePrice", "percentageChange")
    ):
        return "缺详情行情字段"
    if any(
        str(d) != day.replace("-", "")
        for d in (q.get("tradingDay"), meta.get("dataDate"), meta.get("yieldDate"))
    ):
        return "日期不符"
    try:
        ts = str(q["time"]).zfill(9)
        if len(ts) != 9:
            return "时间异常"
        at = datetime.strptime(day + ts, "%Y-%m-%d%H%M%S%f").replace(tzinfo=TZ)
        if at > datetime.fromisoformat(q["received"]) or at.hour < 15:
            return "非收盘数据"
        last = number(q["closePrice"]) / 10000
        prev = number(q["preClosePrice"]) / 10000
        if abs(last - number(meta["closePrice"])) > Decimal(".005"):
            return "点位差异"
        pct = (last / prev - 1) * 100
        for v in (q["percentageChange"], meta["yield"]):
            v = Decimal(str(v))
            if not v.is_finite() or abs(pct - v) > Decimal(".005"):
                return "涨幅差异"
    except (KeyError, TypeError, ArithmeticError, ValueError):
        return "字段异常"
    return "盘后候选通过"


def load_targets(day, idx):
    from quotes import Engine

    engine = Engine(day, True)
    gaps = unique(readcsv(idx / "缺口.csv"), "代码")
    weights = Counter(p["跟踪指数代码"] for p in engine.products.values() if not p["隔离"])
    return engine, sorted(gaps, key=lambda k: -weights[k])


def report(day, idx, etf, folder):
    engine, targets = load_targets(day, idx)
    pages = list(map(json.loads, (folder / "catalogue.jsonl").read_text().splitlines()))
    catalogue_rows = unique([r for p in pages for r in p["rows"]], "indexCd")
    details = unique(list(map(json.loads, (folder / "samples.jsonl").read_text().splitlines())), "key")
    a, b = read_run(idx, day), read_run(etf, day)
    if set(details) - set(targets):
        raise ValueError("样本不属于本轮缺口")
    passed = {}
    checks = []
    for k in targets:
        title = engine.indices[k]["指数名称"]
        meta = catalogue_rows.get(k.split(".")[0].upper(), {})
        q = details.get(k, {})
        status = validate(day, k, title, meta, q)
        if status == "盘后候选通过":
            passed[k] = q
        checks.append(
            dict(
                指数=k,
                原简称=title,
                关联数=engine.indices[k]["纳入数"],
                返回代码=q.get("code"),
                列表简称=meta.get("indexName"),
                详情全称=q.get("name"),
                交易日=q.get("tradingDay"),
                行情时间=q.get("time"),
                最新原值=q.get("closePrice"),
                昨收原值=q.get("preClosePrice"),
                列表点位=meta.get("closePrice"),
                详情涨幅百分数=q.get("percentageChange"),
                耗时毫秒=q.get("ms"),
                状态=status,
            )
        )
    rows = []
    for k, p in engine.products.items():
        code = p["跟踪指数代码"]
        pc = p["清单"]
        s, t = b.get(("sina", k)), b.get(("qq", k))
        q = passed.get(code)
        qq = a.get(("qq", code))
        alt = a.get(("sina", code))
        reason = p["隔离"]
        last = prev = stamp = cash = source = rounding_error = None
        if q:
            last = number(q["closePrice"]) / 10000
            prev = number(q["preClosePrice"]) / 10000
            stamp = str(q["tradingDay"]) + str(q["time"]).zfill(9)
            source = "etfirst"
        elif qq:
            last, prev, stamp = qq["数值"], qq["昨收"], qq["行情时间"]
            source = "腾讯"
            if alt and any(
                abs(number(qq[f]) - number(alt[f])) > Decimal(".01") for f in ("数值", "昨收")
            ):
                reason = reason or "指数差异"
        else:
            reason = reason or "指数未通过"
        if not s or not t or number(s["数值"]) != number(t["数值"]):
            reason = reason or "ETF双源异常"
        if not reason:
            cash = calculate(last, prev, pc["昨日单位净值"], s["数值"], pc["最小申赎单位"])[1]
            if q:
                # 仅诊断两位百分数造成的金额偏差，禁止用于正式计算。
                pct = Decimal(str(catalogue_rows[q["code"]]["yield"]))
                rounded = calculate(100 + pct, 100, pc["昨日单位净值"], s["数值"], pc["最小申赎单位"])[
                    1
                ]
                rounding_error = abs(Decimal(cash) - Decimal(rounded))
        rows.append(
            dict(
                ETF代码=k,
                名称=p["ETF名称"],
                指数=code,
                指数源=source,
                指数最新=last,
                指数昨收=prev,
                指数时间=stamp,
                新浪估值=(s or {}).get("数值"),
                估值时间=(s or {}).get("行情时间"),
                昨日净值=pc.get("昨日单位净值"),
                申赎单位=pc.get("最小申赎单位"),
                盘后试算元=cash,
                使用列表涨幅的绝对误差元=rounding_error,
                状态=reason or "仅盘后复核",
            )
        )
    for name, records in [("指数补测.csv", checks), ("合并复核.csv", rows)]:
        export(folder / name, list(records[0]), records)
    ok = [r for r in rows if r["盘后试算元"] is not None]
    errors = [r["使用列表涨幅的绝对误差元"] for r in ok if r["指数源"] == "etfirst"]
    summary = dict(
        列表请求累计秒=round(sum(p["ms"] for p in pages) / 1000, 3),
        详情首发至末收秒=(
            (
                datetime.fromisoformat(max(r["received"] for r in details.values()))
                - datetime.fromisoformat(min(r["started"] for r in details.values()))
            ).total_seconds()
            if details
            else None
        ),
        列表涨幅误差中位元=str(median(errors)) if errors else None,
        列表涨幅最大误差元=str(max(errors)) if errors else None,
        列表涨幅误差超过百元=sum(x > 100 for x in errors),
        数据日=day,
        列表页数=len(pages),
        列表命中=len(catalogue_rows),
        请求数=len(details),
        指数核验=Counter(r["状态"] for r in checks),
        复算来源=Counter(r["指数源"] for r in ok),
        复算总数=len(ok),
        产品状态=Counter(r["状态"] for r in rows),
        详情累计秒=round(sum(r["ms"] for r in details.values()) / 1000, 2),
    )
    (folder / "汇总.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    rejected = [r for r in checks if r["状态"] != "盘后候选通过"]
    missing = [r for r in rows if r["状态"] == "指数未通过"]
    export(folder / "待核指数.csv", list(checks[0]), rejected)
    export(folder / "待补产品.csv", list(rows[0]), missing)
    note = f"""# {day} 指数缺口与盘后复核

本次采集目录为 {folder.name}。使用 {day} 的预采清单、盘后双源估值与同一交易日的指数行情。采样时刻不同，仅做算术验证。

| 复核项 | 数量 |
|---|---:|
| 列表目标命中 | {len(catalogue_rows)} / {len(targets)} |
| 逐只请求 | {len(details)} / {len(targets)} |
| 新增通过指数 | {len(passed)} / {len(targets)} |
| 原腾讯指数关联可复算 ETF | {summary['复算来源']['腾讯']} |
| 新增 etfirst 关联可复算 ETF | {summary['复算来源']['etfirst']} |
| 合计可复算 | {len(ok)} / {len(rows)} |
| 未隔离但缺指数 | {len(missing)} |
| 清单隔离 | {sum(bool(p['隔离']) for p in engine.products.values())} |

[指数核对](指数补测.csv) · [待核指数](待核指数.csv) · [合并结果](合并复核.csv) · [仅缺指数的产品](待补产品.csv)

详情首发至末收 {summary['详情首发至末收秒']} 秒。列表共 {len(pages)} 页，请求累计 {summary['列表请求累计秒']} 秒，未计页间等待。两者均为独立采集，列表与详情来自同一供应商。

以最新点位与昨收之比作为基准，若替换为列表的两位百分数，新增产品的每篮子金额绝对偏差中位数为 {summary['列表涨幅误差中位元']} 元，最大 {summary['列表涨幅最大误差元']} 元，超过百元共 {summary['列表涨幅误差超过百元']} 只。该替换仅用于测量精度损失。

未写入正式榜单。行情时间来自详情交易日和时间，原始点位及昨收除以 10000。详情与列表同码、名称匹配、同日、点位差不超过 0.005 点、涨幅差不超过 0.005 个百分点方可作盘后候选。列表无独立时刻和昨收，不参与实际复算。
"""
    (folder / "补测报告.md").write_text(note)
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("idx", type=Path)
    parser.add_argument("etf", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fetch", action="store_true")
    mode.add_argument("--replay", type=Path)
    args = parser.parse_args()
    dest = args.replay
    if args.fetch:
        _, targets = load_targets(args.day, args.idx)
        dest = collect(targets)
        samples = [json.loads(x) for x in (dest / "samples.jsonl").read_text().splitlines()]
        if len(samples) != len(targets) or samples[-1].get("error"):
            raise SystemExit("采集停止，已保存明细")
        catalogue(dest, targets)
    report(args.day, args.idx, args.etf, dest)
