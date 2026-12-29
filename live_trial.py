"""双源盘中试算。外部时标均为候选，公开行情不产生正式实时金额。"""

from collections import defaultdict, deque
from itertools import count
import fcntl
from datetime import datetime
from decimal import Decimal
import json
from queue import Queue, Empty
from threading import Event, Thread
import time

from index_cache import cached_close
from iopv_probe import check, symbol
from live_feed import plan, stream, PROVIDERS, PriorityPlan
from quotes import Engine, Quote, TZ, OUT, number, previous, period, MAX_AGE, MAX_SKEW


class TrialEngine(Engine):
    def __init__(self, day, staged, closes=None):
        super().__init__(day, staged)
        self.closes = closes
        if closes is not None and (
            closes["day"] != day
            or closes["previous_day"] != previous(day)
            or closes["kind"] != "价格指数"
        ):
            raise ValueError("昨收缓存日期或口径错误")
        self.plans = {s: plan(self.products, self.indices, s) for s in PROVIDERS}
        self.lookup = {
            s: {k: v for b in groups for k, v in b.items()} for s, groups in self.plans.items()
        }
        self.disabled = set()
        self.high_water = {}

    def prioritize(self):
        available = {
            k
            for src in PROVIDERS
            for k, is_idx in self.lookup[src].values()
            if is_idx and (self.closes is None or k in self.closes["sources"].get(src, {}))
        }
        eligible = {
            k for k, p in self.products.items() if not p["隔离"] and p["跟踪指数代码"] in available
        }
        if not eligible:
            raise ValueError("无可优先采集产品")
        self.plans = {
            src: PriorityPlan(self.products, self.indices, src, eligible) for src in PROVIDERS
        }
        self.priority_count = len(eligible)
        return self

    delayed = None

    def enable_delayed(self):
        from delayed import Delayed

        if not self.closes or not hasattr(self, "priority_count"):
            raise ValueError("分级试算需要优先模式和昨收缓存")
        self.delayed = Delayed(self)
        self.plans["qq"].supplement = self.delayed.batch

    def ingest(self, event):
        if self.delayed and any(x.startswith("cs") for x in event["ids"]):
            return self.delayed.receive(self, event)
        src, ids = event["provider"], event["ids"]
        if (
            src not in self.lookup
            or len(ids) != len(set(ids))
            or not set(ids) <= self.lookup[src].keys()
        ):
            raise ValueError("未知或重复请求标识")
        recv = datetime.fromisoformat(event["received"])
        if recv.tzinfo is None:
            raise ValueError("接收时间缺少时区")
        recv = recv.astimezone(TZ)
        if recv.date().isoformat() != self.day or period(recv) not in ("上午", "下午"):
            self.rejected["错日或休市"] += len(ids)
            return
        rows = defaultdict(list)
        for row in event["values"]:
            if len(row) == 6 and row[0] in ids:
                rows[row[0]].append(row)
            else:
                self.rejected["请求外或格式错误"] += 1
        for code in ids:
            key, index = self.lookup[src][code]
            addr = key, src
            if addr in self.disabled:
                continue
            old = self.high_water.get(addr)
            if old and recv < old[1]:
                self.rejected["乱序"] += 1
                continue
            why = event.get("error")
            if not why and len(rows[code]) != 1:
                why = "重复返回" if rows[code] else "未返回"
            if not why:
                row = rows[code][0]
                _, name, v, prev, ts, _ = row
                reason = check(row, recv, self.indices[key] if index else None)
                if reason != "候选通过":
                    why = reason
                elif not index and src == "qq" and "ETF" not in name.upper():
                    why = "非ETF名称"
                else:
                    at = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
                    if old and at < old[0]:
                        self.rejected["乱序"] += 1
                        continue
                    if period(at) != period(recv):
                        why = "跨时段"
                    elif index and self.closes is not None:
                        try:
                            cached_close(self.closes, self.day, key, src, observed=prev)
                        except KeyError:
                            why = "无同源昨收证据"
                        except ValueError:
                            why = "昨收变动待复核"
                            self.disabled.add(addr)
            if why:
                self.cache.pop(addr, None)
                self.issues[addr] = why
                self.rejected[why] += 1
                continue
            self.high_water[addr] = (at, recv)
            self.cache[addr] = Quote(
                src, code, name, at, recv, v if index else "", prev, v if not index else ""
            )
            self.issues.pop(addr, None)
            if self.delayed and not index:
                self.delayed.history[key].append((src, at, recv, number(v)))

    def inspect(self, key, provider, now):
        addr = key, provider
        if addr not in self.cache:
            default = "未请求" if symbol(key, provider, key in self.indices) else "无批量候选代码"
            return None, self.issues.get(addr, default)
        return super().inspect(key, provider, now)

    def choose(self, key, now, index):
        options = [self.inspect(key, src, now) for src in PROVIDERS]
        ok = [q for q, err in options if not err]
        if not ok:
            return next(
                (x for x in options if x[0]),
                (None, " / ".join(dict.fromkeys(err for _, err in options))),
            )
        if len(ok) == 2:
            a, b = ok
            if index and abs(number(a.prev) - number(b.prev)) > Decimal(".01"):
                return a, "两源昨收冲突"
            if a.at == b.at:
                if index and abs(number(a.price) - number(b.price)) > Decimal(".01"):
                    return a, "同秒点位冲突"
                if not index and number(a.iopv) != number(b.iopv):
                    return a, "同秒估值冲突"
        # 指数选较新的一整对点位和昨收。估值优先专用字段，腾讯只有行情时刻。
        return (max(ok, key=lambda q: q.at) if index else ok[0]), ""

    def index(self, key, now):
        return self.choose(key, now, True)

    def etf(self, key, now):
        return self.choose(key, now, False)

    def snapshot(self, now):
        data = super().snapshot(now)
        data.update(
            行情模式="双源试算",
            昨收核验="对照缓存" if self.closes is not None else "同源随报",
            年龄上限秒=MAX_AGE,
            时差上限秒=MAX_SKEW,
            指数总数=len(self.indices),
            可用指数数=sum(not self.index(k, now)[1] for k in self.indices),
            可用估值数=sum(not self.etf(k, now)[1] for k in self.products),
            清单可用数=sum(not p["隔离"] for p in self.products.values()),
        )
        for r in data["明细"]:
            if (
                self.delayed
                and data["时段"] in ("上午", "下午")
                and not self.products[r["ETF代码"]]["隔离"]
                and r["试算现差元"] is None
            ):
                self.delayed.apply(r, now)
            r["计算版本"] = "0.6"
            r["估值时标"] = {"sina": "专用估值时刻待核", "qq": "仅ETF行情时刻"}.get(r["估值源"])
        data["分级采集"] = bool(self.delayed)
        freshness(data, now)
        return data


