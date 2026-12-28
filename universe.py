"""M1 产品池。默认离线，日期指定交易所目录与样本快照的有效日。"""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from inputs import FILES, SOURCE, ROOT, MARKETS, TYPES, CROSS, load
from constituents import EVIDENCE
from venues import SSE, SZSE

DAY = "2026-12-25"
EXCLUDE = {"跨": "跨境", "债": "债券", "货": "货币", "商": "商品", "主": "主动"}
ACCEPT, DROP, CHECK = "纳入", "剔除", "待核验"
DETAIL = "ETF代码 ETF名称 处理 原因 跟踪指数代码 跟踪指数名称 类型 初筛结果 市场分布 异常样本 目录分类 基金全称 关系表名称 名称提示 主表行 关系表行 生效日 核验日 指数来源 交易所来源 补充核验 补充来源".split()
INDEX = "指数代码 指数名称 关联数 纳入数 剔除数 待核验数 指数样本数 市场分布 样本日 样本表名称 东财候选代码 腾讯候选代码 国证原始代码 映射验证 关联ETF 样本来源".split()


def combine(rows, field):
    return " | ".join(dict.fromkeys(str(x[field]) for x in rows))


def prefilt(r):
    if r["B"] not in TYPES:
        return "类型剔除" if r["B"] in EXCLUDE else "类型不明"
    if "增强" in r["C"]:
        return "增强剔除"
    return "疑似跨市场" if CROSS.search(r["U"]) else "初筛候选"


def distribution(e):
    return " / ".join(f"{k} {v}" for k, v in e.get("counts", {}).items())


def judge(row, main, links, e, valid_names):
    if len(main) > 1:
        return CHECK, "主表代码重复"
    if not links:
        return CHECK, "缺少指数关系记录"
    if len(links) > 1:
        return CHECK, "关系表代码重复或一对多"
    r = links[0]
    exchange = MARKETS.get(r["X"])
    if not exchange or r["suffix"] != exchange or main[0]["suffix"] not in ("", exchange):
        return CHECK, "上市地与代码冲突或缺失"
    t = r["B"]
    if t in EXCLUDE:
        return DROP, EXCLUDE[t] + " ETF"
    names = " ".join([row["基金全称"], r["C"], row["ETF名称"]])
    if "退市" in names:
        return DROP, "已退市"
    if re.search("增强|指增", names):
        return DROP, "指数增强 ETF"
    if "主动" in names:
        return DROP, "主动 ETF"
    if t not in TYPES:
        return CHECK, "类型不明"
    if not r["C"] or not row["ETF名称"]:
        return CHECK, "产品名称缺失"
    if not re.fullmatch("[A-Za-z0-9]+[.][A-Z]+", r["T"]) or not r["U"]:
        return CHECK, "指数代码或名称异常"
    if not valid_names:
        return CHECK, "同一指数代码对应多个名称"
    if row["补充核验"].startswith("PCF 含港股"):
        return DROP, "当日 PCF 含港股"
    if row["目录分类"] == "08":
        return DROP, "沪市跨市场分类含港股"
    if "沪深港" in r["U"] or "沪港深" in r["U"]:
        return DROP, "指数范围含港股"
    counts = e.get("counts", {})
    other = set(counts) - {"沪A", "深A", "待识别", "存托凭证", "疑似港股"}
    if other:
        return DROP, "指数样本含" + "、".join(sorted(other))
    if "疑似港股" in counts or CROSS.search(r["U"]):
        return CHECK, "疑似跨市场，需核实指数范围"
    if exchange == "SZ" and row["目录分类"] != "深市清单":
        return CHECK, "交易所当日目录未匹配"
    if not row["目录分类"]:
        return CHECK, "交易所当日目录未匹配"
    if row["名称提示"] == "简称不一致":
        return CHECK, "两表简称不一致"
    if not counts or any(v <= 0 for v in counts.values()):
        return CHECK, "缺少同日指数样本"
    if "待识别" in counts:
        return CHECK, "存在未识别的样本"
    if "存托凭证" in counts:
        return CHECK, "含境内存托凭证，暂不入池"
    # 国证样本表不含指数名称。中证表只接受相同名称或已见过的简称前缀差异。
    if e["name"]:
        official = e["name"].replace(" ", "")
        if r["U"].replace(" ", "") not in {
            prefix + official for prefix in ("", "中证", "沪深", "中证全指")
        }:
            return CHECK, "指数名称需核对"
    if exchange == "SH" and row["目录分类"] not in {"01", "03", "09", "31"}:
        return CHECK, "沪市分类待核对"
    return ACCEPT, "通过当日目录及沪深 A 股样本筛选"


