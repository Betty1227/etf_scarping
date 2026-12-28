"""交易日任务。--once 手动触发今日任务，--watch 在前台等待交易日计划时间。"""

import argparse
from datetime import datetime
import json
import time
import traceback

from constituents import EVIDENCE, refresh
from pcf import daily, MISSING, INVALID
from pcf_stage import stage
from pcf_fetch import CONFIG, TZ, trading, OUT, ARCHIVE
from universe import run
from venues import catalogue


def due(now, completed):
    if not trading(now.date()):
        return []
    return [
        slot for slot in CONFIG["times"] if slot <= now.strftime("%H:%M") and slot not in completed
    ]


def prepare(day, recheck=False):
    """新交易日只接收同日的产品池。目录和指数未齐全时允许补齐后重跑。"""
    import requests

    from urllib3.util.retry import Retry

    with requests.Session() as session:
        retries = Retry(
            total=2,
            backoff_factor=1,
            status_forcelist=[502, 503, 504],
            respect_retry_after_header=False,
            allowed_methods={"GET"},
        )
        session.mount("https://", requests.adapters.HTTPAdapter(max_retries=retries))
        EVIDENCE.mkdir(exist_ok=True)
        for market in ("SH", "SZ"):
            path = EVIDENCE / f"{day}-{market}.json"
            data = catalogue(day, market, session, path.with_suffix(".partial"))
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
            tmp.replace(path)
    # 早晨申赎清单已经发布，但供应商可能仍提供前交易日样本。
    # 前一份正式池只用于下载线索，不用它生成当日计算输入。
    staged = False
    if not (OUT / day / "核验.json").exists() and any(
        p.parent.name < day for p in OUT.glob("????-??-??/核验.json")
    ):
        stage(day, online=True, refresh=recheck)
        # 预采时失败的更正检查也应进入正式任务的重试队列。
        failures = json.loads((OUT / day / "预采" / "下载异常.json").read_text())
        if failures:
            path = ARCHIVE / day / "errors.json"
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(json.dumps(failures, ensure_ascii=False, indent=2))
        staged = True
    refresh(day)
    samples = EVIDENCE / f"{day}.json"
    if not samples.exists():
        raise ValueError("未取得同日指数样本，暂不生成正式日表，检查预采报告")
    summary = run(day)
    if not summary["判定"].get("纳入"):
        raise ValueError("当日无纳入产品，检查 M1 证据和产品池")
    return staged


def execute(now, slot):
    if not trading(now.date()):
        print("休市，跳过", now.date(), flush=True)
        return
    day = now.date().isoformat()
    if now.strftime("%H:%M") < CONFIG["times"][0]:
        raise ValueError("尚未到当日首抓时间")
    base = OUT / day
    recheck = slot in CONFIG["recheck_times"]
    if (
        not (base / "核验.json").exists()
        or slot is None
        or slot in (CONFIG["times"][0], CONFIG["times"][-1])
    ):
        if prepare(day, recheck):
            recheck = False
    if datetime.now(TZ).date() != now.date():
        raise ValueError("任务跨日，取消下载")
    # 盘前最后一轮重新查询已发布版本，其余轮次补缺。
    rows = daily(day, "refresh" if recheck else "fetch")
    if any(r["状态"] in (MISSING, INVALID) for r in rows):
        raise RuntimeError("存在缺失或无效清单，检查当日异常表并补抓")


def tick(now):
    path = ARCHIVE / now.date().isoformat() / "schedule.json"
    done = json.loads(path.read_text()) if path.exists() else {}
    slots = due(now, done)
    if not slots:
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    try:
        # 晚启动时合并错过的任务，避免连续多轮抓取。
        execute(now, slots[-1])
        state = "已完成"
    except Exception as exc:
        state = str(exc)
        traceback.print_exc()
    for slot in slots:
        done[slot] = dict(start=now.isoformat(), result=state)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(done, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--watch", action="store_true")
    args = p.parse_args()
    if args.once:
        execute(datetime.now(TZ), None)
    else:
        while True:
            tick(datetime.now(TZ))
            time.sleep(20)
