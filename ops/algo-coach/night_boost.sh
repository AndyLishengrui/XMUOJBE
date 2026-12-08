#!/bin/bash
# Night boost: restart launcher (cloud mode since 2026-11-18)
# Run via cron at 00:00 (as ubuntu user, uses sudo for root ops).
#
# 2026-11-18 起算法教练全天走免费云端 API（AMD 优先 / 付费 DeepSeek 兜底），
# 本地 Ollama 停用；00:00 的 cron 仍保留，作用只是重启一次 launcher。

LOG=/opt/algo-coach/parallel.log
PIDFILE=/opt/algo-coach/parallel.pid
LOCKFILE=/opt/algo-coach/parallel.lock

exec 200>"$LOCKFILE"
flock -n 200 || { echo "$(date): night_boost already running, exiting"; exit 0; }

echo "$(date): === Night Boost: restart in cloud mode ===" | tee -a "$LOG"

# Kill existing workers and launcher
sudo pkill -f "python3.*worker\.py" 2>/dev/null || true
sudo pkill -f "parallel_worker" 2>/dev/null || true
sleep 3
sudo pkill -9 -f "python3.*worker\.py" 2>/dev/null || true
sudo pkill -9 -f "parallel_worker" 2>/dev/null || true

# Release the flock before backgrounding the launcher — otherwise the launcher
# inherits fd 200 and holds the lock forever, blocking every future cron restart.
exec 200>&-

# Start launcher in cloud mode
cd /opt/algo-coach
sudo nohup /usr/bin/python3 parallel_worker.py --day >> "$LOG" 2>&1 &
NEW_PID=$!
echo $NEW_PID > "$PIDFILE"

echo "$(date): Started launcher PID $NEW_PID (cloud mode, 1 worker)" | tee -a "$LOG"
