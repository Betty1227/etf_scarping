"""沪深 ETF 每日申赎清单。显式指定交易日，默认只做本地重放。"""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import sqlite3
import zlib
from xml.etree import ElementTree as ET

from constituents import market, basket_hash
from pcf_evidence import hashes
from pcf_fetch import ARCHIVE, OUT, archived, check, collect, pool, previous
from universe import export

FIELDS = (
    "交易日 ETF代码 ETF名称 状态 原因 净值日 昨日单位净值 最小申赎单位 申赎单位净值 "
    "昨日现金差额 预估现金部分 红利金额 发布IOPV 允许申购 允许赎回 跟踪指数代码 清单指数代码 "
    "清单指数代码源 指数核对 成份代码核对 精度提示 前日最小申赎单位 单位变更 清单条目数 现金占位项数 版本 抓取时间 最近确认时间 SHA256 来源"
).split()
OK = "通过"
REVIEW = "待核验"
MISSING = "缺失"
INVALID = "无效"


def number(el, tag, positive=False):
    try:
        val = Decimal(el.findtext(tag, ""))
    except InvalidOperation as e:
        raise ValueError("数值字段缺失或格式错误 " + tag) from e
    if not val.is_finite() or (positive and val <= 0):
        raise ValueError("数值越界 " + tag)
    return val


# 仅使用编制方案明确列出的沪深双代码，不按数字前缀猜测。
DUAL = {"000300.SH": "399300", "000903.SH": "399903"}


def parse(raw, key, day, idx, expected_hash=None, prior_unit=None):
    root = check(raw, key, day)
    sh = key.endswith(".SH")
    nav = number(root, "NAV", True)
    unit = number(root, "CreationRedemptionUnit", True)
    if unit != int(unit):
        raise ValueError("申赎单位非整数")
    total = number(root, "NAVperCU", True)
    cash = number(root, "PreCashComponent" if sh else "CashComponent")
    estimated = number(root, "EstimatedCashComponent" if sh else "EstimateCashComponent")
    dividend = number(root, "DividendPerCU") if root.find("DividendPerCU") is not None else None
    alerts = []
    # 允许按千分位发布且末尾零省略的单位净值。只提示差额，不反推或替换官方 NAV。
    # NAVperCU 对应 T-1 的篮子。前日份数仅用于对账，计算输入始终使用 T 日 CU。
    basis = prior_unit or unit
    gap = abs(total - basis * nav)
    precision = ""
    if gap > Decimal("0.00005") * basis + Decimal("0.01"):
        if nav == nav.quantize(Decimal("0.001")) and gap <= Decimal("0.0005") * basis + Decimal(
            "0.01"
        ):
            precision = "差额在三位小数舍入范围，沿用原值"
        else:
            alerts.append("单位净值与篮子总净值不一致")
    if dividend:
        alerts.append("当日分红")
    flags = {"Y": "是", "N": "否", "1": "是", "0": "否"}
    if sh:
        switch = root.findtext("CreationRedemptionSwitch")
        if switch not in ("0", "1", "2", "3"):
            raise ValueError("申赎开关异常")
        can_create = "是" if switch in ("1", "2") else "否"
        can_redeem = "是" if switch in ("1", "3") else "否"
    else:
        if root.findtext("SecurityIDSource") != "102":
            raise ValueError("基金市场不符")
        can_create = flags.get(root.findtext("Creation"))
        can_redeem = flags.get(root.findtext("Redemption"))
    publish = flags.get(root.findtext("PublishIOPVFlag" if sh else "Publish"))
    if not all((publish, can_create, can_redeem)):
        raise ValueError("申赎或发布标志异常")
    if publish == "否":
        alerts.append("不发布 IOPV")
    actual = root.findtext("UnderlyingSecurityID", "").strip()
    source = root.findtext("UnderlyingSecurityIDSource", "").strip()
    code, suffix = idx.split(".")
    match = "清单未给出，沿用 M1"
    members = [
        c.findtext("UnderlyingSecurityID" if not sh else "InstrumentID", "")
        for c in root.findall(".//Component")
    ]
    compared = "未比对"
    if expected_hash:
        stocks = [c for c in members if sh or c != "159900"]
        compared = "集合相同" if basket_hash(stocks) == expected_hash else "集合有差异"
    if actual:
        match = "代码一致"
        if source in ("103", "106"):
            match = "指数代码源涉及其他市场"
            alerts.append(match)
        elif DUAL.get(idx) == actual and source == "102":
            match = "官方沪深双代码"
        elif actual.upper() != code.upper():
            match = "指数代码冲突"
            alerts.append(match)
        elif source and suffix in ("SH", "SZ") and source != {"SH": "101", "SZ": "102"}[suffix]:
            match = "代码一致，代码源不同"
            if source not in ("101", "102") or compared != "集合相同":
                alerts.append(match)
    elif not sh:
        alerts.append("深市清单缺少拟合指数")
    parts = root.findall("ComponentList/Component" if sh else "Components/Component")
    if not parts or len(parts) != int(root.findtext("RecordNumber" if sh else "TotalRecordNum", "-1")):
        raise ValueError("清单条目数不符")
    proxies = 0
    unexpected = []
    for item in parts:
        ticker = item.findtext("InstrumentID" if sh else "UnderlyingSecurityID", "")
        venue = item.findtext("UnderlyingSecurityID" if sh else "UnderlyingSecurityIDSource", "")
        if not sh and ticker == "159900" and venue == "102":
            proxies += 1
            continue
        party = market(ticker)
        if party not in ("沪A", "深A") or venue != ("101" if party == "沪A" else "102"):
            unexpected.append(ticker + "@" + venue)
    if proxies == len(parts):
        raise ValueError("清单无成份证券")
    if unexpected:
        alerts.append("证券市场异常 " + ",".join(unexpected[:3]))
    return dict(
        前日最小申赎单位=prior_unit or "",
        单位变更=("是" if prior_unit != unit else "否") if prior_unit else "前日未归档",
        精度提示=precision,
        成份代码核对=compared,
        净值日=previous(day),
        昨日单位净值=str(nav),
        最小申赎单位=int(unit),
        申赎单位净值=str(total),
        昨日现金差额=str(cash),
        预估现金部分=str(estimated),
        红利金额="" if dividend is None else str(dividend),
        发布IOPV=publish,
        允许申购=can_create,
        允许赎回=can_redeem,
        清单指数代码=actual,
        清单指数代码源=source,
        指数核对=match,
        清单条目数=len(parts),
        现金占位项数=proxies,
        状态=REVIEW if alerts else OK,
        原因="；".join(alerts),
    )


