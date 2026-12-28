"""只监听回环地址。页面不会启动外网采集。"""

import argparse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from urllib.parse import urlsplit, parse_qs
from market import evidence
from quotes import Engine, period, MAX_AGE
from pcf_fetch import ROOT, OUT, TZ

DIST = ROOT / "board/dist"


def frames(engine):
    result = []
    for event in evidence(engine.day):
        engine.ingest(event)
        s = engine.snapshot(datetime.fromisoformat(event["received"]))
        s["批次"] = event.get("error") or event["provider"]
        result.append(s)
    if not result:
        raise ValueError("无可回放数据")
    return result


def current(day, staged, now):
    path = OUT / day / ("预采试算" if staged else "行情试算") / "latest.json"
    data = json.loads(path.read_bytes())
    if data["交易日"] != day or day != now.date().isoformat() or data["预采"] != staged:
        raise ValueError("日期或模式错误")
    age = (now - datetime.fromisoformat(data["计算时间"])).total_seconds()
    if not 0 <= age <= 6 or period(now) != data["时段"]:
        raise ValueError("已停止或跨时段")
    for r in data["明细"]:
        if r["试算现差元"] is not None and any(
            (now - datetime.fromisoformat(r[k])).total_seconds() > MAX_AGE
            for k in ("ETF行情时间", "指数行情时间")
        ):
            r.update(试算现差元=None, 涨跌幅小数=None, 状态="行情过期")
            data["试算数"] -= 1
    return data


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if self.headers.get("Host") not in (
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        ):
            return self.send_error(403)
        if url.path == "/api/frame":
            try:
                mode = parse_qs(url.query).get("frame", ["peak"])[0]
                if mode == "live":
                    s = current(self.server.day, self.server.staged, datetime.now(TZ))
                    frame = -1
                else:
                    replay = self.server.replay
                    frame = (
                        max(range(len(replay)), key=lambda j: replay[j]["试算数"])
                        if mode == "peak"
                        else int(mode)
                    )
                    if not 0 <= frame < len(replay):
                        raise ValueError()
                    s = replay[frame]
                data = json.dumps(
                    dict(s, frame=frame, count=len(self.server.replay)), ensure_ascii=False
                ).encode()
                mime = "application/json"
            except (IndexError, KeyError, ValueError, OSError):
                return self.send_error(503, "Feed unavailable")
        else:
            file = url.path.removeprefix("/") or "index.html"
            if (
                not (file == "index.html" or re.fullmatch(r"snapshot\.[a-f0-9]{64}\.json", file))
                or not (DIST / file).is_file()
            ):
                return self.send_error(404)
            data = (DIST / file).read_bytes()
            mime = "text/html" if file.endswith(".html") else "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day", nargs="?", default="2026-12-28")
    p.add_argument(
        "--formal-pcf", action="store_true", help="读取当日正式池和通过的清单，仍为行情试算"
    )
    p.add_argument("--port", type=int, default=8769)
    args = p.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.day = args.day
    server.staged = not args.formal_pcf
    server.replay = (
        frames(Engine(args.day, server.staged))
        if (ROOT / "evidence" / f"{args.day}-scan.jsonl").exists()
        else []
    )
    print(f"http://127.0.0.1:{args.port}/" + ("" if server.replay else "?live=1"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