def classify(main, links, evidence, venues, day, checked, reviews=None):
    names = defaultdict(set)
    for code in main:
        for r in links.get(code, []):
            names[r["T"]].add(r["U"])
    result = []
    for code, items in sorted(main.items()):
        rel = links.get(code, [])
        primary = combine(items, "B")
        alias = combine(rel, "C")
        symbol = combine(rel, "suffix") if len(rel) == 1 else ""
        key = code + "." + symbol if symbol in {"SH", "SZ"} else code
        idx = combine(rel, "T")
        e = evidence.get(idx, {})
        if e and e["date"] != day:
            raise ValueError("跨日样本 " + idx)
        category, title = venues.get(key, ("", ""))
        hint = (
            ""
            if alias == primary
            else ("除权除息标记" if re.sub("^(XD|XR|DR)", "", primary) == alias else "简称不一致")
        )
        review = (reviews or {}).get(key, {})
        note = ""
        if review:
            if review["index"] != idx:
                raise ValueError("补充核验的指数代码发生变化 " + key)
            if review.get("hk_components", 0) > 0:
                note = f"PCF 含港股 {review['hk_components']} 项"
            elif review.get("old") == alias and review.get("new") == primary:
                note = review["reason"]
                hint = "更名已核实"
        row = dict(
            zip(
                DETAIL,
                [
                    key,
                    primary,
                    "",
                    "",
                    idx,
                    combine(rel, "U"),
                    combine(rel, "B"),
                    prefilt(rel[0]) if len(rel) == 1 else "关联异常",
                    distribution(e),
                    ",".join(e.get("examples", [])),
                    category,
                    title,
                    alias,
                    hint,
                    combine(items, "line"),
                    combine(rel, "line"),
                    day,
                    checked,
                    e.get("url", ""),
                    {"SH": SSE, "SZ": SZSE}.get(symbol, ""),
                    note,
                    review.get("url", ""),
                ],
                strict=True,
            )
        )
        row["处理"], row["原因"] = judge(row, items, rel, e, len(names[idx]) == 1)
        result.append(row)
    return result


def quote_ids(key):
    code, _, suffix = key.partition(".")
    em = {"SZ": "0.", "SH": "1.", "CSI": "2."}.get(suffix)
    if suffix == "CNI" and re.fullmatch(r"9[78]\d{4}", code):
        em = "0."
    qq = {"SZ": "sz", "SH": "sh"}.get(suffix)
    return (em + code.upper() if em else "", qq + code if qq else "")


def indices(result, evidence):
    groups = defaultdict(list)
    for r in result:
        if r["初筛结果"] in ("初筛候选", "疑似跨市场") and r["跟踪指数代码"]:
            groups[r["跟踪指数代码"]].append(r)
    data = []
    for key, rows in sorted(groups.items()):
        counts = Counter(x["处理"] for x in rows)
        e = evidence.get(key, {})
        em, qq = quote_ids(key)
        data.append(
            dict(
                zip(
                    INDEX,
                    [
                        key,
                        combine(rows, "跟踪指数名称"),
                        len(rows),
                        counts[ACCEPT],
                        counts[DROP],
                        counts[CHECK],
                        sum(e["counts"].values()) if e else "",
                        distribution(e),
                        e.get("date", ""),
                        e.get("name", ""),
                        em,
                        qq,
                        key.split(".")[0] if key.endswith(".CNI") else "",
                        "待实测" if em else "待映射",
                        combine(rows, "ETF代码"),
                        e.get("url", ""),
                    ],
                    strict=True,
                )
            )
        )
    return data


def export(path, fields, items):
    # Excel 打开 CSV 时不允许外部单元格被解释为公式。
    def safe(v):
        if isinstance(v, str) and re.fullmatch(r"-[0-9]+(?:\.[0-9]+)?", v):
            return v
        return "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v

    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields)
        w.writerows([safe(x[k]) for k in fields] for x in items)


