"""按需更新指数样本证据。只保存摘要，产品筛选可完全离线复现。"""

import argparse
from collections import Counter
from datetime import date
import hashlib
import json
import re
from time import sleep

from inputs import ROOT, TYPES, load, SOURCE

EVIDENCE = ROOT / "evidence"
CSI = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/{}cons.xls"
CNI = "https://www.cnindex.com.cn/sample-detail/download?indexcode={}"


def source(key):
    code, _, suffix = key.upper().partition(".")
    if not re.fullmatch("[A-Z0-9]{5,10}", code):
        return None
    if suffix in {"CSI", "SH"} or (
        suffix == "SZ"
        and (code.startswith(("3998", "3999")) and code != "399850" or code in {"399701", "399702"})
    ):
        return CSI.format(code)
    if suffix in {"SZ", "CNI"}:
        return CNI.format(code)


def market(code, exchange=""):
    if exchange and exchange not in ("上海证券交易所", "深圳证券交易所"):
        return exchange
    if re.fullmatch("(?:60[0135]|688)\\d{3}", code) and exchange != "深圳证券交易所":
        return "沪A"
    if re.fullmatch("(?:00[0123]|30[012])\\d{3}", code) and exchange != "上海证券交易所":
        return "深A"
    if code == "689009":
        return "存托凭证"
    if re.fullmatch("(?:900|200)\\d{3}", code):
        return "B股"
    if re.fullmatch("(?:92|8[0-9]|4[0-9])\\d{4}", code):
        return "北交所或股转"
    if re.fullmatch(r"\d{5}", code):
        return "疑似港股"
    return "待识别"


def basket_hash(codes):
    return hashlib.sha256(",".join(sorted(codes)).encode()).hexdigest()


def parse(key, url, data, day):
    import xlrd

    sheet = xlrd.open_workbook(file_contents=data).sheet_by_index(0)
    csi = url.startswith("https://oss-ch.")
    headers = sheet.row_values(0)
    if not (
        ("成份券代码" in headers[4] and "交易所" in headers[7])
        if csi
        else headers[:2] == ["日期", "样本代码"]
    ):
        raise ValueError("表头变化")
    counts, seen, names, examples = Counter(), set(), set(), []
    for n in range(1, sheet.nrows):
        r = [str(v).strip() for v in sheet.row_values(n)]
        if r[0].replace("-", "") != day.replace("-", ""):
            raise ValueError("样本日不匹配 " + r[0])
        if csi and r[1].upper() != key.split(".")[0].upper():
            raise ValueError("指数代码不符 " + r[1])
        if csi:
            names.add(r[2])
        code, exchange = (r[4], r[7]) if csi else (r[1], "")
        if not code or (code, exchange) in seen:
            raise ValueError("空或重复样本 " + code)
        seen.add((code, exchange))
        group = market(code, exchange)
        counts[group] += 1
        if group not in ("沪A", "深A") and len(examples) < 3:
            examples.append(code)
    if not counts or len(names) > 1:
        raise ValueError("样本为空或指数名称冲突")
    return dict(
        date=day,
        url=url,
        sha256=hashlib.sha256(data).hexdigest(),
        name=next(iter(names), ""),
        basket_hash=basket_hash(c for c, _ in seen),
        counts=dict(counts),
        examples=examples,
    )


def refresh(day, directory=SOURCE):
    import requests, xlrd

    main, links = load(directory)
    freq = Counter(
        r["T"]
        for code in main
        for r in links.get(code, [])
        if r["B"] in TYPES and "增强" not in r["C"] and source(r["T"])
    )
    EVIDENCE.mkdir(exist_ok=True)
    dest = EVIDENCE / f"{day}.json"
    records = json.loads(dest.read_text()) if dest.exists() else {}
    session = requests.Session()
    failures = 0
    for i, (key, _) in enumerate(freq.most_common(), 1):
        if key in records and "待识别" not in records[key]["counts"]:
            continue
        url = source(key)
        try:
            res = session.get(url, timeout=10)
            if res.status_code in (401, 403, 429):
                print("暂停访问", res.status_code, url)
                break
            res.raise_for_status()
            records[key] = parse(key, url, res.content, day)
            dest.with_suffix(".tmp").write_text(
                json.dumps(records, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            )
            dest.with_suffix(".tmp").replace(dest)
            failures = 0
        except (requests.RequestException, ValueError, IndexError, xlrd.XLRDError) as e:
            print(key, str(e)[:130], flush=True)
            failures += 1
            if failures >= 5:
                break
        if i % 30 == 0:
            print(i, len(freq), len(records), flush=True)
        sleep(0.55 if not failures else 1.5)
    print("已保存", len(records), "目标", len(freq))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("--input", type=type(SOURCE), default=SOURCE)
    args = parser.parse_args()
    refresh(args.day.isoformat(), args.input)
