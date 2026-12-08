#!/usr/bin/env python3
"""XMUOJ 页脚「累计访问次数」计数器。

从 nginx access log 里统计**主站页面打开次数**（一次访问 = 一次 SPA 入口页面加载）：
  - 只认 GET + 200；
  - 路径排除 /api /static /public /coach /admin /tc /PixelTyper /bonnke
    /AITeaching /backup /.well-known，以及带扩展名的静态文件；
  - 排除内网地址（判题机心跳等）和常见爬虫 UA。

日志格式两代都兼容：2019~2023 是普通格式，2023 之后每段前面多一个反斜杠
（nginx.conf 里写成了 \$remote_addr），这里统一先去掉反斜杠。

用法：
  update_visits.py            增量（只扫最近 10 天的日志文件，每 10 分钟跑一次）
  update_visits.py --backfill 全量（扫所有归档，含 2019-11 起的 .gz）

产物（由现有 nginx `location /public` 直接对外提供）：
  /data/public/visits/visits.json  {"pv": 总数, "since": ..., "through": ..., "updated_at": ...}
  /data/public/visits/daily.json   {"2026-10-30": 1234, ...}   ← 审计用，日计数
"""
import glob
import gzip
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

LOG_DIR = "/OnlineJudgeDeploy/data/backend/log"
OUT_DIR = "/OnlineJudgeDeploy/data/backend/public/visits"
DAILY_PATH = os.path.join(OUT_DIR, "daily.json")
OUT_PATH = os.path.join(OUT_DIR, "visits.json")

INCREMENTAL_DAYS = 10

EXCLUDED_PREFIXES = (
    "/api", "/static", "/public", "/coach", "/admin", "/tc", "/PixelTyper",
    "/bonnke", "/AITeaching", "/backup", "/.well-known",
)

INTERNAL_RE = re.compile(
    r"^(10\.|127\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)"
)

# 只匹配明确的爬虫/命令行 UA：别用宽泛的 "bot"，会把 CUBOT 之类手机误杀
BOT_RE = re.compile(
    r"(googlebot|bingbot|yandex|baiduspider|duckduckbot|sogou|exabot|ia_archiver"
    r"|semrush|ahrefs|mj12bot|dotbot|petalbot|bytespider|headlesschrome|phantomjs"
    r"|slackbot|twitterbot|facebookexternalhit|python-requests|curl/|wget/"
    r"|go-http-client|scrapy|apache-httpclient|okhttp|java/|libwww|perl/|php/"
    # 2026-09-23/24 考前压测（同一 IP 同秒重复几百次，打 /problem 和 /）
    r"|load-test|jmeter|locust|yisouspider|wanscannerbot|scannerbot"
    r"|masscan|nmap|python/|node-fetch|githubcopilot|libredtail|deepseek-harness|user-agent:)",
    re.I,
)

_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
_day_cache = {}


def iso_day(raw):
    """'28/Oct/2026' -> '2026-10-28'，带缓存（计数的行才解析日期）。"""
    d = _day_cache.get(raw)
    if d is None:
        try:
            day, mon, year = raw.split("/")
            d = "%s-%02d-%02d" % (year, _MONTHS[mon], int(day))
        except (ValueError, KeyError):
            d = ""
        _day_cache[raw] = d
    return d


def iter_lines(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    if magic == b"\x1f\x8b":
        fh = gzip.open(path, "rt", encoding="utf-8", errors="replace")
    else:
        fh = open(path, "r", encoding="utf-8", errors="replace")
    with fh:
        for line in fh:
            yield line


def scan_file(path, counts):
    n = 0
    for line in iter_lines(path):
        # ⚠️ 必须先去反斜杠再预筛：2023 年后的日志每段前面都有 "\"，
        # 原样匹配 '"GET' / ' 200 ' 会一条都匹配不上（踩过）。
        if "\\" in line:
            line = line.replace("\\", "")
        # 便宜的预筛：绝大多数行（心跳、静态资源、POST）在这里就丢掉
        if '"GET' not in line or " 200 " not in line:
            continue
        parts = line.split()
        if len(parts) < 9:
            continue
        if parts[5] != '"GET' or parts[8] != "200":
            continue
        if len(parts) > 11 and parts[11] == '"-"':
            continue        # 空 UA（监控/内部脚本），不算访客
        req_path = parts[6].split("?", 1)[0]
        if req_path != "/" and "." in req_path:
            continue
        if req_path.startswith(EXCLUDED_PREFIXES):
            continue
        if INTERNAL_RE.match(parts[0]):
            continue
        if BOT_RE.search(line):
            continue
        day = iso_day(parts[3][1:].split(":", 1)[0])
        if not day:
            continue
        counts[day] = counts.get(day, 0) + 1
        n += 1
    return n


def load_daily():
    try:
        with open(DAILY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: int(v) for k, v in data.items()}
    except (IOError, ValueError):
        return {}


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    try:  # 与 /data 其它文件保持一致（脚本以 root 跑时）
        os.chown(path, 12000, 12003)
    except OSError:
        pass


def main():
    backfill = "--backfill" in sys.argv
    files = sorted(glob.glob(os.path.join(LOG_DIR, "nginx_access.log*")))
    if not files:
        sys.stderr.write("no access log found\n")
        return 1

    if not backfill:
        cutoff = datetime.now().timestamp() - INCREMENTAL_DAYS * 86400
        files = [p for p in files if os.path.getmtime(p) >= cutoff]

    daily = load_daily()
    fresh = {}
    for path in files:
        n = scan_file(path, fresh)
        sys.stderr.write("  %s: %d\n" % (os.path.basename(path), n))

    if backfill:
        # 全量：整体替换，丢掉旧状态下可能残留的脏日子
        daily = dict(fresh)
    else:
        # 增量：只覆盖最近的日子；历史日计数保留（取较大值，避免跨文件边界少算）
        for day, n in fresh.items():
            if n > daily.get(day, 0):
                daily[day] = n

    os.makedirs(OUT_DIR, exist_ok=True)
    write_json(DAILY_PATH, daily)
    total = sum(daily.values())
    days = sorted(daily)
    out = {
        "pv": total,
        "since": days[0] if days else "",
        "through": days[-1] if days else "",
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_json(OUT_PATH, out)
    sys.stderr.write("total pv=%d (since %s)\n" % (total, out["since"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