def previous_unit(root, day, key):
    prior = previous(day)
    try:
        raw, _ = archived(root, prior, key)
        n = number(check(raw, key, prior), "CreationRedemptionUnit", True)
        return int(n) if n == int(n) else None
    except (ValueError, ET.ParseError, EOFError, zlib.error, OSError, KeyError, IndexError):
        return None


def evaluate(day, p, root, errors, refs=None):
    key = p["ETF代码"]
    row = dict.fromkeys(FIELDS, "")
    row.update(交易日=day, ETF代码=key, ETF名称=p["ETF名称"], 跟踪指数代码=p["跟踪指数代码"])
    try:
        raw, meta = archived(root, day, key)
        row.update(
            版本=meta["version"],
            SHA256=meta["sha256"],
            来源=meta["url"],
            抓取时间=meta["fetched"],
            最近确认时间=meta["checked"],
        )
        row.update(
            parse(
                raw,
                key,
                day,
                p["跟踪指数代码"],
                (refs or {}).get(p["跟踪指数代码"]),
                previous_unit(root, day, key),
            )
        )
        if key in errors:
            row.update(
                状态=REVIEW,
                原因="；".join(filter(None, [row["原因"], "最新请求未确认 " + errors[key]])),
            )
    except FileNotFoundError:
        row.update(状态=MISSING, 原因=errors.get(key, "无当日归档"))
    except (ValueError, ET.ParseError, EOFError, zlib.error, OSError, KeyError, IndexError) as e:
        row.update(状态=INVALID, 原因=str(e)[:200])
    return row


