"""
涅克萨斯融合交易系统 - 四维评分系统
总分 = 情绪分 + 周期分 + 方向分 + 结构分
总分 < 0 → 硬性禁止开仓
"""

import logging
from dataclasses import dataclass, field
from enum import Enum

import numpy as np

from .sentiment_gate import SentimentResult
from .cycle_detector import CycleResult, CyclePhase
from .direction_engine import DirectionResult, Direction

logger = logging.getLogger(__name__)


class SignalLevel(Enum):
    STRONG_BUY = "STRONG_BUY"
    BUY = "BUY"
    WEAK_BUY = "WEAK_BUY"
    NO_TRADE = "NO_TRADE"


@dataclass
class SignalResult:
    """四维评分结果"""
    total_score: float
    sentiment_score: int
    cycle_score: int
    direction_score: int
    structure_score: float
    level: SignalLevel
    allow_trade: bool
    can_heavy_position: bool
    details: str
    # 子模块结果
    sentiment: SentimentResult = None
    cycle: CycleResult = None
    direction: DirectionResult = None


class SignalEngine:
    """
    四维评分系统
    核心规则：总分 < 0 → 硬性禁止任何突破入场
    """

    def __init__(self, config: dict):
        sig_cfg = config.get("signal", {})
        self.strong_buy_threshold = sig_cfg.get("strong_buy_threshold", 4)
        self.buy_threshold = sig_cfg.get("buy_threshold", 2)
        self.weak_buy_threshold = sig_cfg.get("weak_buy_threshold", 0)

    def evaluate(self, sentiment: SentimentResult, cycle: CycleResult,
                 direction: DirectionResult, indicator_data: dict) -> SignalResult:
        """
        四维评分

        Args:
            sentiment: 情绪闸门结果
            cycle: 周期检测结果
            direction: 方向判定结果
            indicator_data: 技术指标数据 (用于结构分析)

        Returns:
            SignalResult: 综合评分结果
        """
        sentiment_score = sentiment.score if sentiment else 0
        cycle_score = cycle.score if cycle else 0
        direction_score = direction.score if direction else 0
        structure_score = self._calc_structure_score(indicator_data, cycle, direction)

        total_score = sentiment_score + cycle_score + direction_score + structure_score

        # 分级
        if total_score >= self.strong_buy_threshold:
            level = SignalLevel.STRONG_BUY
            allow_trade = True
            can_heavy_position = True
        elif total_score >= self.buy_threshold:
            level = SignalLevel.BUY
            allow_trade = True
            can_heavy_position = False
        elif total_score >= self.weak_buy_threshold:
            level = SignalLevel.WEAK_BUY
            allow_trade = True
            can_heavy_position = False
        else:
            level = SignalLevel.NO_TRADE
            allow_trade = False
            can_heavy_position = False

        return SignalResult(
            total_score=total_score,
            sentiment_score=sentiment_score,
            cycle_score=cycle_score,
            direction_score=direction_score,
            structure_score=structure_score,
            level=level,
            allow_trade=allow_trade,
            can_heavy_position=can_heavy_position,
            details=f"总分={total_score:.1f} (情绪{sentiment_score}+周期{cycle_score}+"
                    f"方向{direction_score}+结构{structure_score:.1f}) → {level.value}",
            sentiment=sentiment,
            cycle=cycle,
            direction=direction,
        )

    def _calc_structure_score(self, indicator_data: dict, cycle: CycleResult,
                               direction: DirectionResult) -> float:
        """
        结构分计算
        - 突破前有放量确认 → +1
        - 缠论 3买/3卖 结构验证 → +1
        - 假突破/双底结构 → +1 (回调模式)
        - 价格在密集成交区附近 → +1
        """
        score = 0.0

        closes = indicator_data.get("closes")
        volumes = indicator_data.get("volumes")

        if closes is None or volumes is None or len(closes) < 20:
            return 0.0

        # 放量确认
        if len(volumes) >= 20:
            avg_vol_20 = np.mean(volumes[-20:])
            if volumes[-1] > avg_vol_20 * 1.5:
                score += 1.0
                logger.debug("结构分+1: 放量确认")

        # 双底结构 (W底)
        if self._check_double_bottom(closes):
            score += 1.0
            logger.debug("结构分+1: 双底结构")

        # 价格在密集成交区附近 (布林带收窄)
        bb_upper = indicator_data.get("bb_upper")
        bb_lower = indicator_data.get("bb_lower")
        if bb_upper is not None and bb_lower is not None:
            if not np.isnan(bb_upper[-1]) and not np.isnan(bb_lower[-1]):
                bb_width = (bb_upper[-1] - bb_lower[-1]) / closes[-1]
                if bb_width < 0.05:  # 布林带宽度 < 5%
                    score += 0.5
                    logger.debug("结构分+0.5: 布林带收窄")

        # 缠论结构简化版：回踩不破前低 (3买)
        if direction and direction.direction == Direction.LONG:
            if self._check_pullback_not_break_low(closes):
                score += 0.5
                logger.debug("结构分+0.5: 回踩不破前低")

        return score

    @staticmethod
    def _check_double_bottom(closes: np.ndarray) -> bool:
        """简化的双底检测"""
        n = len(closes)
        if n < 20:
            return False
        half = n // 2
        first_half = closes[:half]
        second_half = closes[half:]

        min1 = np.min(first_half)
        min2 = np.min(second_half)

        # 两个低点接近 (偏差 < 2%)
        if abs(min1 - min2) / max(min1, min2) < 0.02:
            # 中间有反弹
            if np.max(closes) > min(min1, min2) * 1.03:
                return True
        return False

    @staticmethod
    def _check_pullback_not_break_low(closes: np.ndarray) -> bool:
        """检查回踩是否不破前低"""
        n = len(closes)
        if n < 10:
            return False
        recent_low = np.min(closes[-5:])
        prev_low = np.min(closes[-10:-5])
        return recent_low > prev_low