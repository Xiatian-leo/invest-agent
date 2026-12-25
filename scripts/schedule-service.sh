#!/bin/bash
# invest_agent 调度服务的起停脚本（macOS LaunchAgent）
#
# 语义（用户约定）：
#   start    立即运行 invest schedule，并注册开机/登录自启；崩溃由 launchd 自动拉起
#   stop     停止进程，并取消自启——下次开机不再跟随，直到再次 start
#   status   查看注册与运行状态
#   log      跟踪输出（默认看最近 30 行，可传行数：log 100）
#
# 路径从脚本自身位置推导，换机器克隆后同样可用（需先建好 .venv）。
# 注意：服务运行期间别再手动跑 invest schedule，会双实例、发两份报告。
set -euo pipefail

LABEL="com.xiatian.investagent.schedule"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="$HOME/Library/Logs/invest-agent"
LOG="$LOG_DIR/schedule.log"

write_plist() {
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${ROOT}/.venv/bin/invest</string>
    <string>schedule</string>
  </array>
  <key>WorkingDirectory</key><string>${ROOT}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>StandardOutPath</key><string>${LOG}</string>
  <key>StandardErrorPath</key><string>${LOG}</string>
</dict>
</plist>
EOF
}

case "${1:-}" in
  start)
    [ -x "$ROOT/.venv/bin/invest" ] || { echo "先建虚拟环境：python3 -m venv .venv && .venv/bin/pip install -e \".[dev]\""; exit 1; }
    write_plist
    launchctl unload "$PLIST" 2>/dev/null || true   # 幂等：清掉旧注册再加载
    launchctl load "$PLIST"
    echo "已启动并注册开机自启（stop 之前一直保持）。日志：$LOG"
    echo "跟踪输出：$0 log"
    ;;
  stop)
    launchctl unload "$PLIST" 2>/dev/null || true
    echo "已停止，并取消开机自启。下次想跑再执行：$0 start"
    ;;
  restart)
    "$0" stop
    "$0" start
    ;;
  status)
    info="$(launchctl list | grep "$LABEL" || true)"
    if [ -n "$info" ]; then
      echo "$info" | awk '{if ($1=="-") print "已注册（开机自启）；进程暂时不在，launchd 会自动拉起。最近退出码：" $2; else print "运行中：PID " $1 "。最近退出码：" $2}'
    else
      echo "未注册：既没有在运行，也不会自启。"
    fi
    ;;
  log)
    [ -f "$LOG" ] || { echo "还没有日志（服务可能没跑过）：$LOG"; exit 1; }
    tail -n "${2:-30}" -f "$LOG"
    ;;
  *)
    echo "用法：$0 start|stop|restart|status|log [行数]"
    exit 2
    ;;
esac
