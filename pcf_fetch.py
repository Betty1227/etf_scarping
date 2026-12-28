"""PCF 原文归档与下载。每个市场一个串行会话，按请求开始时间限速。"""

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta
import gzip
import zlib
import hashlib
import json
from pathlib import Path
import re
import time
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from inputs import ROOT, SOURCE, FILES
from venues import SSE, SZSE

TZ = ZoneInfo("Asia/Shanghai")
CONFIG = json.loads((ROOT / "pcf_config.json").read_text())
ARCHIVE = ROOT / "archive" / "pcf"
OUT = ROOT / "outputs"


def SHA(data):
    return hashlib.sha256(data).hexdigest()


def trading(d):
    if d == date(2025, 12, 31):
        return True
    if str(d.year) not in CONFIG["holidays"]:
        raise ValueError(f"尚未配置 {d.year} 年休市日")
    md = d.strftime("%m%d")
    return d.weekday() < 5 and not any(x[:4] <= md <= x[-4:] for x in CONFIG["holidays"][str(d.year)])


def previous(day):
    d = date.fromisoformat(day)
    if not trading(d):
        raise ValueError(day + " 非交易日")
    d -= timedelta(days=1)
    while not trading(d):
        d -= timedelta(days=1)
    return d.isoformat()


def pool(day, directory=SOURCE, outputs=OUT):
    previous(day)
    folder = outputs / day
    info = json.loads((folder / "核验.json").read_text())
    if info["生效日"] != day:
        raise ValueError("产品池日期不符")
    for name, digest in info["文件摘要"].items():
        f = (directory if name in FILES else ROOT / "evidence") / name
        if SHA(f.read_bytes()) != digest:
            raise ValueError("M1 输入指纹变化，须重建产品池 " + name)
    with (folder / "纳入.csv").open(encoding="utf-8-sig") as f:
        products = {}
        for r in csv.DictReader(f):
            key = r["ETF代码"]
            if (
                key in products
                or not re.fullmatch(r"\d{6}\.(SH|SZ)", key)
                or r["处理"] != "纳入"
                or r["生效日"] != day
                or not r["跟踪指数代码"]
            ):
                raise ValueError("不合格产品池记录 " + key)
            products[key] = r
    with (folder / "纳入指数.csv").open(encoding="utf-8-sig") as f:
        links = [
            (code, r["指数代码"]) for r in csv.DictReader(f) for code in r["关联ETF"].split(" | ")
        ]
    if (
        not products
        or len(products) != info["判定"]["纳入"]
        or sorted(links) != sorted((k, r["跟踪指数代码"]) for k, r in products.items())
    ):
        raise ValueError("产品池与映射不一致")
    return products


def urls(key, day):
    if key.endswith(".SH"):
        return ["https://query.sse.com.cn/etfDownload/downloadETF2Bulletin.do?fundCode=" + key[:6]]
    prefix = "https://www.szse.cn/reportdocs/files/text/ETFDown/"
    day = day.replace("-", "")
    return [prefix + f"pcf_{key[:6]}_{day}.xml", prefix + key[:6] + "ETF" + day + ".xml"]


def check(raw, key, day):
    if (
        len(raw) > 16_000_000
        or b"<!DOCTYPE" in raw.upper()
        or not raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<")
    ):
        raise ValueError("非预期文档或错误页")
    el = ET.fromstring(raw)
    for node in el.iter():
        node.tag = node.tag.split("}")[-1]
    sh = key.endswith(".SH")
    if el.tag != ("SSEPortfolioCompositionFile" if sh else "PCFFile"):
        raise ValueError("XML 根节点异常 " + el.tag)
    code = el.findtext("FundInstrumentID" if sh else "SecurityID")
    if code != key[:6]:
        raise ValueError("产品代码不符 " + str(code))
    for tag, value in [("TradingDay", day), ("PreTradingDay", previous(day))]:
        if el.findtext(tag) != value.replace("-", ""):
            raise ValueError(f"日期不符 {tag}={el.findtext(tag)}，应为 {value}")
    return el


def folder(root, day, key):
    return root / day / key[-2:] / key[:6]


def save(root, day, key, raw, url):
    check(raw, key, day)
    dest = folder(root, day, key)
    dest.mkdir(parents=True, exist_ok=True)
    digest = SHA(raw)
    blob = dest / (digest + ".xml.gz")
    if not blob.exists() or not intact(blob, digest):
        tmp = blob.with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(raw, mtime=0))
        tmp.replace(blob)
    path = dest / "versions.json"
    versions = json.loads(path.read_text()) if path.exists() else []
    now = datetime.now(TZ).isoformat(timespec="seconds")
    if not versions or versions[-1]["sha256"] != digest:
        versions.append(dict(version=len(versions) + 1, sha256=digest, url=url, fetched=now))
    versions[-1]["checked"] = now
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(versions, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)
    return versions[-1]


def intact(path, digest):
    try:
        return SHA(gzip.decompress(path.read_bytes())) == digest
    except (OSError, EOFError, zlib.error):
        return False


def archived(root, day, key):
    base = folder(root, day, key)
    meta = json.loads((base / "versions.json").read_text())[-1]
    raw = gzip.decompress((base / (meta["sha256"] + ".xml.gz")).read_bytes())
    if SHA(raw) != meta["sha256"]:
        raise ValueError("原文摘要不符")
    return raw, meta


def collect(day, keys, root=ARCHIVE, refresh=False, session_factory=None):
    import requests

    previous(day)

    def worker(market):
        todo = [k for k in keys if k.endswith("." + market)]
        errors = {}
        halted = False
        last = 0
        failures = 0
        with (session_factory or requests.Session)() as session:
            for i, key in enumerate(todo, 1):
                if not refresh:
                    try:
                        check(archived(root, day, key)[0], key, day)
                        continue
                    except (OSError, ValueError, EOFError, zlib.error, ET.ParseError):
                        pass
                if halted:
                    errors[key] = "源暂停，待补抓"
                    continue
                choices = urls(key, day)
                for attempt in range(CONFIG["attempts"]):
                    if attempt:
                        time.sleep(2**attempt)
                    time.sleep(max(0, last + CONFIG["interval_seconds"] - time.monotonic()))
                    last = time.monotonic()
                    url = (
                        choices[min(attempt, len(choices) - 1)]
                        if attempt and "404" in errors.get(key, "")
                        else choices[0]
                    )
                    try:
                        res = session.get(
                            url,
                            headers={"Referer": SSE if market == "SH" else SZSE},
                            timeout=CONFIG["timeout_seconds"],
                        )
                        if res.status_code in (401, 403, 429):
                            halted = True
                            errors[key] = f"HTTP {res.status_code}，暂停该市场"
                            break
                        res.raise_for_status()
                        save(root, day, key, res.content, url)
                        errors.pop(key, None)
                        failures = 0
                        break
                    except requests.RequestException as exc:
                        errors[key] = str(exc)[:200]
                    except (ET.ParseError, ValueError) as exc:
                        errors[key] = str(exc)[:200]
                        break
                if key in errors:
                    failures += 1
                    if failures >= 5:
                        halted = True
                if i % 100 == 0:
                    print(market, i, len(todo), "异常", len(errors), flush=True)
        return errors

    with ThreadPoolExecutor(max_workers=2) as executor:
        sh, sz = executor.map(worker, ["SH", "SZ"])
    return sh | sz