def freshness(data, now):
    """每次发布和页面读取均按源时间复查，失败时撤销，永不把旧快照转回有效。"""
    eligible = []
    for r in data["明细"]:
        for label in ("ETF", "指数"):
            value = r[label + "行情时间"]
            r[label + "年龄秒"] = (
                (now - datetime.fromisoformat(value)).total_seconds() if value else None
            )
        ages = r["ETF年龄秒"], r["指数年龄秒"]
        if r["试算现差元"] is not None:
            limit = 30 if r.get("同期配对") else MAX_AGE
            if (
                any(a is None or not 0 <= a <= limit for a in ages)
                or abs(ages[0] - ages[1]) > MAX_SKEW
            ):
                r.update(试算现差元=None, 涨跌幅小数=None, 状态="行情过期")
            else:
                eligible.append(r)
        r["等级"] = (
            "暂不可用"
            if r["试算现差元"] is None
            else ("延迟试算" if max(ages) > MAX_AGE else "近实时试算")
        )
        r["两路三秒内"] = r["试算现差元"] is not None and max(ages) <= 3
    data.update(
        近实时试算数=sum(r["等级"] == "近实时试算" for r in eligible),
        延迟试算数=sum(r["等级"] == "延迟试算" for r in eligible),
        暂不可用数=len(data["明细"]) - len(eligible),
        试算数=len(eligible),
        两路三秒内数=sum(r["两路三秒内"] for r in eligible),
        仅ETF时标数=sum(r.get("估值源") == "qq" for r in eligible),
        检查时间=now.isoformat(),
        正式实时数=0,
    )
    return data