def run(day=DAY, directory=SOURCE, output=None, evidence=EVIDENCE):
    checked = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    main, links = load(directory)
    files = [evidence / f"{day}{suffix}.json" for suffix in ("", "-SH", "-SZ")]
    samples, sh, sz = [json.loads(p.read_text()) for p in files]
    review_file = evidence / f"{day}-reviews.json"
    reviews = {}
    if review_file.exists():
        reviews = json.loads(review_file.read_text())
        files.append(review_file)
    detail = classify(main, links, samples, sh | sz, day, checked, reviews)
    idx = indices(detail, samples)
    output = output or ROOT / "outputs" / day
    output.mkdir(parents=True, exist_ok=True)
    stats = Counter(x["处理"] for x in detail)
    pre = Counter(x["初筛结果"] for x in detail)
    reasons = Counter((x["处理"], x["原因"]) for x in detail)
    eligible = [x for x in idx if x["纳入数"]]
    if len(detail) != len(main) or sum(x["纳入数"] for x in idx) != stats[ACCEPT]:
        raise ValueError("产品与指数数量未对平")
    export(output / "全部判定.csv", DETAIL, detail)
    for status in (ACCEPT, DROP, CHECK):
        export(output / (status + ".csv"), DETAIL, [r for r in detail if r["处理"] == status])
    export(output / "指数映射.csv", INDEX, idx)
    selected = indices([x for x in detail if x["处理"] == ACCEPT], samples)
    export(output / "纳入指数.csv", INDEX, selected)
    extra = [r for c in sorted(links.keys() - main.keys()) for r in links[c]]
    cols = ["ETF代码", "类型", "ETF名称", "跟踪指数代码", "跟踪指数名称", "上市地", "关系表行"]
    export(
        output / "仅关系表.csv",
        cols,
        [dict(zip(cols, [r[k] for k in ("A", "B", "C", "T", "U", "X", "line")])) for r in extra],
    )
    summary = {
        "生效日": day,
        "核验日": checked,
        "主表去重": len(main),
        "关系表去重": len(links),
        "仅关系表": len(extra),
        "初筛": dict(pre),
        "判定": dict(stats),
        "指数数": len(idx),
        "有样本指数": sum(bool(x["指数样本数"]) for x in idx),
        "纳入指数": len(eligible),
        "纳入按市场": dict(Counter(x["ETF代码"][-2:] for x in detail if x["处理"] == ACCEPT)),
        "无东财候选代码": [x["指数代码"] for x in selected if not x["东财候选代码"]],
        "文件摘要": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [directory / f for f in FILES] + files
        },
    }
    (output / "核验.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    lines = [
        f"# ETF 产品池核验 · {day}",
        "",
        f"**{len(detail):,} 只**列表产品中，[纳入](纳入.csv) {stats[ACCEPT]:,} 只，涉及[跟踪指数](纳入指数.csv) {len(eligible)} 个。[剔除](剔除.csv) {stats[DROP]} 只，[待核验](待核验.csv) {stats[CHECK]} 只。",
        "",
        "纳入仅代表该日产品池通过目录和成份股检查。PCF 详情、指数映射和行情时效仍须在计算前验证。待核验产品不上榜。",
        "",
        f"两表按代码匹配 {len(main.keys()&links.keys())} 只，另有 {len(extra)} 条[仅在关系表出现](仅关系表.csv)。[全部判定](全部判定.csv)保留两表行号、筛选原因、检查日期和来源。",
        "",
        f'初筛候选 {pre["初筛候选"]} 只，疑似跨市场 {pre["疑似跨市场"]} 只。[指数映射](指数映射.csv)覆盖这两组的 {len(idx)} 个指数，取得同日样本 {summary["有样本指数"]} 个。行情候选代码只供联调。',
        "",
        "| 处理 | 首个命中原因 | 只数 |",
        "|---|---|---:|",
    ]
    lines += [f"| {a} | {b} | {n} |" for (a, b), n in sorted(reasons.items())]
    lines += [
        "",
        "样本取自中证、国证官方文件。沪市目录包含基金全称和分类，深市目录仅核对当日清单存在性。仅根据样本判断当日市场范围，不能证明未来调样后仍然符合。",
        "",
        "详见[技术方案](../../TECH_SPEC.md)和[文件摘要](核验.json)。",
    ]
    (output / "产品池报告.md").write_text("\n".join(lines) + "\n")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--day", type=date.fromisoformat, default=date.fromisoformat(DAY))
    p.add_argument("--input", type=Path, default=SOURCE)
    p.add_argument("--output", type=Path)
    p.add_argument("--evidence", type=Path, default=EVIDENCE)
    a = p.parse_args()
    print(
        json.dumps(run(a.day.isoformat(), a.input, a.output, a.evidence), ensure_ascii=False, indent=2)
    )
