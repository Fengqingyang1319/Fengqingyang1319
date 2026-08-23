#!/bin/bash
ATS="/Users/elonemusk/Desktop/自动化交易系统"
LOG="$ATS/logs/price_monitor_stderr.log"
LA="$HOME/Library/LaunchAgents"
LAST_ALERT=$(grep -cE 'ALERT.*MANUAL|ALERT.*REJECT' "$LOG" 2>/dev/null || echo 0)
echo "[watch_guard] 启动 $(date '+%Y-%m-%d %H:%M:%S')  init_alerts=$LAST_ALERT"
while true; do
    sleep 60
    # health 1: price_monitor 存活
    if ! pgrep -f "自动化交易系统.*price_monitor" > /dev/null 2>&1; then
        echo "[watch_guard] ⚠️ price_monitor 掉线，重启 $(date '+%Y-%m-%d %H:%M:%S')"
        launchctl bootout "gui/501" "$LA/com.ats.price_monitor.plist" 2>/dev/null
        sleep 1
        launchctl bootstrap "gui/501" "$LA/com.ats.price_monitor.plist" 2>/dev/null
        osascript -e "display notification \"price_monitor 已自动重启\" with title \"🔧 监控自愈\"" 2>/dev/null
    fi
    # health 2: 新告警 → 系统弹窗
    CUR=$(grep -cE 'ALERT.*MANUAL|ALERT.*REJECT' "$LOG" 2>/dev/null || echo 0)
    if [ "$CUR" -gt "$LAST_ALERT" ]; then
        NEW=$(grep -E 'ALERT.*MANUAL|ALERT.*REJECT' "$LOG" 2>/dev/null | tail -n $((CUR - LAST_ALERT)))
        SYM=$(echo "$NEW" | grep -oE '🔔 [A-Z/]+' | head -1 | sed 's/🔔 //')
        TYPE="到价提醒"
        [ -z "$SYM" ] && SYM="交易"
        echo "[watch_guard] 🔔 新告警 $SYM $(date '+%Y-%m-%d %H:%M:%S')"
        osascript -e "display notification \"$SYM 已进入入场区间，请手工下单\" with title \"🔔 $TYPE\" subtitle \"Bitget 登录手动执行\" sound name \"Glass\"" 2>/dev/null
        LAST_ALERT=$CUR
    fi
done
