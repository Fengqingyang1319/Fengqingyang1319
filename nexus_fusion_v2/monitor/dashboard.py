"""
涅克萨斯融合交易系统 - 监控面板
提供实时状态查询和控制接口
"""

import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


class Dashboard:
    """系统监控面板"""

    def __init__(self):
        self._status = {
            "running": False,
            "mode": "paper",
            "start_time": None,
            "signals_generated": 0,
            "trades_executed": 0,
            "open_positions": 0,
            "last_signal_time": None,
            "last_trade_time": None,
            "errors": [],
        }

    def update_status(self, **kwargs):
        """更新状态"""
        self._status.update(kwargs)

    def get_status(self) -> dict:
        """获取当前状态"""
        return {
            **self._status,
            "uptime": str(datetime.now() - self._status["start_time"]) if self._status["start_time"] else "N/A",
            "timestamp": datetime.now().isoformat(),
        }

    def print_status(self):
        """打印当前状态"""
        s = self.get_status()
        lines = [
            "=" * 50,
            "  NEXUS 融合交易系统 - 运行状态",
            "=" * 50,
            f"  运行状态: {'运行中' if s['running'] else '已停止'}",
            f"  模式: {s['mode']}",
            f"  运行时间: {s['uptime']}",
            f"  信号生成: {s['signals_generated']}",
            f"  交易执行: {s['trades_executed']}",
            f"  持仓数量: {s['open_positions']}",
            f"  最近信号: {s['last_signal_time'] or 'N/A'}",
            f"  最近交易: {s['last_trade_time'] or 'N/A'}",
            "=" * 50,
        ]
        print("\n".join(lines))

    def add_error(self, error: str):
        """添加错误记录"""
        self._status["errors"].append({
            "time": datetime.now().isoformat(),
            "message": error,
        })
        if len(self._status["errors"]) > 100:
            self._status["errors"] = self._status["errors"][-50:]

    def get_recent_errors(self, limit: int = 10) -> list:
        """获取最近的错误"""
        return self._status["errors"][-limit:]