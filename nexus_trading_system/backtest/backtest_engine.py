"""
涅克萨斯融合交易系统 - 回测引擎
基于历史数据的策略回测与参数优化
"""

import logging
from dataclasses import dataclass
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class BacktestTrade:
    """回测交易记录"""
    entry_time: int
    exit_time: int
    symbol: str
    direction: str
    entry_price: float
    exit_price: float
    pnl: float
    pnl_pct: float
    exit_reason: str  # take_profit / stop_loss / trend_reversal


@dataclass
class BacktestResult:
    """回测结果"""
    total_trades: int
    wins: int
    losses: int
    win_rate: float
    total_pnl: float
    total_pnl_pct: float
    profit_factor: float
    max_drawdown: float
    sharpe_ratio: float
    avg_trade_pnl: float
    avg_win: float
    avg_loss: float
    trades: list[BacktestTrade]


class BacktestEngine:
    """回测引擎"""

    def __init__(self, config: dict):
        self.config = config
        self.trades: list[BacktestTrade] = []

    def run(self, signal_engine, entry_engine, risk_manager, position_manager,
            indicator_data: dict, symbol: str) -> BacktestResult:
        """
        运行回测

        Args:
            signal_engine: 信号引擎
            entry_engine: 入场引擎
            risk_manager: 风控模块
            position_manager: 持仓管理
            indicator_data: 历史K线指标数据
            symbol: 交易对

        Returns:
            BacktestResult
        """
        closes = indicator_data.get("closes")
        if closes is None or len(closes) < 100:
            return BacktestResult(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, [])

        self.trades = []
        position = None  # 当前持仓 {entry_price, entry_time, direction, stop_loss, take_profit}

        # 遍历每根K线
        for i in range(100, len(closes)):
            current_price = closes[i]

            # 构建当前切片数据
            slice_data = {
                k: v[max(0, i - 100):i + 1] if isinstance(v, np.ndarray) else v
                for k, v in indicator_data.items()
            }

            if position is None:
                # 无持仓 → 评估入场信号
                signal = signal_engine.evaluate(
                    sentiment=None,  # 回测中情绪数据不可用
                    cycle=None,
                    direction=None,
                    indicator_data=slice_data,
                )

                if signal.allow_trade:
                    entry = entry_engine._evaluate_breakout(
                        signal, slice_data, symbol
                    ) or entry_engine._evaluate_pullback(signal, slice_data, symbol)

                    if entry:
                        risk = risk_manager.assess(
                            symbol=symbol,
                            signal_level=signal.level.value,
                            entry_price=current_price,
                            stop_loss_price=entry.stop_loss,
                        )

                        if risk.approved:
                            position = {
                                "entry_price": current_price,
                                "entry_time": i,
                                "direction": entry.direction,
                                "stop_loss": entry.stop_loss,
                                "take_profit": entry.take_profit,
                            }
                            logger.debug(f"回测入场: {symbol} @ {current_price:.2f}")
            else:
                # 有持仓 → 检查出场条件
                exit_reason = None

                if position["direction"] == "LONG":
                    if current_price <= position["stop_loss"]:
                        exit_reason = "stop_loss"
                    elif current_price >= position["take_profit"]:
                        exit_reason = "take_profit"
                else:
                    if current_price >= position["stop_loss"]:
                        exit_reason = "stop_loss"
                    elif current_price <= position["take_profit"]:
                        exit_reason = "take_profit"

                # 趋势反转
                ema = slice_data.get("ema21")
                if ema is not None and not np.isnan(ema[-1]):
                    if position["direction"] == "LONG" and current_price < ema[-1]:
                        exit_reason = "trend_reversal"
                    elif position["direction"] == "SHORT" and current_price > ema[-1]:
                        exit_reason = "trend_reversal"

                if exit_reason:
                    pnl_pct = (current_price - position["entry_price"]) / position["entry_price"]
                    if position["direction"] == "SHORT":
                        pnl_pct = -pnl_pct

                    trade = BacktestTrade(
                        entry_time=position["entry_time"],
                        exit_time=i,
                        symbol=symbol,
                        direction=position["direction"],
                        entry_price=position["entry_price"],
                        exit_price=current_price,
                        pnl=pnl_pct * 1000,  # 假设 1000 USDT 仓位
                        pnl_pct=pnl_pct,
                        exit_reason=exit_reason,
                    )
                    self.trades.append(trade)
                    position = None

                    # 更新风险计数
                    if exit_reason == "stop_loss":
                        risk_manager.record_loss()

        return self._calculate_result()

    def _calculate_result(self) -> BacktestResult:
        """计算回测统计"""
        if not self.trades:
            return BacktestResult(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, [])

        pnl_values = [t.pnl for t in self.trades]
        wins = [p for p in pnl_values if p > 0]
        losses = [p for p in pnl_values if p < 0]

        total_pnl = sum(pnl_values)
        total_trades = len(self.trades)
        win_count = len(wins)
        loss_count = len(losses)
        win_rate = win_count / total_trades if total_trades > 0 else 0

        total_profit = sum(wins) if wins else 0
        total_loss = abs(sum(losses)) if losses else 0
        profit_factor = total_profit / total_loss if total_loss > 0 else float("inf")

        # 最大回撤
        cumulative = np.cumsum(pnl_values)
        peak = np.maximum.accumulate(cumulative)
        drawdown = (peak - cumulative) / np.where(peak > 0, peak, 1)
        max_dd = np.max(drawdown) if len(drawdown) > 0 else 0

        # 夏普比率
        avg_pnl = np.mean(pnl_values)
        std_pnl = np.std(pnl_values)
        sharpe = (avg_pnl / std_pnl * np.sqrt(252)) if std_pnl > 0 else 0

        return BacktestResult(
            total_trades=total_trades,
            wins=win_count,
            losses=loss_count,
            win_rate=win_rate,
            total_pnl=total_pnl,
            total_pnl_pct=total_pnl / 1000 * 100,
            profit_factor=profit_factor if profit_factor != float("inf") else 999,
            max_drawdown=max_dd,
            sharpe_ratio=sharpe,
            avg_trade_pnl=avg_pnl,
            avg_win=np.mean(wins) if wins else 0,
            avg_loss=np.mean(losses) if losses else 0,
            trades=self.trades,
        )