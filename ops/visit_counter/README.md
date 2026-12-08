# XMUOJ 累计访问次数计数器

页脚那行「本站累计访问 N 次」的数据来源。

## 口径

一次访问 = **主站 SPA 入口页面加载**：nginx access log 里 `GET` + `200`，
路径不是 `/api` `/static` `/public` `/coach` `/admin` `/tc` `/PixelTyper` `/bonnke`
`/AITeaching` `/backup` `/.well-known`，也不带文件扩展名；排除内网 IP（判题机心跳）
和常见爬虫 UA。**SPA 内部路由切换不计**（日志里看不到，也不新增前端埋点）。

按自然日累加。历史从 **2019-11-07** 起（本机 nginx 归档日志的最早一天）。

## 文件

| 路径 | 作用 |
|---|---|
| `/home/ubuntu/visit_counter/update_visits.py` | 统计脚本 |
| `/etc/cron.d/xmuoj-visits` | 每 10 分钟增量跑一次（root） |
| `/OnlineJudgeDeploy/data/backend/public/visits/visits.json` | 对外 JSON：`{"pv", "since", "through", "updated_at"}` |
| `/OnlineJudgeDeploy/data/backend/public/visits/daily.json` | 每日计数（审计用） |
| `/var/log/xmuoj-visits.log` | 最近一次运行日志 |

对外 URL：`https://xmuoj.com/public/visits/visits.json`（nginx `location /public`，
容器内 `/data/public/visits/`，宿主 `/OnlineJudgeDeploy/data/backend/public/visits/`）。

## 常用命令

```bash
# 增量（cron 每 10 分钟自动跑）
sudo python3 /home/ubuntu/visit_counter/update_visits.py

# 全量重算（扫所有归档，约 5 分钟）
sudo python3 /home/ubuntu/visit_counter/update_visits.py --backfill

# 看当前总数
curl -s https://xmuoj.com/public/visits/visits.json
```

## 坑

- 2026 年起的日志每段前多一个 `\`（nginx.conf 写成 `\$remote_addr`）⇒ 脚本**先去反斜杠再匹配**；
  早期版本先匹配后去反斜杠，导致 2026 年日志全部漏算（已修）。
- 日志没有记录 Host/端口，**staging（7777）的访问也会被算进去**（量极小，可接受）。
- 按日去重 vs 按次：当前口径是**次数**（每次打开页面算 1 次），不是独立人数。

## 2026-09-23/24 高计数说明

回填后发现这两天单日 22,661 / 15,516，查 UA 是 **`load-test/2.0`、`load-test/3.0`**（考前压测，
同一 IP 同秒重复几百次，打 `/problem` 和 `/`）⇒ 已把 `load-test|jmeter|locust|yisouspider|…`
加入爬虫/压测 UA 排除列表，并重算历史。
