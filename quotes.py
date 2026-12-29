"""ETF 预期现差。公开源只能试算，不产生正式排名。"""

from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
import re
import sqlite3

from pcf_fetch import OUT, TZ, pool, previous, trading
from universe import quote_ids

VERSION = "0.4"
MAX_AGE, MAX_SKEW = 10, 5  # 临时诊断阈值，单位秒
TRIAL = "试算·IOPV时效未核实"


def number(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("非数字") from None
    if not n.is_finite() or n <= 0:
        raise ValueError("非正数或非有限数字")
    return n


def calculate(last, prev, nav, iopv, unit):
    last, prev, nav, iopv, unit = map(number, (last, prev, nav, iopv, unit))
    if unit != unit.to_integral_value():
        raise ValueError("申赎单位非整数")
    with localcontext() as ctx:
        ctx.prec = 50
        ratio = last / prev
        cash = ((last * nav - prev * iopv) * unit / prev).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return str(ratio - 1), format(cash.copy_abs() if not cash else cash, "f")


def period(now):
    now = now.astimezone(TZ)
    if not trading(now.date()):
        return "非交易日"
    t = now.time()
    if t < time(9, 30):
        return "开盘等待"
    if t < time(11, 30):
        return "上午"
    if t < time(13):
        return "午休"
    if t < time(15):
        return "下午"
    return "收盘"


def readcsv(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def unique(rows, field):
    result = {r[field]: r for r in rows}
    if len(result) != len(rows):
        raise ValueError("重复映射 " + field)
    return result


def load_inputs(day, staged):
    navday = previous(day)
    if staged:
        records = readcsv(OUT / day / "预采/清单预采.csv")
        (baseline,) = {r["名单基准日"] for r in records}
        if baseline >= day:
            raise ValueError("预采名单日期不符")
    else:
        baseline = day
    products = pool(baseline)
    indices = unique(readcsv(OUT / baseline / "纳入指数.csv"), "指数代码")
    if not staged:
        with closing(sqlite3.connect((OUT / "pcf.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            records = [
                json.loads(row[0])
                for row in db.execute("SELECT detail FROM pcf_ready WHERE day=?", (day,))
            ]
    pcf = unique(records, "ETF代码")
    if pcf.keys() - products.keys():
        raise ValueError("清单超出产品池")
    for k, p in products.items():
        row = pcf.get(k, {})
        p["清单"] = row
        p["隔离"] = pcf_issue(row, p, day, navday, staged)
    return baseline, products, indices


def pcf_issue(row, p, day, navday, staged):
    if not row:
        return "缺少当日合格清单"
    if row["交易日"] != day:
        return "清单错日"
    if staged and row["当日目录"] != "匹配":
        return "目录不匹配"
    if row["状态"] != ("仅预采" if staged else "通过"):
        return row["原因"] or row["状态"] or "清单异常"
    if row["净值日"] != navday:
        return "净值错日"
    if row["跟踪指数代码"] != p["跟踪指数代码"]:
        return "清单映射不符"
    if row["发布IOPV"] != "是":
        return "未确认发布IOPV"
    try:
        number(row["昨日单位净值"])
        n = number(row["最小申赎单位"])
        if n != n.to_integral_value():
            return "申赎单位非整数"
    except ValueError:
        return "清单数值无效"
    return ""


def canonical(name):
    return re.sub(r"\s+|\(CNI\)", "", str(name).upper())


@dataclass(frozen=True)
class Quote:
    provider: str
    symbol: str
    name: str
    at: datetime
    received: datetime
    price: str
    prev: str
    iopv: str


def decode(provider, r, received):
    if provider == "qq":
        symbol = r["symbol"]
        if symbol[2:] != r["code"] or not re.fullmatch(r"\d{14}", r["stamp"]):
            raise ValueError()
        at = datetime.strptime(r["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=TZ)
        return Quote(provider, symbol, r["name"], at, received, r["last"], r["prev"], "")
    at = datetime.fromtimestamp(int(r["f124"]), TZ)
    if at.strftime("%Y%m%d") != str(r["f297"]):
        raise ValueError()
    return Quote(
        provider,
        str(r["f13"]) + "." + r["f12"],
        r["f14"],
        at,
        received,
        str(r.get("f2", "")),
        str(r.get("f18", "")),
        str(r.get("f441", "")),
    )


class Engine:
    def __init__(self, day, staged):
        self.day, self.staged = day, staged
        self.baseline, self.products, self.indices = load_inputs(day, staged)
        self.mapping = {}
        self.cache = {}
        self.issues = {}
        self.rejected = Counter()
        for key in [*self.products, *self.indices]:
            for provider, symbol in zip(("em", "qq"), quote_ids(key)):
                if not symbol or provider == "qq" and key in self.products:
                    continue
                if (provider, symbol) in self.mapping:
                    raise ValueError("行情标识重复 " + symbol)
                self.mapping[provider, symbol] = key

    def ingest(self, event):
        received = datetime.fromisoformat(event["received"])
        if received.tzinfo is None:
            raise ValueError("接收时间缺少时区")
        received = received.astimezone(TZ)
        provider = event["provider"]
        ids = set(event["ids"])
        if provider not in ("em", "qq") or len(ids) != len(event["ids"]):
            raise ValueError("行情批次标识异常")
        parsed = defaultdict(list)
        for row in event["values"]:
            try:
                q = decode(provider, row, received)
            except (ValueError, KeyError, TypeError, OverflowError, OSError):
                self.rejected["格式或时间异常"] += 1
                continue
            if q.symbol not in ids:
                self.rejected["超出请求"] += 1
                continue
            parsed[q.symbol].append(q)
        for symbol in ids:
            key = self.mapping.get((provider, symbol))
            if not key:
                continue
            addr = (key, provider)
            rows = parsed[symbol]
            if len(rows) != 1:
                self.issues[addr] = "重复返回" if rows else event.get("error", "未返回有效记录")
                if rows or not event.get("error"):
                    self.cache.pop(addr, None)
                continue
            q = rows[0]
            if (
                q.at.date().isoformat() != self.day
                or received.date() != q.at.date()
                or q.at > received
            ):
                self.issues[addr] = "错日或未来时间"
                self.rejected[self.issues[addr]] += 1
                continue
            old = self.cache.get(addr)
            if old and (q.at < old.at or received < old.received):
                self.rejected["乱序"] += 1
                continue
            self.cache[addr] = q
            self.issues.pop(addr, None)

    def inspect(self, key, provider, now):
        addr = key, provider
        q = self.cache.get(addr)
        if not q:
            return None, self.issues.get(
                addr, "未请求" if quote_ids(key)[provider == "qq"] else "无候选代码"
            )
        try:
            if key in self.indices:
                d = self.indices[key]
                if (
                    not isinstance(q.name, str)
                    or not q.name
                    or canonical(q.name)
                    not in (canonical(d["指数名称"]), canonical(d["样本表名称"]))
                ):
                    return q, "名称待核验"
                number(q.price)
                number(q.prev)
            else:
                if q.provider == "sina":
                    if not q.symbol.endswith("_iopv"):
                        return q, "非估值字段"
                elif not isinstance(q.name, str) or "ETF" not in q.name.upper():
                    return q, "非ETF名称"
                number(q.iopv)
        except ValueError:
            return q, "数值缺失或无效"
        if q.received > now:
            return q, "未到接收时间"
        if (
            q.at.date() != now.date()
            or period(now) != period(q.at)
            or (now - q.at).total_seconds() > MAX_AGE
        ):
            return q, "过期"
        return q, ""

    def index(self, key, now):
        options = [self.inspect(key, provider, now) for provider in ("em", "qq")]
        # 同一来源的昨收与最新点位成对使用；同秒优先东财。
        return max(options, key=lambda x: (not x[1], x[0] is not None, x[0].at if x[0] else now))

    def etf(self, key, now):
        return self.inspect(key, "em", now)

    def snapshot(self, now):
        now = now.astimezone(TZ)
        state = period(now)
        if self.day != now.date().isoformat():
            self.cache.clear()
            raise ValueError("交易日切换，须重新加载产品池和申赎清单")
        idx = {k: self.index(k, now) for k in self.indices}
        result = []
        for key, p in self.products.items():
            code = p["跟踪指数代码"]
            e, err = self.etf(key, now)
            i, ier = idx[code]
            r = p["清单"]
            reasons = []
            if state not in ("上午", "下午"):
                reasons.append(state)
            if p["隔离"]:
                reasons.append(p["隔离"])
            if err:
                reasons.append("ETF " + err)
            if ier:
                reasons.append("指数 " + ier)
            skew = abs((i.at - e.at).total_seconds()) if i and e else None
            if skew is not None and skew > MAX_SKEW:
                reasons.append("时差过大")
            rate = cash = None
            if not reasons:
                rate, cash = calculate(
                    i.price, i.prev, r["昨日单位净值"], e.iopv, r["最小申赎单位"]
                )
            result.append(
                dict(
                    ETF代码=key,
                    ETF名称=p["ETF名称"],
                    跟踪指数代码=code,
                    跟踪指数名称=p["跟踪指数名称"],
                    清单日期=r.get("交易日"),
                    净值日=r.get("净值日"),
                    昨日单位净值=r.get("昨日单位净值"),
                    最小申赎单位=r.get("最小申赎单位"),
                    清单版本=r.get("版本"),
                    清单摘要=r.get("SHA256"),
                    指数源=i.provider if i else None,
                    指数标识=i.symbol if i else None,
                    指数最新=i.price if i else None,
                    指数昨收=i.prev if i else None,
                    指数行情时间=i.at.isoformat() if i else None,
                    指数接收时间=i.received.isoformat() if i else None,
                    ETF行情时间=e.at.isoformat() if e else None,
                    ETF接收时间=e.received.isoformat() if e else None,
                    估值源=e.provider if e else None,
                    估值标识=e.symbol if e else None,
                    IOPV候选值=e.iopv if e else None,
                    IOPV独立时间=None,
                    时差秒=skew,
                    涨跌幅小数=rate,
                    试算现差元=cash,
                    状态="；".join(reasons) or TRIAL,
                    计算时间=now.isoformat(),
                    名单日=self.baseline,
                    计算版本=VERSION,
                )
            )
        return dict(
            交易日=self.day,
            名单日=self.baseline,
            预采=self.staged,
            计算时间=now.isoformat(),
            时段=state,
            总数=len(result),
            试算数=sum(x["试算现差元"] is not None for x in result),
            正式实时数=0,
            明细=result,
        )
