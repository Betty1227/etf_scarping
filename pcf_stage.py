"""盘前只归档清单，不将跨日样本或未核准产品写入 pcf_ready。"""

import argparse
from datetime import date
import json
from constituents import EVIDENCE
from pcf import evaluate, FIELDS, OK
from pcf_fetch import OUT, ARCHIVE, pool, collect, previous
from universe import export


def watchlist(day):
    # 历史池仅为下载线索，仍须核对当日两市目录。
    previous(day)
    paths = sorted(
        p
        for p in OUT.glob("????-??-??/核验.json")
        if p.parent.name < day and json.loads(p.read_text())["判定"].get("纳入", 0) > 0
    )
    if not paths:
        raise ValueError("尚无已核验产品池，需先完成 M1")
    baseline = paths[-1].parent.name
    products = pool(baseline)
    current = {}
    for venue in ("SH", "SZ"):
        current.update(json.loads((EVIDENCE / f"{day}-{venue}.json").read_text()))
    return baseline, products, current


def stage(day, online=False, refresh=False):
    baseline, products, venues = watchlist(day)
    keys = sorted(products.keys() & venues.keys())
    target = OUT / day / "预采"
    target.mkdir(parents=True, exist_ok=True)
    log = target / "下载异常.json"
    errors = json.loads(log.read_text()) if log.exists() else {}
    if online:
        print(day, "预采范围", len(keys), "来源池", baseline, flush=True)
        todo = [
            k
            for k in keys
            if refresh
            or k in errors
            or evaluate(day, products[k], ARCHIVE, {})["状态"] in ("无效", "缺失")
        ]
        errors = collect(day, todo, refresh=True) if todo else {}
        log.write_text(json.dumps(errors, ensure_ascii=False, indent=2) + "\n")
    rows = []
    for key, p in products.items():
        row = evaluate(day, p, ARCHIVE, errors)
        row["名单基准日"] = baseline
        row["当日目录"] = "匹配" if key in venues else "未匹配"
        row["正式计算"] = "禁止，须通过同日 M1 与 M2"
        if row["状态"] == OK:
            row["状态"] = "仅预采"
        rows.append(row)
    fields = ["名单基准日", "当日目录", "正式计算"] + FIELDS
    export(target / "清单预采.csv", fields, rows)
    missing = [
        r
        for r in rows
        if r["ETF代码"] in errors
        or not r["SHA256"]
        or r["当日目录"] == "未匹配"
        or r["状态"] == "无效"
    ]
    export(target / "需补抓.csv", fields, missing)
    changes = [r for r in rows if r["单位变更"] == "是" or "分红" in r["原因"]]
    export(target / "单位变更及分红.csv", fields, changes)
    counts = {
        m: sum(r["ETF代码"].endswith(m) and bool(r["SHA256"]) for r in rows) for m in ("SH", "SZ")
    }
    summary = [
        f"# {day} 申赎清单预采",
        "",
        f"下载线索来自 {baseline} 的 {len(products)} 只纳入产品。与 {day} 两市目录匹配 {len(keys)} 只。净值日应为 {previous(day)}。",
        "",
        f"已归档沪市 {counts['SH']} 份、深市 {counts['SZ']} 份。[需要补抓](需补抓.csv)或目录异常 {len(missing)} 只。",
        "",
        f"发现[单位变更或分红](单位变更及分红.csv) {len(changes)} 只。上一交易日份数只用于校验昨日篮子总净值。",
        "",
        "查看[清单预采](清单预采.csv)。该表只用于核对当日清单，保留历史指数映射供排查。正式计算仅使用同日产品池核准后的计算输入。",
    ]
    (target / "预采报告.md").write_text("\n".join(summary) + "\n")
    print(day, "预采记录", len(rows), "缺失或无效", len(missing), flush=True)
    return rows


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day", type=date.fromisoformat)
    p.add_argument("--fetch", action="store_true")
    args = p.parse_args()
    stage(args.day.isoformat(), args.fetch)
