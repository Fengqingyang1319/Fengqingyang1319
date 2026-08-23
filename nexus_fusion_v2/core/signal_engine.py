"""
Nexus Fusion v2.0 - Five-dimensional signal scoring engine

Fuses Nexus's original 4D scoring (sentiment + cycle + direction + structure)
with 三市场 v4.1's macro dimension (US stocks + gold + crypto cross-analysis).

Total score = sentiment + cycle + direction + structure + macro
- total >= 4 -> STRONG_BUY (allow heavy position)
- total >= 2 -> BUY
- total >= 0 -> WEAK_BUY
- total < 0 -> NO_TRADE (hard block, no breakout entry allowed)
"""

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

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
class MacroResult:
    """Three-market macro analysis result (produced by macro_analyzer).

    Cross-market linkage: US stocks + gold + crypto.
    This data contract is consumed by SignalEngine as the 5th dimension.
    """
    raw_score: float                  # raw macro composite score 0~10
    signal_score: Optional[int] = None  # mapped signal score -1 ~ +2
    label: str = ""                   # bull / bull_lean / sideways / bear_lean
    us_stocks_trend: str = ""         # up / down / sideways
    gold_trend: str = ""              # up / down / sideways
    crypto_trend: str = ""            # up / down / sideways
    fng: Optional[int] = None         # Fear & Greed index (carried for sentiment banding)
    details: str = ""


@dataclass
class SignalResult:
    """Five-dimensional scoring result."""
    total_score: float
    sentiment_score: float
    cycle_score: int
    direction_score: int
    structure_score: float
    macro_score: int
    level: SignalLevel
    allow_trade: bool
    can_heavy_position: bool
    details: str
    # Sub-module results
    sentiment: Optional[SentimentResult] = None
    cycle: Optional[CycleResult] = None
    direction: Optional[DirectionResult] = None
    macro: Optional[MacroResult] = None


