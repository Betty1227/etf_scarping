"""对照交易所当日目录。此处只校验代码和股票分类，不下载 PCF 详情。"""

import argparse
import json
import re
import time
from datetime import date
from pathlib import Path

from constituents import EVIDENCE

SSE = "https://www.sse.com.cn/disclosure/fund/etflist/"
SZSE = "https://www.szse.cn/disclosure/fund/currency/index.html"


def catalogue(day, market, session, checkpoint=None):
    result = {}
    page = 1
    expected = None
    if checkpoint and checkpoint.exists():
        partial = json.loads(checkpoint.read_text())
        if partial["day"] == day and partial["market"] == market:
            result, page, expected = partial["result"], partial["page"], partial["total"]
    before = len(result)
    while True:
        if market == "SH":
            params = {
                "isPagination": "true",
                "pageHelp.pageSize": 100,
                "pageHelp.pageNo": page,
                "pageHelp.beginPage": page,
                "pageHelp.cacheSize": 1,
                "pageHelp.endPage": page,
                "sqlId": "COMMON_SSE_PL_ETFGGSGSHQD_L",
                "ETF_CLASS": "01,03,08,09,31",
                "ETF_AP_TYPE": "0",
                "type": "inParams",
                "FUND_CODE": "",
                "KEY_WORDS": "",
            }
            r = session.get(
                "https://query.sse.com.cn/commonQuery.do",
                params=params,
                headers={"Referer": SSE},
                timeout=15,
            )
            r.raise_for_status()
            sub = r.json()["pageHelp"]
            total = int(sub["total"])
            for item in sub["data"]:
                if item["TRADING_DAY"] != day.replace("-", "") or item["ETF_AP_TYPE"] != "0":
                    raise ValueError("沪市日期或类别不匹配")
                result[item["FUNDID2"] + ".SH"] = [item["ETF_CLASS"], item["ETF_FULLNAME"]]
        else:
            r = session.get(
                "https://www.szse.cn/api/report/ShowReport/data",
                params={
                    "SHOWTYPE": "JSON",
                    "CATALOGID": "sgshqd",
                    "txtStart": day,
                    "txtEnd": day,
                    "tab1PAGENO": page,
                },
                timeout=15,
            )
            r.raise_for_status()
            sub = r.json()[0]
            total = int(sub["metadata"]["recordcount"])
            for item in sub["data"]:
                match = re.search(r"ETF(\d{6})申购赎回清单\((" + day + r")\)", item["jjdm"])
                if not match:
                    raise ValueError(item["jjdm"][:150])
                result[match[1] + ".SZ"] = ["深市清单", ""]
        if expected is not None and total != expected or len(result) > total:
            if checkpoint:
                checkpoint.unlink(missing_ok=True)
            raise ValueError("目录记录数已变更，重新执行目录查询")
        if len(result) == total and total:
            if checkpoint:
                checkpoint.unlink(missing_ok=True)
            return result
        if not total or len(result) <= before:
            if checkpoint:
                checkpoint.unlink(missing_ok=True)
            raise ValueError(f"{market} 第{page}页无新增记录")
        expected = total
        before = len(result)
        page += 1
        if checkpoint:
            tmp = checkpoint.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    dict(day=day, market=market, result=result, page=page, total=total),
                    ensure_ascii=False,
                )
            )
            tmp.replace(checkpoint)
        time.sleep(0.6)


if __name__ == "__main__":
    import requests

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("markets", nargs="*", default=["SH", "SZ"])
    args = parser.parse_args()
    EVIDENCE.mkdir(exist_ok=True)
    with requests.Session() as session:
        for market in args.markets:
            if market not in ("SH", "SZ"):
                raise ValueError(market)
            path = EVIDENCE / f"{args.day}-{market}.json"
            data = catalogue(args.day.isoformat(), market, session, path.with_suffix(".partial"))
            print(market, len(data), flush=True)
            path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
