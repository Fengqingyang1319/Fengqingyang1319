"""
涅克萨斯融合交易系统 - 资金管理模块
本金分份充值、提现规则、杠杆监控
"""

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)


class CapitalAction(Enum):
    WITHDRAW_ALL = "withdraw_all"
    WITHDRAW_HALF = "withdraw_half"
    RECHARGE = "recharge"
    SHUTDOWN = "shutdown"
    NONE = "none"


@dataclass
class PortionState:
    """单份资金状态"""
    index: int
    initial_amount: float
    current_equity: float
    realized_profit: float
    is_active: bool
    is_exhausted: bool


@dataclass
class CapitalDecision:
    """资金管理决策"""
    action: CapitalAction
    amount: float = 0.0
    reason: str = ""


class CapitalManager:
    """
    资金管理模块
    规则：
    - 本金分 5~10 份，每份独立充值
    - 亏完一份 → 自动充值下一份
    - 单份 3 倍 → 必须提现
    - 翻倍 → 提现 50%
    - 所有份数亏完 → 系统停机
    """

    def __init__(self, config: dict, risk_config: dict):
        cap_cfg = risk_config.get("capital", {})
        self.total_portions = cap_cfg.get("total_portions", 5)
        self.withdraw_3x = cap_cfg.get("withdraw_3x", True)
        self.withdraw_2x_ratio = cap_cfg.get("withdraw_2x_ratio", 0.5)

        self.portions: list[PortionState] = []
        self._current_portion_idx = 0

    def initialize(self, total_capital: float):
        """初始化资金分份"""
        portion_amount = total_capital / self.total_portions
        self.portions = [
            PortionState(
                index=i,
                initial_amount=portion_amount,
                current_equity=portion_amount if i == 0 else 0,
                realized_profit=0.0,
                is_active=(i == 0),
                is_exhausted=False,
            )
            for i in range(self.total_portions)
        ]
        self._current_portion_idx = 0
        logger.info(f"资金初始化：总额={total_capital:.2f}，分{self.total_portions}份，每份={portion_amount:.2f}")

    def get_active_portion(self) -> Optional[PortionState]:
        """获取当前活跃的份数"""
        for p in self.portions:
            if p.is_active and not p.is_exhausted:
                return p
        return None

    def get_total_equity(self) -> float:
        """获取总权益"""
        return sum(p.current_equity for p in self.portions)

    def get_total_realized_profit(self) -> float:
        """获取总已实现利润"""
        return sum(p.realized_profit for p in self.portions)

    def update_equity(self, current_equity: float):
        """更新当前活跃份数的权益"""
        portion = self.get_active_portion()
        if portion:
            portion.current_equity = current_equity

    def check_rules(self) -> CapitalDecision:
        """
        检查资金规则，返回资金管理决策

        规则：
        - 单份 3 倍 → 必须提现
        - 翻倍 (2x) → 提现 50%
        - 亏完 → 自动充值下一份
        - 全部亏完 → 停机
        """
        portion = self.get_active_portion()
        if portion is None:
            # 检查是否全部亏完
            all_exhausted = all(p.is_exhausted for p in self.portions)
            if all_exhausted:
                return CapitalDecision(
                    action=CapitalAction.SHUTDOWN,
                    reason="所有份数已亏完，系统停机，等待人工介入",
                )
            return CapitalDecision(action=CapitalAction.NONE, reason="无活跃份数")

        multiplier = portion.current_equity / portion.initial_amount if portion.initial_amount > 0 else 0

        # 3 倍提现
        if multiplier >= 3.0 and self.withdraw_3x:
            profit = portion.current_equity - portion.initial_amount
            portion.realized_profit += profit
            portion.is_exhausted = True
            logger.info(f"3倍提现：份数{portion.index}达到{multiplier:.1f}x，提现{profit:.2f}")
            return CapitalDecision(
                action=CapitalAction.WITHDRAW_ALL,
                amount=portion.current_equity,
                reason=f"份数{portion.index}做到{multiplier:.1f}倍，必须提现{portion.current_equity:.2f}",
            )

        # 2 倍提现 50%
        if multiplier >= 2.0 and self.withdraw_2x_ratio > 0:
            withdraw_amount = portion.current_equity * self.withdraw_2x_ratio
            portion.current_equity -= withdraw_amount
            portion.realized_profit += withdraw_amount - portion.initial_amount * self.withdraw_2x_ratio
            logger.info(f"2倍提现：份数{portion.index}达到{multiplier:.1f}x，提现50%={withdraw_amount:.2f}")
            return CapitalDecision(
                action=CapitalAction.WITHDRAW_HALF,
                amount=withdraw_amount,
                reason=f"份数{portion.index}翻倍，提现50%={withdraw_amount:.2f}",
            )

        # 亏完 → 充值下一份
        if portion.current_equity <= portion.initial_amount * 0.05:
            portion.is_exhausted = True
            next_idx = portion.index + 1
            if next_idx < self.total_portions:
                self.portions[next_idx].is_active = True
                self.portions[next_idx].current_equity = self.portions[next_idx].initial_amount
                self._current_portion_idx = next_idx
                logger.info(f"份数{portion.index}亏完，自动充值份数{next_idx}")
                return CapitalDecision(
                    action=CapitalAction.RECHARGE,
                    amount=self.portions[next_idx].initial_amount,
                    reason=f"份数{portion.index}亏完，自动充值份数{next_idx}",
                )
            else:
                return CapitalDecision(
                    action=CapitalAction.SHUTDOWN,
                    reason="所有份数已亏完，系统停机，等待人工介入",
                )

        return CapitalDecision(action=CapitalAction.NONE, reason="资金正常")

    def get_available_capital(self) -> float:
        """获取可用资金"""
        portion = self.get_active_portion()
        if portion:
            return portion.current_equity
        return 0.0