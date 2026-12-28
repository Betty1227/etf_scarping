"""Bounded, sequential public quote probes. No credentials or local data beyond symbols."""

import re
from datetime import datetime
from collections import defaultdict
import requests
from pcf_fetch import TZ
from universe import quote_ids

EM = "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&fields=f12,f13,f14,f2,f18,f3,f124,f297,f441&secids="
QQ = "https://qt.gtimg.cn/q="


def batches(products, provider, size=160):
    groups = defaultdict(list)
    for k, p in products.items():
        groups[p["跟踪指数代码"]].append(k)
    batch = []
    for k, etfs in sorted(groups.items()):
        if provider == "qq":
            group = [quote_ids(k)[1]]
        else:
            group = [quote_ids(x)[0] for x in [k] + etfs]
        group = [x for x in group if x]
        if len(batch) + len(group) > size and batch:
            yield batch
            batch = []
        batch.extend(group)
    if batch:
        yield batch


def parse_qq(data):
    rows = []
    for key, line in re.findall(r'v_([a-z0-9]+)="([^"]*)"', data.decode("gb18030")):
        fields = line.split("~")
        if len(fields) > 30:
            rows.append(
                dict(
                    symbol=key,
                    code=fields[2],
                    name=fields[1],
                    last=fields[3],
                    prev=fields[4],
                    stamp=fields[30],
                )
            )
    return rows


def fetch(session, provider, ids):
    event = dict(provider=provider, ids=ids, started=datetime.now(TZ).isoformat(), values=[])
    try:
        response = session.get((QQ if provider == "qq" else EM) + ",".join(ids), timeout=(3, 4))
        event["http"] = response.status_code
        response.raise_for_status()
        if provider == "qq":
            rows = parse_qq(response.content)
        else:
            rows = response.json(parse_float=str)["data"]["diff"]
        if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
            raise ValueError("empty")
        event["values"] = rows
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        event["error"] = type(exc).__name__
    event["received"] = datetime.now(TZ).isoformat()
    return event


def scan(products, provider, stop):
    failures = 0
    with requests.Session() as session:
        for ids in batches(products, provider):
            if stop.is_set():
                break
            event = fetch(session, provider, ids)
            yield event
            failures = failures + 1 if "error" in event else 0
            if (
                event.get("http") in (401, 403, 429)
                or failures >= 3
                or stop.wait(2**failures if failures else 0.45)
            ):
                break
