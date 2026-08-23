#!/usr/bin/env python3
"""Server酱（微信）告警推送模块

用法:
    from auto_trading.notifier import send_alert, send_daily_summary

    send_alert("熔断触发", "日亏损$150超限$79，系统进入BLOCKED状态", level="CRITICAL")
    send_daily_summary("v4.1每日报告已生成", "推荐3标的，熔断覆盖已生效")

配置:
    system_config.json → notification.sendkey
    或环境变量 SERVERCHAN_SENDKEY

Server酱文档: https://sct.ftqq.com/
"""

from __future__ import annotations

import json
import os
import logging
import time
from datetime import datetime
from typing import Optional

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYSTEM_CONFIG_PATH = os.path.join(PROJECT_ROOT, "system_config.json")

logger = logging.getLogger("auto_trading.notifier")

# 防刷屏：同title 30分钟内不重复推
_last_push_ts: dict[str, float] = {}
PUSH_COOLDOWN_SEC = 1800


def _load_sendkey() -> Optional[str]:
    """从system_config.json或环境变量读取SendKey"""
    # 1. 环境变量优先
    env_key = os.environ.get("SERVERCHAN_SENDKEY", "")
    if env_key:
        return env_key

    # 2. system_config.json
    try:
        with open(SYSTEM_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        key = cfg.get("notification", {}).get("sendkey", "")
        if key:
            return key
    except Exception:
        pass

    return None


def _is_quiet_hours() -> bool:
    """检查当前是否在静默时段（凌晨1-7点）"""
    try:
        with open(SYSTEM_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        qh = cfg.get("notification", {}).get("quiet_hours", {})
        if not qh:
            return False
        start_h = int(qh.get("start", "01:00").split(":")[0])
        end_h = int(qh.get("end", "07:00").split(":")[0])
        now_h = datetime.now().hour
        return start_h <= now_h < end_h
    except Exception:
        return False


def send_alert(title: str, desp: str, level: str = "WARNING") -> bool:
    """发送Server酱告警推送

    Args:
        title: 消息标题（最长32字符）
        desp: 消息内容（Markdown格式，最长32KB）
        level: CRITICAL / WARNING / INFO

    Returns:
        True=推送成功, False=失败或跳过
    """
    sendkey = _load_sendkey()
    if not sendkey:
        logger.debug(f"[NOTIFIER] 无SendKey，跳过推送: {title}")
        return False

    # 静默时段只推CRITICAL
    if _is_quiet_hours() and level != "CRITICAL":
        logger.debug(f"[NOTIFIER] 静默时段，跳过{level}推送: {title}")
        return False

    # 防刷屏
    now = time.time()
    cooldown_key = f"{title}_{level}"
    last = _last_push_ts.get(cooldown_key, 0)
    if (now - last) < PUSH_COOLDOWN_SEC:
        logger.debug(f"[NOTIFIER] 冷却中，跳过推送: {title}")
        return False

    # 加级别前缀
    level_emoji = {"CRITICAL": "🚨", "WARNING": "⚠️", "INFO": "ℹ️"}.get(level, "📢")
    full_title = f"{level_emoji} {title}"
    if len(full_title) > 32:
        full_title = full_title[:32]

    # 加时间戳
    full_desp = f"> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | {level}\n\n{desp}"

    api_url = f"https://sctapi.ftqq.com/{sendkey}.send"
    try:
        resp = requests.post(api_url, data={"title": full_title, "desp": full_desp}, timeout=10)
        result = resp.json()
        if result.get("code") == 0:
            _last_push_ts[cooldown_key] = now
            logger.info(f"[NOTIFIER] 推送成功: {title}")
            return True
        else:
            logger.warning(f"[NOTIFIER] 推送失败: {result}")
            return False
    except Exception as e:
        logger.warning(f"[NOTIFIER] 推送异常: {e}")
        return False


def send_daily_summary(title: str, summary: str) -> bool:
    """发送每日摘要推送（不受静默时段限制）"""
    return send_alert(title, summary, level="INFO")


def notify_circuit_breaker(reason: str, equity: float, loss: float, limit: float) -> bool:
    """熔断触发专用告警"""
    desp = f"""## 🛑 熔断触发

- **触发原因**: {reason}
- **当前权益**: ${equity:,.2f}
- **日亏损**: ${loss:,.2f}
- **日限额**: ${limit:,.2f}
- **状态**: BLOCKED (禁止开仓)
- **恢复条件**: 运行 trade_attribution.py 复盘 + 次日观察 day≥1

**系统已自动拦截所有下单信号，无需人工干预。**
"""
    return send_alert("熔断触发-BLOCKED", desp, level="CRITICAL")


def notify_stoploss_approaching(symbol: str, side: str, current: float, sl: float, pct: float) -> bool:
    """止损迫近告警"""
    desp = f"""## 🚨 止损迫近

- **标的**: {symbol} {side}
- **当前价**: ${current:.4f}
- **止损价**: ${sl:.4f}
- **剩余距离**: {pct*100:.1f}%

**建议立即决策：手动平 or 移动止损 or 加保证金**
"""
    return send_alert(f"止损迫近-{symbol}", desp, level="CRITICAL")


def notify_report_generated(report_path: str, recommendations: list) -> bool:
    """每日报告生成通知"""
    rec_text = "\n".join(f"- {r}" for r in recommendations) if recommendations else "- 无推荐标的（熔断或无信号通过）"
    desp = f"""## 📊 每日报告已生成

- **报告路径**: `{report_path}`
- **推荐标的**:
{rec_text}

请打开报告查看完整分析。
"""
    return send_daily_summary("v4.1每日报告已生成", desp)


def notify_tail_hedge(trigger: str, detail: str) -> bool:
    """尾部对冲触发告警"""
    desp = f"""## 🆘 尾部对冲触发

- **触发器**: {trigger}
- **详情**: {detail}

**系统已自动执行尾部对冲策略，请尽快确认。**
"""
    return send_alert(f"尾部对冲-{trigger}", desp, level="CRITICAL")


if __name__ == "__main__":
    # 测试推送
    print("测试Server酱推送...")
    ok = send_alert("系统测试", "这是一条来自全自动交易系统的测试消息，如果你收到了说明配置成功。", level="INFO")
    print(f"推送结果: {'成功' if ok else '失败（检查SendKey配置）'}")
