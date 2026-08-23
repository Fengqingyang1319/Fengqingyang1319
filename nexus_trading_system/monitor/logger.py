"""
涅克萨斯融合交易系统 - 日志与复盘模块
"""

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Optional

logger = logging.getLogger(__name__)


class TradeLogger:
    """交易日志与复盘"""

    def __init__(self, log_dir: str = "./logs"):
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self.trades: list[dict] = []
        self.daily_stats: dict = {}

    def log_trade(self, trade: dict):
        """记录一笔交易"""
        trade["timestamp"] = datetime.now().isoformat()
        self.trades.append(trade)

        # 写入文件
        date_str = datetime.now().strftime("%Y-%m-%d")
        log_file = os.path.join(self.log_dir, f"trades_{date_str}.jsonl")
        with open(log_file, "a") as f:
            f.write(json.dumps(trade, ensure_ascii=False) + "\n")

    def log_signal(self, signal_data: dict):
        """记录信号"""
        signal_data["timestamp"] = datetime.now().isoformat()
        date_str = datetime.now().strftime("%Y-%m-%d")
        log_file = os.path.join(self.log_dir, f"signals_{date_str}.jsonl")
        with open(log_file, "a") as f:
            f.write(json.dumps(signal_data, ensure_ascii=False) + "\n")

    def log_error(self, error_type: str, details: str):
        """记录错误"""
        error = {
            "timestamp": datetime.now().isoformat(),
            "type": error_type,
            "details": details,
        }
        date_str = datetime.now().strftime("%Y-%m-%d")
        log_file = os.path.join(self.log_dir, f"errors_{date_str}.jsonl")
        with open(log_file, "a") as f:
            f.write(json.dumps(error, ensure_ascii=False) + "\n")

    def get_daily_summary(self, date: str = None) -> dict:
        """获取每日汇总"""
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        log_file = os.path.join(self.log_dir, f"trades_{date}.jsonl")
        if not os.path.exists(log_file):
            return {"date": date, "trade_count": 0, "total_pnl": 0, "win_rate": 0, "profit_factor": 0, "max_drawdown": 0}

        trades = []
        with open(log_file) as f:
            for line in f:
                try:
                    trades.append(json.loads(line.strip()))
                except json.JSONDecodeError:
                    continue

        if not trades:
            return {"date": date, "trade_count": 0, "total_pnl": 0, "win_rate": 0, "profit_factor": 0, "max_drawdown": 0}

        pnl_values = [t.get("pnl", 0) for t in trades]
        total_pnl = sum(pnl_values)
        wins = [p for p in pnl_values if p > 0]
        losses = [p for p in pnl_values if p < 0]
        win_rate = len(wins) / len(pnl_values) if pnl_values else 0

        total_profit = sum(wins) if wins else 0
        total_loss = abs(sum(losses)) if losses else 0
        profit_factor = total_profit / total_loss if total_loss > 0 else float("inf")

        # 最大回撤
        cumulative = 0
        peak = 0
        max_dd = 0
        for pnl in pnl_values:
            cumulative += pnl
            peak = max(peak, cumulative)
            dd = (peak - cumulative) / peak if peak > 0 else 0
            max_dd = max(max_dd, dd)

        return {
            "date": date,
            "trade_count": len(trades),
            "total_pnl": total_pnl,
            "win_rate": win_rate,
            "profit_factor": profit_factor if profit_factor != float("inf") else 999,
            "max_drawdown": max_dd,
            "wins": len(wins),
            "losses": len(losses),
        }

    def get_recent_trades(self, days: int = 7) -> list[dict]:
        """获取最近 N 天的交易记录"""
        trades = []
        for i in range(days):
            date = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
            log_file = os.path.join(self.log_dir, f"trades_{date}.jsonl")
            if os.path.exists(log_file):
                with open(log_file) as f:
                    for line in f:
                        try:
                            trades.append(json.loads(line.strip()))
                        except json.JSONDecodeError:
                            continue
        return trades