class SignalEngine:
    """
    Five-dimensional signal scoring engine.

    Core hard rule: total_score < 0 -> hard block on any breakout entry.
    Merges Nexus 4D scoring with 三市场 v4.1 macro dimension.
    """

    def __init__(self, config: dict):
        sig_cfg = config.get("signal", {})
        self.strong_buy_threshold = sig_cfg.get("strong_buy_threshold", 4)
        self.buy_threshold = sig_cfg.get("buy_threshold", 2)
        self.weak_buy_threshold = sig_cfg.get("weak_buy_threshold", 0)

        # FNG banding config (new sentiment sub-component, sourced from macro_config)
        macro_cfg = config.get("macro_analysis", {})
        self.fng_bands = macro_cfg.get("fng_bands", {})
        self.macro_to_signal = macro_cfg.get("macro_to_signal", {})

    def evaluate(self, sentiment: SentimentResult, cycle: CycleResult,
                 direction: DirectionResult, macro_result: MacroResult,
                 indicator_data: dict) -> SignalResult:
        """
        Five-dimensional scoring.

        Args:
            sentiment: sentiment gate result (BTC change + Top100 breadth)
            cycle: cycle phase detection result
            direction: direction engine result (Dow theory + EMA21)
            macro_result: three-market macro analysis result (US stocks + gold + crypto)
            indicator_data: technical indicator data (used for structure analysis)

        Returns:
            SignalResult: composite scoring result
        """
        # 1. Sentiment = sentiment_gate base + FNG banding (new)
        sentiment_score = self._calc_sentiment_score(sentiment, macro_result, indicator_data)

        # 2. Cycle score
        cycle_score = cycle.score if cycle else 0

        # 3. Direction score
        direction_score = direction.score if direction else 0

        # 4. Structure score (calculated internally)
        structure_score = self._calc_structure_score(indicator_data, cycle, direction)

        # 5. Macro score (three-market cross-analysis)
        macro_score = self._calc_macro_score(macro_result)

        total_score = (sentiment_score + cycle_score + direction_score
                       + structure_score + macro_score)

        # Grading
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
            macro_score=macro_score,
            level=level,
            allow_trade=allow_trade,
            can_heavy_position=can_heavy_position,
            details=(f"总分={total_score:.1f} (情绪{sentiment_score:.1f}+周期{cycle_score}+"
                     f"方向{direction_score}+结构{structure_score:.1f}+宏观{macro_score}) "
                     f"→ {level.value}"),
            sentiment=sentiment,
            cycle=cycle,
            direction=direction,
            macro=macro_result,
        )

    # ------------------------------------------------------------------
    # Dimension 1: Sentiment (BTC change + Top100 breadth + FNG banding)
    # ------------------------------------------------------------------
    def _calc_sentiment_score(self, sentiment: Optional[SentimentResult],
                              macro_result: Optional[MacroResult],
                              indicator_data: Optional[dict]) -> float:
        """Base score from sentiment_gate plus FNG banding (new in v2)."""
        base = float(sentiment.score) if sentiment else 0.0

        # FNG may be carried by macro_result or supplied via indicator_data
        fng = None
        if macro_result is not None and macro_result.fng is not None:
            fng = macro_result.fng
        elif indicator_data is not None:
            fng = indicator_data.get("fng")

        if fng is None or not self.fng_bands:
            return base

        return base + self._fng_band_score(fng)

    def _fng_band_score(self, fng: int) -> float:
        """Map FNG value to a band score using config (contrarian weighting)."""
        # Bands are ordered from extreme fear -> extreme greed by ascending max.
        for band_name in ("extreme_fear", "fear", "neutral", "greed", "extreme_greed"):
            band = self.fng_bands.get(band_name)
            if not band:
                continue
            max_val = band.get("max")
            if max_val is not None and fng <= max_val:
                return float(band.get("score", 0.0))
        # Above every band ceiling -> extreme greed fallback.
        return float(self.fng_bands.get("extreme_greed", {}).get("score", -0.2))

    # ------------------------------------------------------------------
    # Dimension 5: Macro (three-market cross-analysis)
    # ------------------------------------------------------------------
    def _calc_macro_score(self, macro_result: Optional[MacroResult]) -> int:
        """Map macro analysis to a signal score (-1 ~ +2)."""
        if macro_result is None:
            return 0
        # Prefer the score already mapped by macro_analyzer.
        if macro_result.signal_score is not None:
            return int(macro_result.signal_score)

        # Fallback: map raw_score using configured thresholds.
        raw = macro_result.raw_score if macro_result.raw_score is not None else 0.0
        m = self.macro_to_signal
        if raw >= m.get("bull_threshold", 7.0):
            return 2
        if raw >= m.get("bull_lean_threshold", 5.5):
            return 1
        if raw >= m.get("sideways_threshold", 3.5):
            return 0
        return -1

    # ------------------------------------------------------------------
    # Dimension 4: Structure (volume + double bottom + BB squeeze + pullback)
    # ------------------------------------------------------------------
    def _calc_structure_score(self, indicator_data: dict, cycle: Optional[CycleResult],
                              direction: Optional[DirectionResult]) -> float:
        """
        Structure score:
        - volume confirmation -> +1
        - double bottom (W) -> +1
        - BB squeeze -> +0.5
        - pullback not breaking prior low (3-buy) -> +0.5
        """
        score = 0.0

        closes = indicator_data.get("closes")
        volumes = indicator_data.get("volumes")

        if closes is None or volumes is None or len(closes) < 20:
            return 0.0

        # Volume confirmation
        if len(volumes) >= 20:
            avg_vol_20 = np.mean(volumes[-20:])
            if volumes[-1] > avg_vol_20 * 1.5:
                score += 1.0
                logger.debug("结构分+1: 放量确认")

        # Double bottom (W pattern)
        if self._check_double_bottom(closes):
            score += 1.0
            logger.debug("结构分+1: 双底结构")

        # BB squeeze
        bb_upper = indicator_data.get("bb_upper")
        bb_lower = indicator_data.get("bb_lower")
        if bb_upper is not None and bb_lower is not None:
            if not np.isnan(bb_upper[-1]) and not np.isnan(bb_lower[-1]):
                bb_width = (bb_upper[-1] - bb_lower[-1]) / closes[-1]
                if bb_width < 0.05:  # bandwidth < 5%
                    score += 0.5
                    logger.debug("结构分+0.5: 布林带收窄")

        # Simplified 缠论 3-buy: pullback does not break prior low
        if direction and direction.direction == Direction.LONG:
            if self._check_pullback_not_break_low(closes):
                score += 0.5
                logger.debug("结构分+0.5: 回踩不破前低")

        return score

    @staticmethod
    def _check_double_bottom(closes: np.ndarray) -> bool:
        """Simplified double-bottom detection."""
        n = len(closes)
        if n < 20:
            return False
        half = n // 2
        first_half = closes[:half]
        second_half = closes[half:]

        min1 = np.min(first_half)
        min2 = np.min(second_half)

        # Two lows are close (deviation < 2%)
        if abs(min1 - min2) / max(min1, min2) < 0.02:
            # Bounce in between
            if np.max(closes) > min(min1, min2) * 1.03:
                return True
        return False

    @staticmethod
    def _check_pullback_not_break_low(closes: np.ndarray) -> bool:
        """Check whether the pullback holds above the prior low."""
        n = len(closes)
        if n < 10:
            return False
        recent_low = np.min(closes[-5:])
        prev_low = np.min(closes[-10:-5])
        return recent_low > prev_low
