#!/bin/bash
ATS="/Users/elonemusk/Desktop/自动化交易系统"
LOG="$ATS/logs/price_monitor_stderr.log"
TRIGGER_DIR="$ATS/logs/trigger_captures"
mkdir -p "$TRIGGER_DIR"

echo "[trigger_watch] 启动触发监控 · $(date '+%Y-%m-%d %H:%M:%S')"
echo "[trigger_watch] 监控日志: $LOG"
echo "[trigger_watch] 截图目录: $TRIGGER_DIR"
echo "[trigger_watch] 关键词: 进入区间=True / AUTO_EXEC / 自动执行 / ORDER_PLACED"

# 记录上次读到的行数，只看新增行
LAST_LINE=$(wc -l < "$LOG" 2>/dev/null || echo 0)

while true; do
    sleep 30  # 每30秒检查一次
    CURRENT_LINE=$(wc -l < "$LOG" 2>/dev/null || echo 0)
    if [ "$CURRENT_LINE" -le "$LAST_LINE" ]; then
        continue
    fi
    
    # 读取新增行
    NEW_LINES=$(tail -n +$((LAST_LINE + 1)) "$LOG" 2>/dev/null)
    LAST_LINE=$CURRENT_LINE
    
    # 检查触发关键词
    if echo "$NEW_LINES" | grep -qE '进入区间=True|AUTO_EXEC|自动执行|ORDER_PLACED|PLACE_ORDER|下单成功|bitget.*order'; then
        TS=$(date '+%Y%m%d_%H%M%S')
        echo "[trigger_watch] 🚨 检测到触发！时间=$(date '+%Y-%m-%d %H:%M:%S')"
        echo "[trigger_watch] 触发日志:"
        echo "$NEW_LINES" | grep -E '进入区间=True|AUTO_EXEC|自动执行|ORDER_PLACED|PLACE_ORDER|下单成功|bitget.*order'
        
        # 截图 dashboard（用 curl 抓取页面快照）
        curl -s "http://localhost:8092/api/state" > "$TRIGGER_DIR/state_${TS}.json" 2>/dev/null
        curl -s "http://localhost:8092/" > "$TRIGGER_DIR/page_${TS}.html" 2>/dev/null
        
        # 记录触发事件
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] TRIGGERED" > "$TRIGGER_DIR/trigger_${TS}.txt"
        echo "$NEW_LINES" >> "$TRIGGER_DIR/trigger_${TS}.txt"
        
        echo "[trigger_watch] 截图已保存: $TRIGGER_DIR/trigger_${TS}.txt"
        
        # 系统通知
        osascript -e "display notification \"检测到交易触发！请查看 dashboard\" with title \"🚨 交易触发\" subtitle \"$(date '+%H:%M:%S')\"" 2>/dev/null
    fi
    
    # 也检查熔断解除
    if echo "$NEW_LINES" | grep -qE '熔断.*解除|CB_RESET|circuit.*reset'; then
        TS=$(date '+%Y%m%d_%H%M%S')
        echo "[trigger_watch] ✅ 熔断已解除 · $(date '+%Y-%m-%d %H:%M:%S')"
        osascript -e "display notification \"熔断已解除，可恢复交易\" with title \"✅ 熔断解除\"" 2>/dev/null
    fi
done
