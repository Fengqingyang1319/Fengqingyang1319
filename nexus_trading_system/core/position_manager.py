"""
涅克萨斯融合交易系统 - 持仓管理引擎
三段式止盈 + 保本单 + 滚仓控制
"""

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


class PositionStage(Enum):
    """持仓阶段"""
    STAGE_1_BREAKEVEN = "保本阶段"       # 浮盈 3% → 保本单
    STAGE_2_RUNNING = "让利润奔跑"        # 不移动止损
    STAGE_3_PARTIAL_TP = "分批止盈"       # 平仓50% + 移动止损
    ROLLING = "滚仓中"
    CLOSED = "已平仓"


@dataclass
class PositionState:
    """持仓状态"""
    symbol: str
    direction: str          # LONG / SHORT
    entry_price: float
    current_price: float
    stop_loss: float
    take_profit: float
    position_size: float
    unrealized_pnl_pct: float
    stage: PositionStage
    can_roll: bool
    can_partial_close: bool


@dataclass
class PositionAction:
    """持仓管理动作"""
    action_type: str        # move_stop / partial_close / full_close / roll / hold
    new_stop_loss: Optional[float] = None
    close_ratio: Optional[float] = None
    roll_amount: Optional[float] = None
    reason: str = ""


class PositionManager:
    """
    持仓管理引擎
    三段式止盈 + 保本单 + 滚仓
    """

    def __init__(self, config: dict):
        pos_cfg = config.get("position", {})
        self.breakeven_threshold = pos_cfg.get("breakeven_threshold", 0.03)
        self.take_profit_ratio = pos_cfg.get("take_profit_ratio", 0.5)
        self.roll_profit_threshold = pos_cfg.get("roll_profit_threshold", 0.20)
        self.roll_max_ratio = pos_cfg.get("roll_max_ratio", 0.5)
        self.roll_adx_threshold = pos_cfg.get("roll_adx_threshold", 30)

        # 活跃持仓
        self._positions: dict[str, PositionState] = {}

    def update_position(self, symbol: str, entry_price: float, direction: str,
                        position_size: float, stop_loss: float, take_profit: float,
                        current_price: float):
        """注册或更新持仓"""
        unrealized_pnl = (current_price - entry_price) / entry_price
        if direction == "SHORT":
            unrealized_pnl = -unrealized_pnl

        self._positions[symbol] = PositionState(
            symbol=symbol,
            direction=direction,
            entry_price=entry_price,
            current_price=current_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            position_size=position_size,
            unrealized_pnl_pct=unrealized_pnl,
            stage=PositionStage.STAGE_1_BREAKEVEN,
            can_roll=False,
            can_partial_close=False,
        )

    def remove_position(self, symbol: str):
        """移除持仓"""
        self._positions.pop(symbol, None)

    def get_position(self, symbol: str) -> Optional[PositionState]:
        """获取持仓状态"""
        return self._positions.get(symbol)

    def evaluate(self, symbol: str, current_price: float, indicator_data: dict) -> PositionAction:
        """
        评估持仓管理动作

        Args:
            symbol: 交易对
            current_price: 当前价格
            indicator_data: 技术指标数据 (用于趋势反转判断)

        Returns:
            PositionAction: 持仓管理动作
        """
        pos = self._positions.get(symbol)
        if pos is None:
            return PositionAction(action_type="hold", reason="无持仓")

        # 更新持仓状态
        pos.current_price = current_price
        if pos.direction == "LONG":
            unrealized_pnl = (current_price - pos.entry_price) / pos.entry_price
        else:
            unrealized_pnl = (pos.entry_price - current_price) / pos.entry_price
        pos.unrealized_pnl_pct = unrealized_pnl

        # ─── 止损检查 ───
        if self._check_stop_loss(pos, current_price):
            pos.stage = PositionStage.CLOSED
            return PositionAction(
                action_type="full_close",
                reason=f"触发止损：价格={current_price:.2f}，止损={pos.stop_loss:.2f}",
            )

        # ─── 趋势反转检查 ───
        if self._check_trend_reversal(pos, indicator_data):
            pos.stage = PositionStage.CLOSED
            return PositionAction(
                action_type="full_close",
                reason=f"趋势反转：EMA21失守或道氏高低点破坏",
            )

        # ─── 阶段 1: 保本单 ───
        if pos.stage == PositionStage.STAGE_1_BREAKEVEN:
            if unrealized_pnl >= self.breakeven_threshold:
                pos.stage = PositionStage.STAGE_2_RUNNING
                return PositionAction(
                    action_type="move_stop",
                    new_stop_loss=pos.entry_price,
                    reason=f"保本单：浮盈{unrealized_pnl:.1%} >= {self.breakeven_threshold:.0%}，止损移至开仓价",
                )
            return PositionAction(action_type="hold", reason="等待浮盈达到保本阈值")

        # ─── 阶段 2: 让利润奔跑 ───
        if pos.stage == PositionStage.STAGE_2_RUNNING:
            # 检查是否达到止盈目标
            if current_price >= pos.take_profit:
                pos.stage = PositionStage.STAGE_3_PARTIAL_TP
                return PositionAction(
                    action_type="partial_close",
                    close_ratio=self.take_profit_ratio,
                    new_stop_loss=pos.entry_price + (current_price - pos.entry_price) * 0.3,
                    reason=f"分批止盈：达到大结构目标{pos.take_profit:.2f}，平仓{self.take_profit_ratio:.0%}",
                )

            # 滚仓条件检查
            if self._check_roll_condition(pos, indicator_data):
                pos.stage = PositionStage.ROLLING
                roll_amount = min(pos.position_size * self.roll_max_ratio,
                                  pos.position_size * unrealized_pnl * 0.3)
                return PositionAction(
                    action_type="roll",
                    roll_amount=roll_amount,
                    reason=f"滚仓：浮盈{unrealized_pnl:.1%} > {self.roll_profit_threshold:.0%}，ADX确认",
                )

            return PositionAction(action_type="hold", reason="让利润奔跑，不移动止损")

        # ─── 阶段 3: 分批止盈后 ───
        if pos.stage == PositionStage.STAGE_3_PARTIAL_TP:
            if self._check_trend_reversal(pos, indicator_data):
                pos.stage = PositionStage.CLOSED
                return PositionAction(
                    action_type="full_close",
                    reason=f"趋势反转信号，清仓剩余仓位",
                )
            return PositionAction(action_type="hold", reason="持有剩余仓位，等待趋势反转信号")

        # ─── 滚仓中 ───
        if pos.stage == PositionStage.ROLLING:
            return PositionAction(action_type="hold", reason="滚仓中，三笔委托内打满后躺平")

        return PositionAction(action_type="hold", reason="持仓中")

    def _check_stop_loss(self, pos: PositionState, current_price: float) -> bool:
        """检查止损条件"""
        if pos.direction == "LONG":
            return current_price <= pos.stop_loss
        else:
            return current_price >= pos.stop_loss

    def _check_trend_reversal(self, pos: PositionState, indicator_data: dict) -> bool:
        """检查趋势反转"""
        closes = indicator_data.get("closes")
        ema = indicator_data.get("ema21")

        if closes is None or ema is None:
            return False

        if len(closes) < 5 or np.isnan(ema[-1]):
            return False

        # EMA21 失守
        if pos.direction == "LONG" and closes[-1] < ema[-1]:
            return True
        if pos.direction == "SHORT" and closes[-1] > ema[-1]:
            return True

        return False

    def _check_roll_condition(self, pos: PositionState, indicator_data: dict) -> bool:
        """检查滚仓条件"""
        # 浮盈 > 20%
        if pos.unrealized_pnl_pct < self.roll_profit_threshold:
            return False

        # ADX > 30
        adx = indicator_data.get("adx")
        if adx is not None:
            adx_valid = adx[~np.isnan(adx)]
            if len(adx_valid) > 0 and adx_valid[-1] < self.roll_adx_threshold:
                return False

        return True

    def get_all_positions(self) -> list[PositionState]:
        """获取所有持仓"""
        return list(self._positions.values())