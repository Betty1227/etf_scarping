"""首趋E指（etfirst）IOPV 单只复核 / 双源比对（离线）。

用法：
    python3 etfirst_review.py --day 2026-12-28 --staged --limit 10
    python3 etfirst_review.py --day 2026-12-28 --staged --codes 510300,159915

前置：
    需先登录 etfirst CLI（会话存 ~/.cli_anything/etfapp/session.json）：
    `python3 ~/.workbuddy/skills/etfirst/scripts/cli.py auth login`

流程：
1. 读取当日预采回放峰值帧（outputs/<day>/预采回放/peak.json）或指定代码；
2. 从证据里取每只 ETF 的东财 f441（IOPV 候选值）与指数最新/昨收；
3. 逐只调用 etfirst getRealTimeData，取 `iopv` + 毫秒级 `time`；
4. 用同一公式 calculate() 复算“etfirst 口径”的现差，与 f441 口径比对；
5. 写出明细 CSV 与 Markdown 报告。

关键点：
- etfirst 逐只限流（实测 8 线程稳定、32 线程 429），本脚本用 8 线程 + 429 退避队列多轮重试；
- 回放 f441 是历史时点、etfirst 是当前实时，**两者时点不同**，差异混入时间漂移，
  不能当作口径差异；仅 time_comparable=是（时差≤5 秒）才可比；
- 另做 premDisRto 自洽验证（(close−iopv)/iopv 与接口提供值是否一致）。

本脚本只把 etfirst 作为离线复核/交叉验证工具，不改正式榜单，不写 main 流程。
"""

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pcf_fetch import OUT, TZ

SESSION_FILE = Path.home() / ".cli_anything" / "etfapp" / "session.json"
BASE_URL = "https://efai.southernfund.com:8088/proxy/ef-etfapp"
CLI_VERSION = "0.4.3"
SCALE = Decimal("10000")  # etfirst 价格/点位类整数为原始值放大 10000 倍
TIMEOUT = 20.0
# etfirst 逐只限流较严：实测 8 线程稳定，16-24 线程短暂可用，32 线程触发 HTTP 429。
THREADS = 8
SLEEP_BETWEEN = 0.08


