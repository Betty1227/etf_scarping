"""仅对两次指定的单轮盘后采样做覆盖核对。"""

from decimal import Decimal
from collections import Counter
from datetime import datetime
import argparse
from pathlib import Path
from quotes import Engine, readcsv, calculate, number, period, TZ
from universe import export


def read_run(folder, day):
    data = {}
    for r in readcsv(folder / "探测明细.csv"):
        key = r["源"], r["代码"]
        t = datetime.fromisoformat(r["接收"]).astimezone(TZ)
        if key in data or r["轮"] != "0" or t.date().isoformat() != day or period(t) != "收盘":
            raise ValueError("需要同日单轮盘后记录")
        data[key] = r
    return {k: r for k, r in data.items() if r["状态"] == "候选通过"}


def review(day, idx, etf):
    e = Engine(day, True)
    a, b = read_run(idx, day), read_run(etf, day)
    rows = []
    for k, p in e.products.items():
        code = p["跟踪指数代码"]
        i = a.get(("qq", code))
        alt = a.get(("sina", code))
        s, q = b.get(("sina", k)), b.get(("qq", k))
        errs = [p["隔离"]] if p["隔离"] else []
        if not i:
            errs.append("缺腾讯指数候选")
        if (
            i
            and alt
            and any(abs(number(i[f]) - number(alt[f])) > Decimal("0.01") for f in ("数值", "昨收"))
        ):
            errs.append("两源指数差超过0.01点")
        if not s or not q or number(s["数值"]) != number(q["数值"]):
            errs.append("ETF双源缺失或不一致")
        r = p["清单"]
        cash = None
        if not errs:
            cash = calculate(i["数值"], i["昨收"], r["昨日单位净值"], s["数值"], r["最小申赎单位"])[1]
        rows.append(
            dict(
                代码=k,
                名称=p["ETF名称"],
                指数=code,
                腾讯点位=(i or {}).get("数值"),
                腾讯昨收=(i or {}).get("昨收"),
                指数时间=(i or {}).get("行情时间"),
                新浪候选=(s or {}).get("数值"),
                新浪时间=(s or {}).get("行情时间"),
                昨日单位净值=r.get("昨日单位净值"),
                申赎单位=r.get("最小申赎单位"),
                盘后算术复核元=cash,
                状态="；".join(errs) or "仅盘后算术复核",
            )
        )
    export(etf / "盘后复核.csv", list(rows[0]), rows)
    print(Counter(r["状态"] for r in rows))
    print("涉及指数", len({r["指数"] for r in rows if r["盘后算术复核元"] is not None}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("index_dir", type=Path)
    parser.add_argument("etf_dir", type=Path)
    args = parser.parse_args()
    review(args.day, args.index_dir, args.etf_dir)