def store_db(path, day, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS pcf_daily(
           day TEXT NOT NULL, etf TEXT NOT NULL, status TEXT NOT NULL,
           nav_day TEXT, nav TEXT, unit INTEGER, index_code TEXT, version INTEGER,
           sha256 TEXT, detail TEXT NOT NULL, PRIMARY KEY(day,etf))"""
        )
        db.execute("DELETE FROM pcf_daily WHERE day=?", (day,))
        db.executemany(
            "INSERT INTO pcf_daily VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    day,
                    r["ETF代码"],
                    r["状态"],
                    r["净值日"] or None,
                    r["昨日单位净值"] or None,
                    r["最小申赎单位"] or None,
                    r["跟踪指数代码"],
                    r["版本"] or None,
                    r["SHA256"] or None,
                    json.dumps(r, ensure_ascii=False),
                )
                for r in rows
            ],
        )
        db.execute(
            "CREATE VIEW IF NOT EXISTS pcf_ready AS SELECT * FROM pcf_daily WHERE status='通过'"
        )


def report(day, products, root=ARCHIVE, out=OUT, errors=None):
    dest = out / day / "pcf"
    dest.mkdir(parents=True, exist_ok=True)
    refs = hashes(day)
    rows = [evaluate(day, p, root, errors or {}, refs) for p in products.values()]
    issues = [r for r in rows if r["状态"] != OK]
    qualified = [r for r in rows if r["状态"] == OK]
    notes = [
        r
        for r in rows
        if r["精度提示"]
        or r["单位变更"] == "是"
        or r["指数核对"] in ("官方沪深双代码", "代码一致，代码源不同")
    ]
    for name, subset in [
        ("复核明细", notes),
        ("申赎清单日表", rows),
        ("异常与缺失", issues),
        ("计算输入", qualified),
    ]:
        path = dest / (name + ".csv")
        tmp = path.with_suffix(".tmp")
        export(tmp, FIELDS, subset)
        tmp.replace(path)
    store_db(out / "pcf.sqlite3", day, rows)
    summary = Counter(r["状态"] for r in rows)
    lines = [
        f"# 申购赎回清单核验 · {day}",
        "",
        f"产品池 {len(rows)} 只，[日表](申赎清单日表.csv)中 {len(qualified)} 只通过 PCF 检查，[异常或缺失](异常与缺失.csv) {len(issues)} 只。净值基准日为 {previous(day)}。",
        "",
        "仅[计算输入](计算输入.csv)进入后续行情核验，申赎暂停单独标记。通过 PCF 检查不代表实时行情已就绪。",
        "",
        "| 市场 | 应有 | 通过 | 待核验 | 缺失 | 无效 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for m in ("SH", "SZ"):
        c = Counter(r["状态"] for r in rows if r["ETF代码"].endswith(m))
        lines.append(
            f"| {m} | {sum(c.values())} | {c[OK]} | {c[REVIEW]} | {c[MISSING]} | {c[INVALID]} |"
        )
    lines += ["", "## 异常原因", ""]
    for reason, n in Counter(x["原因"] for x in issues).most_common(12):
        lines.append(f"- {n} 只 · {reason}")
    if not issues:
        lines.append("无异常。")
    lines += [
        "",
        "## 需要关注的差异",
        "",
        f"[复核明细](复核明细.csv)共 {len(notes)} 条。代码源不同仅在指数数字相同且证券代码集合完全一致时放行。沪深双代码仅按已核实的编制方案识别。未通过的记录也列入异常表。",
        "",
        f'净值精度提示 {sum(bool(r["精度提示"]) for r in rows)} 只，仍使用清单原值。详见[技术方案](../../../TECH_SPEC.md)。',
    ]
    lines += [
        "",
        "## 字段说明",
        "",
        "净值单位为元/份，申赎单位为份/篮子，其他金额为元/篮子。红利空白表示原文未提供。指数代码源使用清单原值。沪市清单通常未提供跟踪指数，保留 M1 映射供后续复核。",
        "",
        "归档原文按交易日、市场、六位代码和 SHA-256 定位。更正前版本保留在 versions.json。",
    ]
    for flag in ("允许申购", "允许赎回", "发布IOPV"):
        lines.append(f"\n{flag}为否的产品有 {sum(r[flag]=='否' for r in rows)} 只。")
    (dest / "核验报告.md").write_text("\n".join(lines) + "\n")
    print(day, len(rows), dict(summary), flush=True)
    return rows


def daily(day, mode="replay", codes=None, root=ARCHIVE, out=OUT):
    products = pool(day, outputs=out)
    journal = root / day / "errors.json"
    errors = json.loads(journal.read_text()) if journal.exists() else {}
    if mode != "replay":
        selected = set(codes or products)
        if selected - products.keys():
            raise ValueError("补抓代码必须属于当日纳入表")
        retry = {
            k
            for k in selected
            if k in errors or evaluate(day, products[k], root, {})["状态"] in (INVALID, MISSING)
        }
        todo = selected if mode == "refresh" else retry
        failures = collect(day, sorted(todo), root, refresh=True) if todo else {}
        errors = {k: v for k, v in errors.items() if k not in todo} | failures
        journal.parent.mkdir(parents=True, exist_ok=True)
        tmp = journal.with_suffix(".tmp")
        tmp.write_text(json.dumps(errors, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(journal)
    return report(day, products, root, out, errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument(
        "--mode",
        choices=["replay", "fetch", "refresh"],
        default="replay",
        help="离线重放 / 补缺 / 重查更正",
    )
    parser.add_argument("--codes", nargs="+", help="限制联网范围，日表仍保留整个产品池")
    args = parser.parse_args()
    result = daily(args.day.isoformat(), args.mode, args.codes)
    if any(r["状态"] in (MISSING, INVALID) for r in result):
        raise SystemExit(2)
