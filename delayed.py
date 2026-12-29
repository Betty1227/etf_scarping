"""独立保留腾讯中证行情与同期估值，绝不写入近实时缓存。"""

from collections import defaultdict, deque
from datetime import datetime
from quotes import TZ, MAX_AGE, calculate, period, number
from qq_csi import symbols, validate
from csi_review import match

LIMIT = 30


class Delayed:
    def __init__(self, engine):
        self.mapping = symbols(engine)
        self.batch = {sym: (key, True) for sym, key in self.mapping.items()}
        self.history = defaultdict(lambda: deque(maxlen=64))
        self.indices = {}
        self.errors = {}
        self.high = {}
        self.blocked = set()

    def receive(self, engine, event):
        recv = datetime.fromisoformat(event["received"]).astimezone(TZ)
        if recv.date().isoformat() != engine.day or period(recv) not in ("上午", "下午"):
            return
        if (
            event["provider"] != "qq"
            or set(event["ids"]) != set(self.mapping)
            or len(event["ids"]) != len(self.mapping)
        ):
            raise ValueError("中证批次不符")
        data = defaultdict(list)
        for v in event["values"]:
            if len(v) == 6:
                data[v[0]].append(v)
        for sym, key in self.mapping.items():
            ref = engine.closes["sources"]["etfirst"].get(key, {}).get("previous")
            why = event.get("error") or validate(data[sym], recv, engine.indices[key], ref)
            if why == "昨收冲突":
                self.blocked.add(key)
            if key in self.blocked:
                why = "昨收冲突"
            if why != "候选":
                self.indices.pop(key, None)
                self.errors[key] = why
                continue
            _, _, last, prev, stamp, _ = data[sym][0]
            at = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
            old = self.high.get(key)
            if old and at < old[0]:
                continue
            if old and at == old[0]:
                if (last, prev) != old[1:]:
                    self.indices.pop(key, None)
                    self.errors[key] = "同秒点位冲突"
                continue
            self.high[key] = (at, last, prev)
            self.indices[key] = (sym, at, recv, last, prev)
            self.errors.pop(key, None)

    def apply(self, r, now):
        key = r["跟踪指数代码"]
        if key not in self.indices:
            if key in self.errors:
                r["状态"] = "指数 " + self.errors[key]
            return
        sym, at, recv, last, prev = self.indices[key]
        r.update(
            指数源="qq",
            指数标识=sym,
            指数行情时间=at.isoformat(),
            指数接收时间=recv.isoformat(),
            指数最新=last,
            指数昨收=prev,
            时差秒=None,
        )
        if not at <= recv <= now or period(now) != period(at) or (now - at).total_seconds() > LIMIT:
            r["状态"] = "指数过期"
            return
        history = self.history[r["ETF代码"]]
        q, err = match(at, recv, history)
        if not q:
            r["状态"] = err
            return
        src, t, value = q
        if (now - t).total_seconds() > LIMIT:
            r["状态"] = "同期估值过期"
            return
        from iopv_probe import symbol

        received = next(
            b
            for s, a, b, v in history
            if s == src
            and a == t
            and b <= recv
            and v == value
            and 0 <= (b - a).total_seconds() <= MAX_AGE
        )
        rate, cash = calculate(last, prev, r["昨日单位净值"], value, r["最小申赎单位"])
        r.update(
            估值源=src,
            估值标识=symbol(r["ETF代码"], src, False),
            ETF行情时间=t.isoformat(),
            ETF接收时间=received.isoformat(),
            IOPV候选值=str(value),
            时差秒=(at - t).total_seconds(),
            涨跌幅小数=rate,
            试算现差元=cash,
            状态="试算 · 同期配对",
            同期配对=True,
        )
