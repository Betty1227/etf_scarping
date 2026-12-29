"""新浪、腾讯分源串行采集。一个请求可同时含去重指数和 ETF。"""

from datetime import datetime
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import time
import json
import requests
from iopv_probe import symbol, request, parse
from quotes import TZ, OUT, period

PROVIDERS = ("sina", "qq")


def plan(products, indices, src, size=180):
    # 同一指数和关联产品尽量同批，降低分批采集导致的时差。
    groups = {k: [] for k in indices}
    for k, p in products.items():
        groups[p["跟踪指数代码"]].append(k)
    lookup = {}
    batches = []
    batch = {}
    for key, etfs in sorted(groups.items(), key=lambda x: (not symbol(x[0], src, True), x[0])):
        members = [(key, True)] + [(k, False) for k in etfs]
        if batch and len(batch) + len(members) > size:
            batches.append(batch)
            batch = {}
        for k, index in members:
            code = symbol(k, src, index)
            if not code:
                continue
            if code in lookup:
                raise ValueError("重复行情标识 " + code)
            if len(batch) == size:
                batches.append(batch)
                batch = {}
            lookup[code] = batch[code] = (k, index)
    if batch:
        batches.append(batch)
    return batches


class PriorityPlan:
    """每轮覆盖有可用指数映射的产品，剩余容量轮转诊断其他 ETF。"""

    def __init__(self, products, indices, src, eligible, size=180):
        primary = {k: p for k, p in products.items() if k in eligible}
        self.fixed = plan(primary, indices, src, size)
        self.extra = [(symbol(k, src, False), (k, False)) for k in products if k not in primary]
        self.size = size
        spare = sum(size - len(b) for b in self.fixed)
        if self.extra and spare < min(len(self.extra), size // 3):
            self.fixed.append({})
            spare += size
        self.slots = min(spare, len(self.extra))

    def __len__(self):
        return len(self.fixed)

    def for_cycle(self, cycle):
        batches = [dict(b) for b in self.fixed]
        offset = cycle * self.slots
        i = 0
        for batch in batches:
            while len(batch) < self.size and i < self.slots:
                sym, item = self.extra[(offset + i) % len(self.extra)]
                if sym in batch:
                    raise ValueError("标识冲突")
                batch[sym] = item
                i += 1
        if cycle % 4 == 0 and getattr(self, "supplement", None):
            batches.append(self.supplement)
        return batches


def read_batch(session, src, batch):
    start = datetime.now(TZ)
    tic = time.monotonic()
    try:
        status, raw, error = request(session, src, list(batch), False)
    except requests.RequestException as exc:
        status, raw, error = None, "", type(exc).__name__
    received = datetime.now(TZ)
    ms = round(1000 * (time.monotonic() - tic), 1)
    rows = []
    if not error:
        for index in (True, False):
            rows.extend(
                r for r in parse(src, raw, index) if r[0] in batch and batch[r[0]][1] == index
            )
        if not rows:
            error = "无可解析记录"
    return dict(
        provider=src,
        started=start.isoformat(),
        received=received.isoformat(),
        ms=ms,
        http=status,
        error=error,
        ids=list(batch),
        values=rows,
    )


def stream(day, src, batches, stop, push, cycles=None, watch=False):
    failures = cycle = 0
    due = 0
    with requests.Session() as session:
        while batches and not stop.is_set() and (cycles is None or cycle < cycles):
            if stop.wait(max(0, due - time.monotonic())):
                break
            now = datetime.now(TZ)
            if now.date().isoformat() != day or period(now) in ("收盘", "非交易日"):
                return
            if period(now) not in ("上午", "下午"):
                stop.wait(3)
                continue
            now_mono = time.monotonic()
            if isinstance(batches, PriorityPlan) and 0 <= now_mono - due < 0.1:
                due += 3
            else:
                due = now_mono + 3
            groups = batches.for_cycle(cycle) if isinstance(batches, PriorityPlan) else batches
            for j, batch in enumerate(groups):
                if j and stop.wait(0.5):
                    return
                now = datetime.now(TZ)
                if (
                    stop.is_set()
                    or now.date().isoformat() != day
                    or period(now) not in ("上午", "下午")
                ):
                    break
                event = read_batch(session, src, batch)
                failures = failures + 1 if event["error"] else 0
                # 仅常驻模式的网络中断或服务端暂时不可用可持续重试。
                retry = watch and event["http"] in (None, 500, 502, 503, 504)
                halt = event["http"] in (401, 403, 429) or (failures >= 3 and not retry)
                push(dict(event, cycle=cycle, batch=j, halt=halt, planned=len(groups)))
                if halt:
                    return
                if failures and stop.wait(min(60, 2 ** min(failures, 6))):
                    return
            cycle += 1
            due = max(due, time.monotonic() + 0.5)


def sample(products, rounds):
    """小批量时效观察。名单只用于选码，不读清单或计算现差。"""
    now = datetime.now(TZ)
    if (
        period(now) not in ("上午", "下午")
        or not 1 <= rounds <= 301
        or not 1 <= len(products) <= 60
    ):
        raise ValueError("仅盘中抽样 1 至 60 只，最多 301 轮")
    day = now.date().isoformat()
    folder = OUT / day / "盘中对照" / now.strftime("%H%M%S%f")
    folder.mkdir(parents=True)
    indices = sorted({p["跟踪指数代码"] for p in products.values()})
    (folder / "样本.json").write_text(
        json.dumps({k: p["跟踪指数代码"] for k, p in products.items()})
    )
    print(folder, flush=True)
    stop = Event()

    def run(src):
        with (folder / (src + ".jsonl")).open("x") as f:

            def log(event):
                print(json.dumps(event, ensure_ascii=False), file=f, flush=True)

            stream(day, src, plan(products, indices, src), stop, log, rounds)

    with ThreadPoolExecutor(2) as workers:
        try:
            list(workers.map(run, PROVIDERS))
        finally:
            stop.set()


if __name__ == "__main__":
    import argparse
    from pcf_fetch import pool

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("baseline")
    p.add_argument("codes", nargs="+")
    p.add_argument("--rounds", type=int, default=5)
    args = p.parse_args()
    products = pool(args.baseline)
    sample({k: products[k] for k in args.codes}, args.rounds)