def _load_session():
    """读取 etfirst CLI 登录后的会话（cookies/session token）。"""
    if not SESSION_FILE.exists():
        raise SystemExit(
            f"未找到 etfirst 会话文件 {SESSION_FILE}；请先运行 "
            "`python3 ~/.workbuddy/skills/etfirst/scripts/cli.py auth login`"
        )
    state = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    cookies = state.get("cookies") or {}
    token = cookies.get("SESSION") or cookies.get("session") or state.get("token")
    if not token:
        raise SystemExit("etfirst 会话文件缺少 session token，请重新 auth login")
    header = {
        "Accept": "application/json;charset=UTF-8",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
        "X-Client-Type": "cli",
        "X-Client-Version": CLI_VERSION,
        "session": str(token),
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    return header


def _post(headers, path, body):
    req = urllib.request.Request(
        BASE_URL.rstrip("/") + "/" + path.lstrip("/"),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RuntimeError("HTTP 429 限流") from exc
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连接失败：{exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001 - 网络与解析异常统一上报
        raise RuntimeError(str(exc)[:80]) from exc


def fetch_realtime(headers, code, *, attempts=2, backoff=2.0):
    """单只 ETF 实时行情。遇 429 指数退避重试，最终失败抛 RuntimeError。"""
    last = None
    for i in range(attempts):
        try:
            payload = _post(headers, "/retail/product/getRealTimeData", {"productCode": code, "type": "2"})
            if payload.get("code") not in ("00000", "0000", "000000"):
                raise RuntimeError(payload.get("message") or f"code={payload.get('code')}")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise RuntimeError("无数据")
            return data
        except RuntimeError as exc:
            last = exc
            if "429" in str(exc) and i < attempts - 1:
                time.sleep(backoff * (i + 1))
                continue
            break
    raise last if last else RuntimeError("无数据")


def to_meta(row):
    """从等值原始值还原：iopv/close/preClose 除以 10000。"""
    def scaled(v):
        if v in (None, "", "-"):
            return None
        try:
            return Decimal(str(v)) / SCALE
        except InvalidOperation:
            return None

    return {
        "iopv": scaled(row.get("iopv")),
        "close": scaled(row.get("closePrice")),
        "preClose": scaled(row.get("preClosePrice")),
        "premDisRto": row.get("premDisRto"),
        "tradingDay": row.get("tradingDay"),
        "time": row.get("time"),
    }


def read_peak(day, staged):
    folder = OUT / day / ("预采回放" if staged else "行情回放")
    peak = json.loads((folder / "peak.json").read_text(encoding="utf-8"))
    rows = [r for r in peak["明细"] if r.get("试算现差元") is not None]
    return peak, rows


def pick_rows(rows, codes, limit):
    if codes:
        wanted = {c if "." in c else c for c in codes}
        keep = []
        for r in rows:
            if r["ETF代码"] in wanted or r["ETF代码"][:6] in wanted:
                keep.append(r)
        return keep
    if limit:
        return rows[:limit]
    return rows


def compare(row, meta, calc):
    """对一只 ETF 做双源比对，返回结构化结果。"""
    f441 = row.get("IOPV候选值")
    et_iopv = meta.get("iopv")
    result = dict(row)
    result["etf_code"] = row["ETF代码"]
    result["etfirst_iopv"] = str(et_iopv) if et_iopv is not None else None
    result["etfirst_time"] = f"{meta.get('tradingDay') or ''} {meta.get('time') or ''}".strip()
    result["etfirst_close"] = str(meta["close"]) if meta.get("close") is not None else None
    result["etfirst_preclose"] = str(meta["preClose"]) if meta.get("preClose") is not None else None
    result["etfirst_prem"] = meta.get("premDisRto")

    # f441 vs etfirst 差异（元/份）
    diff = None
    pct = None
    if f441 not in (None, "", "-") and et_iopv is not None:
        try:
            diff = Decimal(str(f441)) - et_iopv
            if et_iopv:
                pct = (diff / et_iopv * 100).quantize(Decimal("0.0001"))
        except InvalidOperation:
            diff = None

    # 两源现差：不改指数/昨净/申赎单位，只换 IOPV
    def cash(iopv_value):
        try:
            return calc(row["指数最新"], row["指数昨收"], row["昨日单位净值"], iopv_value, row["最小申赎单位"])
        except (ValueError, InvalidOperation):
            return (None, None)

    rate_f441, cash_f441 = cash(f441)
    rate_et, cash_et = cash(str(et_iopv)) if et_iopv is not None else (None, None)

    result["f441"] = str(f441) if f441 not in (None, "", "-") else None
    result["diff_f441_minus_et"] = None if diff is None else str(diff)
    result["diff_pct"] = None if pct is None else str(pct)
    result["cash_f441"] = row.get("试算现差元")
    result["cash_etfirst"] = cash_et
    result["rate_etfirst"] = rate_et
    # 现差差：以 f441 为准 - etfirst 为准
    if cash_f441 is not None and cash_et is not None:
        try:
            result["cash_delta"] = str((Decimal(str(cash_f441)) - Decimal(str(cash_et))))
        except InvalidOperation:
            result["cash_delta"] = None
    else:
        result["cash_delta"] = None
    # 时间可比性：etfirst 时间是 HHmmssSSS（毫秒），回放 ETF行情时间来自东财 f124（秒级）
    # 两者不同时点则数值差异混入时间漂移，不能当作口径差异。
    et_dt = _parse_etfirst_time(meta.get("tradingDay"), meta.get("time"))
    rec_dt = row.get("ETF行情时间")
    result["etfirst_dt"] = et_dt.isoformat() if et_dt else None
    gap = None
    if et_dt and rec_dt:
        try:
            from datetime import datetime as _dt
            rdt = _dt.fromisoformat(rec_dt)
            if rdt.tzinfo is None:
                rdt = rdt.replace(tzinfo=TZ)
            gap = abs((et_dt - rdt).total_seconds())
        except ValueError:
            gap = None
    result["time_gap_sec"] = None if gap is None else round(gap, 3)
    result["time_comparable"] = "是" if gap is not None and gap <= 5 else ("否" if gap is not None else "未知")
    # 自洽性：etfirst 自身 premDisRto 应等于 (close-iopv)/iopv*100
    result["prem_calc"] = None
    result["prem_selfcheck"] = None
    if meta.get("close") is not None and et_iopv is not None and meta.get("premDisRto") not in (None, "", "-"):
        try:
            pc = (meta["close"] - et_iopv) / et_iopv * 100
            result["prem_calc"] = str(pc.quantize(Decimal("0.0001")))
            result["prem_selfcheck"] = "通过" if abs(pc - Decimal(str(meta["premDisRto"]))) <= Decimal("0.01") else "不符"
        except (InvalidOperation, AttributeError):
            pass
    return result


def _parse_etfirst_time(trading_day, hms):
    """etfirst 的 tradingDay=yyyyMMdd, time=HHmmssSSS → 带时区 datetime。"""
    from datetime import datetime

    if not trading_day or not hms:
        return None
    s = str(hms).zfill(9)
    try:
        return datetime.strptime(f"{trading_day}{s[:6]}", "%Y%m%d%H%M%S").replace(tzinfo=TZ)
    except ValueError:
        return None


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


OUT_FIELDS = [
    "etf_code", "ETF名称", "跟踪指数代码", "跟踪指数名称",
    "昨日单位净值", "最小申赎单位", "指数最新", "指数昨收",
    "指数行情时间", "ETF行情时间", "etfirst_dt", "time_gap_sec", "time_comparable",
    "f441", "etfirst_iopv", "etfirst_close", "etfirst_preclose",
    "etfirst_prem", "prem_calc", "prem_selfcheck", "diff_f441_minus_et", "diff_pct",
    "cash_f441", "cash_etfirst", "cash_delta", "rate_etfirst",
    "错误",
]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", required=True)
    ap.add_argument("--staged", action="store_true", help="读预采回放目录（否则读行情回放）")
    ap.add_argument("--codes", help="逗号分隔的 ETF 代码（510300 或 510300.SH）")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 只（默认全量已试算）")
    ap.add_argument("--threads", type=int, default=THREADS)
    ap.add_argument("--results", help="输出目录（默认 outputs/<day>/etfirst复核）")
    args = ap.parse_args(argv)

    from quotes import calculate

    peak, rows = read_peak(args.day, args.staged)
    codes = [c.strip() for c in args.codes.split(",")] if args.codes else None
    rows = pick_rows(rows, codes, args.limit)
    if not rows:
        raise SystemExit("没有可复核的已试算记录（先跑 market.py replay 生成 peak.json）")

    headers = _load_session()

    from concurrent.futures import ThreadPoolExecutor

    def work(row):
        code = row["ETF代码"][:6]
        try:
            raw = fetch_realtime(headers, code)
            meta = to_meta(raw)
            return compare(row, meta, calculate), None
        except Exception as exc:  # noqa: BLE001
            r = dict(row)
            r["etf_code"] = row["ETF代码"]
            r["etfirst_iopv"] = None
            r["etfirst_time"] = None
            r["错误"] = str(exc)[:80]
            return r, str(exc)

    # 429 限流处理：首轮并行抓，失败的进队列，等待额度恢复后多轮重试。
    results = [None] * len(rows)
    pending = list(range(len(rows)))
    errors = []
    rounds = 0
    while pending and rounds < 6:
        rounds += 1
        if rounds > 1:
            wait = 20 * (rounds - 1)
            print(f"  第 {rounds} 轮：{len(pending)} 只待重试，等待 {wait}s 恢复额度…", flush=True)
            time.sleep(wait)
        todo = pending
        pending = []
        with ThreadPoolExecutor(args.threads) as pool:
            for idx, (res, err) in zip(todo, pool.map(lambda i: work(rows[i]), todo)):
                results[idx] = res
                if err:
                    if "429" in err:
                        pending.append(idx)
                    else:
                        errors.append(err)
        done = sum(1 for r in results if r and r.get("etfirst_iopv"))
        print(f"  round {rounds}: done={done}/{len(rows)} pending={len(pending)}", flush=True)
        for i in range(len(todo)):
            time.sleep(SLEEP_BETWEEN)

    # 最终仍有 429 的记入 errors
    for idx in pending:
        if results[idx] and results[idx].get("etfirst_iopv") is None:
            results[idx]["错误"] = "HTTP 429 限流（重试耗尽）"
            errors.append("HTTP 429 限流")
    errors = list(errors)

    out_dir = Path(args.results) if args.results else (OUT / args.day / "etfirst复核")
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "双源比对.csv"
    write_csv(csv_path, results, OUT_FIELDS)

    # 汇总
    ok = [r for r in results if r.get("etfirst_iopv")]
    both = [r for r in ok if r.get("f441")]
    comp = [r for r in both if r.get("time_comparable") == "是"]
    diffs = [Decimal(r["diff_f441_minus_et"]) for r in both if r.get("diff_f441_minus_et") not in (None, "")]
    same = sum(1 for d in diffs if d == 0)
    cdiffs = [Decimal(r["diff_f441_minus_et"]) for r in comp if r.get("diff_f441_minus_et") not in (None, "")]
    csame = sum(1 for d in cdiffs if d == 0)
    pcts = [Decimal(r["diff_pct"]) for r in both if r.get("diff_pct") not in (None, "")]
    deltas = [Decimal(r["cash_delta"]) for r in both if r.get("cash_delta") not in (None, "")]
    gaps = [r["time_gap_sec"] for r in both if r.get("time_gap_sec") is not None]
    errc = Counter(errors)

    report_path = out_dir / "复核报告.md"
    lines = [
        f"# etfirst 单只复核 / 双源比对 · {args.day}",
        "",
        f"数据来自 `etfirst`（首趋E指）`getRealTimeData`，与回放峰值帧的东财 f441 比对。离线复核，不进入正式榜单。",
        "",
        "| 指标 | 结果 |",
        "|---|---:|",
        f"| 复核 ETF 数 | {len(results)} |",
        f"| 取到 etfirst IOPV | {len(ok)} |",
        f"| 可与 f441 比对 | {len(both)} |",
        f"| 其中时间可比（|时差|≤5秒） | {len(comp)} |",
        f"| 可比样本中 f441 与 etfirst 一致（差=0） | {csame} / {len(comp)} |",
        f"| 全量中 f441 与 etfirst 一致（差=0） | {same} / {len(both)} |",
        f"| 取数失败 | {len(results) - len(ok)} |",
        f"| premDisRto 自洽（(close−iopv)/iopv 与提供值一致） | {sum(1 for r in ok if r.get('prem_selfcheck')=='通过')} / {len(ok)} |",
        "",
    ]
    if gaps:
        lines += [
            f"**时间差（etfirst 时刻与回放 ETF行情时间，秒）**：最小 {min(gaps)}，最大 {max(gaps)}，"
            f"中位数 {sorted(gaps)[len(gaps)//2]}",
            "",
        ]
    if diffs:
        lines += [
            "**IOPV 差异（f441 − etfirst，元/份）**",
            "",
            f"- 最小 {min(diffs)}，最大 {max(diffs)}，"
            f"中位数 {sorted(diffs)[len(diffs)//2]}，"
            f"非零个数 {sum(1 for d in diffs if d != 0)}",
            "",
        ]
    if cdiffs:
        lines += [
            "**仅时间可比样本的 IOPV 差异（f441 − etfirst，元/份）**",
            "",
            f"- 最小 {min(cdiffs)}，最大 {max(cdiffs)}，"
            f"中位数 {sorted(cdiffs)[len(cdiffs)//2]}，"
            f"非零个数 {sum(1 for d in cdiffs if d != 0)}",
            "",
        ]
    if pcts:
        lines += [f"**差异百分比（相对 etfirst）**：最大绝对值 {max(abs(x) for x in pcts)}%", ""]
    if deltas:
        lines += [
            "**现差差异（f441 口径 − etfirst 口径，元/篮子）**",
            "",
            f"- 最小 {min(deltas)}，最大 {max(deltas)}，非零个数 {sum(1 for d in deltas if d != 0)}",
            "",
        ]
    if errc:
        lines += ["**取数失败原因**", ""] + [f"- {k}：{v}" for k, v in errc.items()] + [""]
    lines += [
        "## 说明",
        "",
        "- 公式：`现差 = (指数最新/指数昨收 × 昨日单位净值 − IOPV) × 最小申赎单位`，与 `quotes.calculate` 一致。",
        "- IOPV 为 etfirst 原始 `iopv` 字段 ÷10000 还原；`time` 为其 `tradingDay`+`HHmmssSSS`。",
        "- 回放峰值帧来自 09:45 前后采集，etfirst 为本次复核时点的实时值，**两者时点不同，"
        "IOPV 差异混入时间漂移，不能当作口径差异**。仅 `time_comparable=是`（时差≤5秒）的样本可比。",
        "- 本报告只验证 IOPV 数值与时间字段可用性，未核验其与交易所官方发布口径的一致性；未改变 `market_feed.py` 或正式榜单。",
        f"- 明细见 `{csv_path.name}`。",
    ]
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("写出:", csv_path)
    print("写出:", report_path)
    print("\n".join(lines[:30]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
