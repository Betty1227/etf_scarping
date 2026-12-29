"""只监听回环地址。页面不会启动外网采集。"""

import argparse
from pathlib import Path
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from urllib.parse import urlsplit, parse_qs
from market import evidence
from quotes import Engine, period
from live_trial import freshness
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
    return freshness(data, now)


def recorded(day, staged):
    path = OUT / day / ("预采试算" if staged else "行情试算") / "recorded.json"
    data = json.loads(path.read_bytes())
    if data["交易日"] != day or data["预采"] != staged:
        raise ValueError("日期或模式错误")
    return dict(data, 批次="双源历史快照")


def automatic(server, now, cursor):
    phase = period(now)
    day = now.date().isoformat()
    root = OUT / day / ("预采试算" if server.staged else "行情试算")
    if phase in ("上午", "下午"):
        return dict(current(day, server.staged, now), 展示="盘中试算", frame=-1, count=0)
    if phase == "开盘等待":
        return dict(展示=phase, 交易日=day, 明细=[], frame=-1, count=0)
    if phase == "午休":
        data = json.loads((root / "morning.json").read_bytes())
        if data["交易日"] != day or data["预采"] != server.staged or data["时段"] != "上午":
            raise ValueError("午间快照不匹配")
        return dict(data, 展示="午休 · 上午快照", frame=-1, count=0)
    replay = server.replay
    path = root / "loop.json"
    if path.exists() and not (server.day == day and getattr(server, "tiers", False)):
        stamp = (day, path.stat().st_mtime_ns)
        cache = getattr(server, "archive", None)
        if not cache or cache[0] != stamp:
            frames_today = json.loads(path.read_bytes())
            if not frames_today or any(
                r["交易日"] != day
                or r["预采"] != server.staged
                or r["时段"] not in ("上午", "下午")
                for r in frames_today
            ):
                raise ValueError("归档不匹配")
            cache = (stamp, frames_today)
            server.archive = cache
        replay = cache[1]
    if not replay:
        replay = [recorded(server.day, server.staged)]
    idx = cursor % len(replay)
    return dict(replay[idx], 展示=phase + " · 历史回放", frame=idx, count=len(replay))


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        url = urlsplit(self.path)
        if self.headers.get("Host") not in (
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        ):
            return self.send_error(403)
        if url.path == "/api/frame":
            try:
                params = parse_qs(url.query)
                mode = params.get("frame", ["peak"])[0]
                if params.get("auto") == ["1"]:
                    payload = automatic(self.server, datetime.now(TZ), int(mode))
                    return self.send_json(payload)
                if mode == "live":
                    s = current(self.server.day, self.server.staged, datetime.now(TZ))
                    frame = -1
                elif mode == "peak" and not self.server.replay:
                    s = recorded(self.server.day, self.server.staged)
                    frame = 0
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
            file = "index.html" if url.path in ("/", "/live") else url.path.removeprefix("/")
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
    p.add_argument("--tiers", type=Path, help="指定分级历史回放 JSON")
    args = p.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.day = args.day
    server.staged = not args.formal_pcf
    server.replay = (
        frames(Engine(args.day, server.staged))
        if (ROOT / "evidence" / f"{args.day}-scan.jsonl").exists()
        else []
    )
    server.tiers = bool(args.tiers)
    if args.tiers:
        server.replay = json.loads(args.tiers.read_text())
        if not server.replay or any(
            s["交易日"] != args.day or s["预采"] != server.staged or not s.get("分级采集")
            for s in server.replay
        ):
            p.error("分级回放日期或模式不符")
    print(f"http://127.0.0.1:{args.port}/" + ("" if server.replay else "live"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
