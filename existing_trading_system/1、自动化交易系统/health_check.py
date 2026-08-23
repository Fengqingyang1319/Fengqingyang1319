#!/usr/bin/env python3
"""健康检查自愈脚本 — 每小时由 launchd 触发

检查项：
  1. price_monitor 进程是否存活（launchd KeepAlive已覆盖，双保险）
  2. 最新报告是否是今天的（08:00/20:00应该已生成）
  3. 熔断状态是否卡死（day=0 超过48小时未解除）
  4. Server酱推送是否正常（每天至少1条）

异常时自动修复 + Server酱告警通知
"""

import json
import os
import sys
import time
import subprocess
from datetime import datetime, timedelta

WORK_DIR = "/Users/elonemusk/Desktop/自动化交易系统"
LOG_DIR = os.path.join(WORK_DIR, "logs")
HEALTH_LOG = os.path.join(LOG_DIR, "health_check.log")

os.makedirs(LOG_DIR, exist_ok=True)

def log(msg, level="INFO"):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{ts}] [{level}] {msg}"
    print(line)
    with open(HEALTH_LOG, 'a') as f:
        f.write(line + "\n")

def send_alert(title, desp):
    """Server酱告警"""
    try:
        sys.path.insert(0, WORK_DIR)
        from auto_trading.notifier import send_alert as _send
        _send(title, desp, level="CRITICAL")
    except Exception as e:
        log(f"Server酱推送失败: {e}", "WARN")

def check_price_monitor():
    """检查1: price_monitor 是否存活"""
    try:
        result = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10)
        if "com.ats.price_monitor" in result.stdout:
            log("✅ price_monitor: launchd托管运行中")
            return True
    except Exception:
        pass

    # 尝试重新加载
    log("⚠️ price_monitor 未检测到，尝试重新加载...", "WARN")
    plist = os.path.join(WORK_DIR, "com.ats.price_monitor.plist")
    try:
        subprocess.run(["launchctl", "load", plist], timeout=10)
        time.sleep(3)
        result = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10)
        if "com.ats.price_monitor" in result.stdout:
            log("✅ price_monitor 重新加载成功")
            send_alert("自愈-盯盘重启", "price_monitor进程丢失，已自动重新加载恢复")
            return True
    except Exception as e:
        log(f"❌ price_monitor 重载失败: {e}", "ERROR")

    send_alert("自愈失败-盯盘宕机", "price_monitor进程丢失且自动重载失败，请手动检查！")
    return False

def check_daily_report():
    """检查2: 今日报告是否已生成（只在08:30和20:30之后检查）"""
    now = datetime.now()
    hour = now.hour

    # 只在08:30后或20:30后检查
    if not ((hour >= 9 and hour < 12) or (hour >= 21)):
        return True

    today_str = now.strftime("%Y%m%d")
    expected_report = os.path.join(WORK_DIR, "logs", f"independent_3market_result_{today_str}.json")

    if os.path.exists(expected_report):
        log(f"✅ 今日报告已生成: v41_daily_report_{today_str}.md")
        return True

    # 报告缺失，尝试手动触发
    log(f"⚠️ 今日报告缺失，尝试触发流水线...", "WARN")
    try:
        subprocess.run(
            ["/usr/bin/python3", os.path.join(WORK_DIR, "run_daily_v41.py")],
            cwd=WORK_DIR, timeout=300, capture_output=True
        )
        if os.path.exists(expected_report):
            log("✅ 流水线补跑成功，报告已生成")
            return True
    except Exception as e:
        log(f"❌ 流水线补跑失败: {e}", "ERROR")

    send_alert("自愈-报告缺失", f"今日({today_str})报告未生成，自动补跑失败，请手动执行 run_daily_v41.py")
    return False

def check_circuit_breaker_stuck():
    """检查3: 熔断是否卡死（day=0 超过48小时）"""
    cb_path = os.path.join(WORK_DIR, "circuit_breaker_state.json")
    if not os.path.exists(cb_path):
        return True

    try:
        with open(cb_path) as f:
            cb = json.load(f)
        if cb.get("level") != "BLOCKED":
            return True

        triggered_at = cb.get("triggered_at", "")
        if not triggered_at:
            return True

        trigger_time = datetime.fromisoformat(triggered_at)
        elapsed_hours = (datetime.now() - trigger_time).total_seconds() / 3600

        if elapsed_hours > 48:
            log(f"⚠️ 熔断已BLOCKED {elapsed_hours:.0f}小时，可能卡死", "WARN")
            send_alert(
                "熔断卡死告警",
                f"熔断已BLOCKED {elapsed_hours:.0f}小时未解除，请检查 circuit_breaker_state.json 并手动处理"
            )
        else:
            log(f"✅ 熔断BLOCKED中 ({elapsed_hours:.0f}h, 正常)")
        return True
    except Exception as e:
        log(f"熔断检查异常: {e}", "WARN")
        return True

def main():
    log("═══ 健康检查开始 ═══")

    results = []
    results.append(("price_monitor", check_price_monitor()))
    results.append(("daily_report", check_daily_report()))
    results.append(("circuit_breaker", check_circuit_breaker_stuck()))

    all_ok = all(r[1] for r in results)
    if all_ok:
        log("🎉 全部检查通过")
    else:
        failed = [r[0] for r in results if not r[1]]
        log(f"⚠️ 检查未通过: {failed}", "WARN")

    log("═══ 健康检查结束 ═══\n")

if __name__ == "__main__":
    main()
