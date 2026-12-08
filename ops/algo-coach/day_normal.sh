#!/bin/bash
# Day normal: restart launcher in day mode — exactly 1 worker, cloud backend.
# Run via cron at 08:00 (as ubuntu user, uses sudo for root ops).
#
# 2026-10-12: 白天不再停 worker。窗口外(08:00-24:00)留 1 个 worker 走云端 API
# (DeepSeek 的 Anthropic 兼容端点)，不占本机 CPU；夜间 00:00-08:00 才跑本地 Ollama。
# 关掉云端恢复老行为：COACH_CLOUD_ENABLED=0，或 touch /opt/algo-coach/.no_cloud。

LOG=/opt/algo-coach/parallel.log
PIDFILE=/opt/algo-coach/parallel.pid
LOCKFILE=/opt/algo-coach/parallel.lock

exec 200>"$LOCKFILE"
flock -n 200 || { echo "$(date): day_normal already running, exiting"; exit 0; }

echo "$(date): === Day Normal: restart in day mode ===" | tee -a "$LOG"

# Kill existing workers and launcher
sudo pkill -f "python3.*worker\.py" 2>/dev/null || true
sudo pkill -f "parallel_worker" 2>/dev/null || true
sleep 3
sudo pkill -9 -f "python3.*worker\.py" 2>/dev/null || true
sudo pkill -9 -f "parallel_worker" 2>/dev/null || true

# Release the flock before backgrounding the launcher — otherwise the launcher
# inherits fd 200 and holds the lock forever, blocking every future cron restart.
exec 200>&-

# Start auto-scaling launcher (day mode by default)
cd /opt/algo-coach
sudo nohup /usr/bin/python3 parallel_worker.py >> "$LOG" 2>&1 &
NEW_PID=$!
echo $NEW_PID > "$PIDFILE"

echo "$(date): Started launcher PID $NEW_PID (day mode, cloud backend, 1 worker)" | tee -a "$LOG"
