"""
涅克萨斯融合交易系统 - 告警推送模块
支持 Lark/飞书 Webhook、Telegram 推送
"""

import json
import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


class AlertManager:
    """告警推送管理器"""

    def __init__(self, config: dict):
        notify_cfg = config.get("notify", {})
        self.enabled = notify_cfg.get("enabled", True)
        self.lark_webhook = notify_cfg.get("lark_webhook", "")
        self.telegram_token = notify_cfg.get("telegram_bot_token", "")
        self.telegram_chat_id = notify_cfg.get("telegram_chat_id", "")

    async def send_trade_alert(self, action: str, symbol: str, details: str):
        """发送交易告警"""
        msg = f"📊 **交易信号**\n" \
              f"- 动作: {action}\n" \
              f"- 币种: {symbol}\n" \
              f"- 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n" \
              f"- 详情: {details}"
        await self._send(msg)

    async def send_stop_loss_alert(self, symbol: str, loss_pct: float, details: str):
        """发送止损告警"""
        msg = f"🛑 **止损触发**\n" \
              f"- 币种: {symbol}\n" \
              f"- 亏损: {loss_pct:.2%}\n" \
              f"- 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n" \
              f"- 详情: {details}"
        await self._send(msg)

    async def send_take_profit_alert(self, symbol: str, profit_pct: float, details: str):
        """发送止盈告警"""
        msg = f"✅ **止盈触发**\n" \
              f"- 币种: {symbol}\n" \
              f"- 盈利: {profit_pct:.2%}\n" \
              f"- 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n" \
              f"- 详情: {details}"
        await self._send(msg)

    async def send_daily_summary(self, summary: dict):
        """发送每日汇总"""
        msg = f"📈 **每日汇总** ({datetime.now().strftime('%Y-%m-%d')})\n" \
              f"- 总盈亏: {summary.get('total_pnl', 0):.2f} USDT\n" \
              f"- 胜率: {summary.get('win_rate', 0):.1%}\n" \
              f"- 盈亏比: {summary.get('profit_factor', 0):.2f}\n" \
              f"- 最大回撤: {summary.get('max_drawdown', 0):.2%}\n" \
              f"- 交易次数: {summary.get('trade_count', 0)}"
        await self._send(msg)

    async def send_risk_alert(self, alert_type: str, details: str):
        """发送风险告警"""
        msg = f"⚠️ **风险告警**\n" \
              f"- 类型: {alert_type}\n" \
              f"- 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n" \
              f"- 详情: {details}"
        await self._send(msg)

    async def send_sentiment_report(self, sentiment_data: dict):
        """发送情绪日报"""
        msg = f"🌡️ **情绪日报** ({datetime.now().strftime('%Y-%m-%d')})\n" \
              f"- 情绪: {sentiment_data.get('label', 'N/A')}\n" \
              f"- BTC涨跌: {sentiment_data.get('btc_change', 0):.2%}\n" \
              f"- Top100上涨: {sentiment_data.get('top100_up', 0):.0%}\n" \
              f"- 周期阶段: {sentiment_data.get('cycle_phase', 'N/A')}\n" \
              f"- 方向: {sentiment_data.get('direction', 'N/A')}"
        await self._send(msg)

    async def _send(self, message: str):
        """发送消息"""
        if not self.enabled:
            return

        if self.lark_webhook:
            await self._send_lark(message)

        if self.telegram_token and self.telegram_chat_id:
            await self._send_telegram(message)

    async def _send_lark(self, message: str):
        """发送飞书消息"""
        try:
            import aiohttp
            payload = {
                "msg_type": "interactive",
                "card": {
                    "header": {
                        "title": {"tag": "plain_text", "content": "Nexus 交易系统"},
                        "template": "blue",
                    },
                    "elements": [
                        {"tag": "markdown", "content": message.replace("\n", "\n\n")}
                    ],
                },
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(self.lark_webhook, json=payload) as resp:
                    if resp.status != 200:
                        logger.error(f"飞书推送失败: {resp.status}")
        except Exception as e:
            logger.error(f"飞书推送异常: {e}")

    async def _send_telegram(self, message: str):
        """发送 Telegram 消息"""
        try:
            import aiohttp
            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            payload = {
                "chat_id": self.telegram_chat_id,
                "text": message,
                "parse_mode": "Markdown",
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload) as resp:
                    if resp.status != 200:
                        logger.error(f"Telegram 推送失败: {resp.status}")
        except Exception as e:
            logger.error(f"Telegram 推送异常: {e}")