"""离线核对既有回放和探测记录。不会联网或改写样本。"""
import argparse
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from universe import quote_ids


def read_rows(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def audit(folder):
    peak = json.loads((folder / "预采回放/peak.json").read_text())
    rows = peak["明细"]
    if peak["交易日"] != folder.name or len({r["ETF代码"] for r in rows}) != len(rows):
        raise ValueError("回放日期不符或 ETF 重复")
    keys = {r["跟踪指数代码"] for r in rows}
    mapped = {k for k in keys if quote_ids(k)[1]}
    trial = [r for r in rows if r["试算现差元"] is not None]
    probes = read_rows(folder / "替代源探测/探测明细.csv")
    review = read_rows(folder / "etfirst复核/双源比对.csv")
    gaps, same, values = [], 0, {}
    if len({(r["round"], r["code"]) for r in probes}) != len(probes):
        raise ValueError("同一轮存在重复代码")
    for r in probes:
        try:
            a, b = Decimal(r["sina_iopv"]), Decimal(r["qq_f78"])
            s = datetime.fromisoformat(r["sina_date"] + "T" + r["sina_time"])
            q = datetime.strptime(r["qq_time"], "%Y%m%d%H%M%S")
            if not all(v.is_finite() and v > 0 for v in (a, b)):
                continue
            if s.date() != q.date() or s.date().isoformat() != folder.name:
                continue
        except (ValueError, InvalidOperation):
            continue
        values.setdefault(r["code"], set()).add(a)
        gaps.append(abs((s - q).total_seconds()))
        same += a == b
    return {
        "池内ETF": len(rows), "指数": len(keys),
        "腾讯候选指数": len(mapped),
        "无腾讯候选指数关联ETF": sum(r["跟踪指数代码"] not in mapped for r in rows),
        "峰值有点位指数": len({r["跟踪指数代码"] for r in rows if r["指数最新"]}),
        "可试算ETF": len(trial), "可试算涉及指数": len({r["跟踪指数代码"] for r in trial}),
        "探测轮次": len({r["round"] for r in probes}), "探测记录": len(probes),
        "同日有效双源产品": len(values), "同日有效双源记录": len(gaps),
        "双源数值相同": same, "源时间相差不超过3秒": sum(g <= 3 for g in gaps),
        "源时间最大差秒": max(gaps, default=None),
        "新浪数值发生变化的产品": sum(len(v) > 1 for v in values.values()),
        "etfirst复核行数": len(review),
        "与回放时差不超过5秒": sum(r["time_comparable"] == "是" for r in review),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date().isoformat())
    day = parser.parse_args().day
    print(json.dumps(audit(Path(__file__).resolve().parent / "outputs" / day), ensure_ascii=False, indent=2))
