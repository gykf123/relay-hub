#!/usr/bin/env bash
# Relay Hub 启动脚本 (幂等: 已在运行则跳过)
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN="$DIR/.cache/run"
mkdir -p "$RUN"

# 依赖兜底
python3 -c "import flask, requests" 2>/dev/null || pip3 install -q flask requests 2>/dev/null || pip3 install -q --break-system-packages flask requests

# 代码变更检测: mtime 变化则热重启
STAMP="$RUN/code.stamp"
CUR=$(stat -c %Y "$DIR/relay_hub.py" 2>/dev/null || echo 0)
OLD=$(cat "$STAMP" 2>/dev/null || echo "")
if [ "$CUR" != "$OLD" ] && [ -n "$OLD" ]; then
  for pid in $(pgrep -f "relay_hub.py serve" 2>/dev/null); do
    case "$(ps -o args= -p "$pid" 2>/dev/null)" in
      *python*relay_hub.py\ serve*) kill "$pid" 2>/dev/null ;;
    esac
  done
  sleep 1
  echo "[start.sh] 检测到代码更新, 重启面板"
fi
echo "$CUR" > "$STAMP"

PORT="${PORT:-8080}"
if ! curl -s -m 3 -o /dev/null "http://127.0.0.1:$PORT/"; then
  setsid -f nohup python3 "$DIR/relay_hub.py" serve --host 0.0.0.0 --port "$PORT" \
    >> "$RUN/panel.log" 2>&1 < /dev/null &
  echo "[start.sh] 面板已拉起: http://0.0.0.0:$PORT"
else
  echo "[start.sh] 面板已在运行"
fi
exit 0
