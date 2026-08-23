"""
涅克萨斯融合交易系统 - 方向判定引擎
三重确认（道氏理论 + EMA21 + 多周期联立）
"""

import logging
from dataclasses import dataclass
from enum import Enum

import numpy as np

logger = logging.getLogger(__name__)


class Direction(Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    NEUTRAL = "NEUTRAL"


@dataclass
class DirectionResult:
    """方向判定结果"""
    direction: Direction
    score: int          # -1 ~ +2
    dow_trend: str      # 道氏趋势：bullish / bearish / neutral
    ema_signal: str     # EMA21 信号：bullish / bearish / neutral
    resonance: bool     # 双信号共振
    details: str


class DirectionEngine:
    """
    方向判定引擎
    三重确认：日线 + 4H + 1H 三级联立，道氏 + EMA21 双信号共振
    Hard Rule: 只做一个方向
    """

    def __init__(self, config: dict):
        self.config = config
        self.ema_period = config.get("indicators", {}).get("ema_period", 21)

    def evaluate(self, indicator_data_daily: dict, indicator_data_4h: dict,
                 indicator_data_1h: dict) -> DirectionResult:
        """
        多周期联立方向判定

        Args:
            indicator_data_daily: 日线指标数据
            indicator_data_4h: 4H 指标数据
            indicator_data_1h: 1H 指标数据

        Returns:
            DirectionResult: 方向判定结果
        """
        # 日线方向判定 (权重最高)
        daily_result = self._evaluate_single_tf(indicator_data_daily, "日线")
        # 4H 方向判定
        h4_result = self._evaluate_single_tf(indicator_data_4h, "4H")
        # 1H 方向判定
        h1_result = self._evaluate_single_tf(indicator_data_1h, "1H")

        # 三级联立投票
        votes = {
            Direction.LONG: 0,
            Direction.SHORT: 0,
            Direction.NEUTRAL: 0,
        }
        votes[daily_result["direction"]] += 2  # 日线权重 2
        votes[h4_result["direction"]] += 1
        votes[h1_result["direction"]] += 1

        # 确定最终方向
        final_direction = max(votes, key=votes.get)
        if votes[final_direction] < 3:  # 需要至少 3 票
            final_direction = Direction.NEUTRAL

        # 道氏趋势
        dow_trend = daily_result["dow_trend"]

        # EMA 信号
        ema_signal = daily_result["ema_signal"]

        # 共振检查
        resonance = daily_result["resonance"]

        # 方向分
        if final_direction == Direction.LONG:
            score = 2
        elif final_direction == Direction.SHORT:
            score = 2
        else:
            score = -1

        return DirectionResult(
            direction=final_direction,
            score=score,
            dow_trend=dow_trend,
            ema_signal=ema_signal,
            resonance=resonance,
            details=f"方向={final_direction.value} (日线×2 + 4H + 1H), "
                    f"道氏={dow_trend}, EMA={ema_signal}, 共振={resonance}",
        )

    def _evaluate_single_tf(self, indicator_data: dict, tf_name: str) -> dict:
        """单周期方向评估"""
        closes = indicator_data.get("closes")
        highs = indicator_data.get("highs")
        lows = indicator_data.get("lows")
        ema = indicator_data.get("ema21")

        if closes is None or len(closes) < 20:
            return {
                "direction": Direction.NEUTRAL,
                "dow_trend": "neutral",
                "ema_signal": "neutral",
                "resonance": False,
            }

        # ─── 道氏理论 ───
        dow_trend = self._dow_trend(highs, lows)

        # ─── EMA21 确认 ───
        if ema is not None and not np.isnan(ema[-1]):
            ema_signal = "bullish" if closes[-1] > ema[-1] else "bearish"
        else:
            ema_signal = "neutral"

        # ─── 双信号共振 ───
        if dow_trend == "bullish" and ema_signal == "bullish":
            direction = Direction.LONG
            resonance = True
        elif dow_trend == "bearish" and ema_signal == "bearish":
            direction = Direction.SHORT
            resonance = True
        else:
            direction = Direction.NEUTRAL
            resonance = False

        return {
            "direction": direction,
            "dow_trend": dow_trend,
            "ema_signal": ema_signal,
            "resonance": resonance,
        }

    @staticmethod
    def _dow_trend(highs: np.ndarray, lows: np.ndarray) -> str:
        """
        道氏理论趋势判定
        higher_highs + higher_lows → bullish
        lower_highs + lower_lows → bearish
        否则 → neutral
        """
        n = len(highs)
        if n < 20:
            return "neutral"

        window = max(3, n // 6)

        # 找最近3个高点
        h_segments = []
        l_segments = []
        for i in range(3):
            start = n - (3 - i) * window
            end = n - (2 - i) * window if i < 2 else n
            start = max(0, start)
            h_segments.append(np.max(highs[start:end]))
            l_segments.append(np.min(lows[start:end]))

        higher_highs = h_segments[0] < h_segments[1] < h_segments[2]
        higher_lows = l_segments[0] < l_segments[1] < l_segments[2]
        lower_highs = h_segments[0] > h_segments[1] > h_segments[2]
        lower_lows = l_segments[0] > l_segments[1] > l_segments[2]

        if higher_highs and higher_lows:
            return "bullish"
        elif lower_highs and lower_lows:
            return "bearish"
        else:
            return "neutral"