def run(engine, rounds, seconds=3):
    from market import atomic

    dest = OUT / engine.day / ("预采试算" if engine.staged else "行情试算")
    dest.mkdir(parents=True, exist_ok=True)
    with (dest / ".collector.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("已有双源采集任务在运行") from None
        return _collect(engine, rounds, seconds, dest, atomic)


def _collect(engine, rounds, seconds, dest, atomic):
    watch = rounds is None
    last = None
    history = deque(maxlen=20)
    folder = dest / datetime.now(TZ).strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    stop = Event()
    queue = Queue()
    threads = {}
    state = {k: "启动" for k in PROVIDERS}
    # 秒级源时标常落在每分钟 0、3、6… 秒。把计算放在下一次跳秒之前，
    # 预留页面读取余量。实际时效仍按回包和源时间逐项检查。
    priority = hasattr(engine, "priority_count")
    if priority:
        time.sleep((1.25 - time.time()) % 3)
    origin = time.monotonic()
    for src, groups in engine.plans.items():
        t = Thread(
            target=stream,
            args=(engine.day, src, groups, stop, queue.put),
            kwargs={"watch": True} if watch else {},
            daemon=True,
        )
        threads[src] = t
        t.start()
    deadline = origin + (1.2 if priority else 0.8)
    peak = -1
    consumed = 0
    try:
        with (folder / "行情.jsonl").open("x") as events, (folder / "刷新记录.jsonl").open(
            "x"
        ) as ticks:
            for _ in count() if watch else range(rounds):
                time.sleep(max(0, deadline - time.monotonic()))
                while True:
                    try:
                        event = queue.get_nowait()
                    except Empty:
                        break
                    engine.ingest(event)
                    consumed += 1
                    print(json.dumps(event, ensure_ascii=False), file=events, flush=True)
                    state[event["provider"]] = (
                        "停采" if event["halt"] else ("退避" if event["error"] else "正常")
                    )
                now = datetime.now(TZ)
                if now.date().isoformat() != engine.day:
                    break
                for src, t in threads.items():
                    if not t.is_alive():
                        state[src] = "停采"
                phase = period(now)
                if phase not in ("上午", "下午"):
                    engine.cache.clear()
                snap = engine.snapshot(now)
                snap.update(
                    已处理批次=consumed,
                    运行编号=folder.name,
                    采集线程="运行" if any(t.is_alive() for t in threads.values()) else "已停止",
                    分源状态=(
                        dict(state) if phase in ("上午", "下午") else {s: phase for s in state}
                    ),
                    持续运行=watch,
                    累计拒收=dict(engine.rejected),
                )
                if watch and phase in ("上午", "下午"):
                    last = snap
                    history.append(snap)
                if watch and phase == "午休" and last and last["时段"] == "上午":
                    atomic(dest / "morning.json", last)
                    last = None
                if watch and phase == "收盘" and last is not None:
                    closing = dict(
                        last,
                        归档时间=now.isoformat(),
                        快照说明="收盘前最后一次盘中计算，非官方收盘值",
                    )
                    atomic(folder / "close.json", closing)
                    atomic(dest / "recorded.json", closing)
                    atomic(dest / "loop.json", list(history))
                if hasattr(engine, "priority_count"):
                    snap["采集范围"] = f"每轮优先 {engine.priority_count} 只 · 其余轮询"
                atomic(dest / "latest.json", snap)
                if snap["试算数"] > peak:
                    peak = snap["试算数"]
                    atomic(folder / "peak.json", snap)
                    if peak and not watch:
                        atomic(dest / "recorded.json", snap)
                print(
                    json.dumps({k: v for k, v in snap.items() if k != "明细"}, ensure_ascii=False),
                    file=ticks,
                    flush=True,
                )
                print(
                    snap["计算时间"],
                    snap["时段"],
                    snap["试算数"],
                    snap["两路三秒内数"],
                    state,
                    flush=True,
                )
                if snap["时段"] in ("非交易日", "收盘") or snap["采集线程"] == "已停止":
                    break
                deadline += seconds
                if deadline < time.monotonic():
                    deadline = time.monotonic() + seconds
    finally:
        stop.set()
        for thread in threads.values():
            thread.join(timeout=1)
    return folder
