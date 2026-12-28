"""对旧版 M1 尚未保存成份股集合摘要的代码，按原文件指纹一次性补充核验。"""

from datetime import date
import sys
import json
import csv
import time

from constituents import EVIDENCE, parse, source
from pcf_fetch import OUT, SHA


def hashes(day):
    base = json.loads((EVIDENCE / f"{day}.json").read_text())
    extra = EVIDENCE / f"{day}-baskets.json"
    if extra.exists():
        for key, record in json.loads(extra.read_text()).items():
            if key in base and base[key]["sha256"] == record["sha256"] and record["date"] == day:
                base[key] = record
    return {k: r["basket_hash"] for k, r in base.items() if r["date"] == day and "basket_hash" in r}


def supplement(day):
    import requests

    base = json.loads((EVIDENCE / f"{day}.json").read_text())
    extra = EVIDENCE / f"{day}-baskets.json"
    records = json.loads(extra.read_text()) if extra.exists() else {}
    with (OUT / day / "pcf" / "异常与缺失.csv").open(encoding="utf-8-sig") as f:
        needed = {r["跟踪指数代码"] for r in csv.DictReader(f) if "代码" in r["原因"]}
    with requests.Session() as session:
        for key in sorted(needed - hashes(day).keys()):
            url = source(key)
            if not url:
                continue
            try:
                resp = session.get(url, timeout=12)
                if resp.status_code in (401, 403, 429):
                    break
                resp.raise_for_status()
            except requests.RequestException as exc:
                print("补证失败", key, str(exc)[:120], flush=True)
                time.sleep(2)
                continue
            if SHA(resp.content) != base[key]["sha256"]:
                print("原始文件已变更，跳过", key)
                continue
            records[key] = parse(key, url, resp.content, day)
            extra.write_text(json.dumps(records, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
            print(key, len(records), flush=True)
            time.sleep(0.6)


if __name__ == "__main__":
    supplement(date.fromisoformat(sys.argv[1]).isoformat())
