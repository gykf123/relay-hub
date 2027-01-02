#!/usr/bin/env bash
# Relay Hub 保活启动脚本 (幂等 + 代码变更自动热重启, 沙箱唤醒时由平台自动执行)
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN="$DIR/.cache/run"
mkdir -p "$RUN"

# 0) 依赖兜底: Flask / requests 缺失时静默补装
python3 -c "import flask, requests" 2>/dev/null || pip3 install -q --break-system-packages flask requests 2>/dev/null || pip3 install -q flask requests

# 代码变更检测: relay_hub.py 的 mtime 与记录不符 → 重启全部面板实例
# (沙箱唤醒/敲门触发本脚本时, 新版本代码自动生效, 无需重新发布)
STAMP="$RUN/code.stamp"
CUR=$(stat -c %Y "$DIR/relay_hub.py" 2>/dev/null || echo 0)
OLD=$(cat "$STAMP" 2>/dev/null || echo "")
if [ "$CUR" != "$OLD" ]; then
  if [ -n "$OLD" ]; then
    # 只杀 python 面板进程 (pkill -f 会误杀命令行里含同字样的调用方 shell)
    for pid in $(pgrep -f "relay_hub.py serve" 2>/dev/null); do
      case "$(ps -o args= -p "$pid" 2>/dev/null)" in
        *python*relay_hub.py\ serve*) kill "$pid" 2>/dev/null ;;
      esac
    done
    sleep 1
    echo "[start.sh] 检测到代码更新, 重启面板实例"
  fi
  echo "$CUR" > "$STAMP"
fi

# 1) 面板 :18080 (正式站, 走 Cloudflare 隧道)
if ! curl -s -m 3 -o /dev/null http://127.0.0.1:18080/; then
  RELAY_HUB_AUTH="${RELAY_HUB_AUTH:-}" \
    setsid -f nohup python3 "$DIR/relay_hub.py" serve --host 127.0.0.1 --port 18080 \
    >> "$RUN/panel.log" 2>&1 < /dev/null &
  echo "[start.sh] 面板已拉起 (独立会话)"
else
  echo "[start.sh] 面板已在运行"
fi

# 2) 发布实例 :3000 (平台敲门链接走这里, 页面顶部有「前往正式站」跳转)
if ! curl -s -m 3 -o /dev/null http://127.0.0.1:3000/; then
  RELAY_HUB_AUTH="${RELAY_HUB_AUTH:-}" \
    setsid -f nohup python3 "$DIR/relay_hub.py" serve --host 0.0.0.0 --port 3000 \
    >> "$RUN/panel-3000.log" 2>&1 < /dev/null &
  echo "[start.sh] 发布实例已拉起 (独立会话)"
else
  echo "[start.sh] 发布实例已在运行"
fi

# 3) Cloudflare 命名隧道 (token 走环境变量, 单实例幂等)
#    --protocol http2: 强制走 TCP, 沙箱 UDP(QUIC) 网络抖动会掉线重连 → 重连窗口内 CF 502
if ! pgrep -f "cloudflared tunnel run" >/dev/null 2>&1; then
  TUNNEL_TOKEN="$(cat "$RUN/cf-tunnel-token.txt")" \
    setsid -f nohup "$DIR/cloudflared" tunnel --protocol http2 run \
    >> "$RUN/cf-tunnel.log" 2>&1 < /dev/null &
  echo "[start.sh] 隧道已拉起 (独立会话, http2)"
else
  echo "[start.sh] 隧道已在运行"
fi

# 3.5) 看门狗 (面板/隧道挂了自动拉起, 幂等)
if ! pgrep -f "relay-hub/watchdog.sh" >/dev/null 2>&1; then
  setsid -f nohup bash "$DIR/watchdog.sh" >> "$RUN/watchdog-boot.log" 2>&1 < /dev/null &
  echo "[start.sh] 看门狗已拉起 (独立会话)"
else
  echo "[start.sh] 看门狗已在运行"
fi

# 4) 清理: 杀掉其他残留的 start.sh 实例 (只匹配 bash 进程, 排除自身与父进程, 防误杀调用方)
for pid in $(pgrep -x bash 2>/dev/null); do
  [ "$pid" = "$$" ] && continue
  [ "$pid" = "$PPID" ] && continue
  ps -o args= -p "$pid" 2>/dev/null | grep -q "relay-hub/start.sh" && kill "$pid" 2>/dev/null
done

# 5) 退出, 不做前台阻塞 (服务已全部独立会话化, 不依赖包装进程存活)
exit 0
