"""
Nexus Fusion v2.0 - Three-mode entry engine

Merges Nexus's dual-mode entry (breakout + pullback) with 三市场 v4.1's
pullback confirmation, dual consecutive volume verification, and the
confirmation (稳仓 / stable position) mode.

Three entry modes:
1. BREAKOUT      - price breaks above recent high with volume confirmation (Nexus)
2. PULLBACK      - price pulls back to EMA21 / MA20 / support after initial breakout
                   (Nexus + 三市场 confirmation: within 2% of MA20 + rising lows)
3. CONFIRMATION  - 三市场 style: stable gate + dual consecutive volume increase
                   + MA alignment + RR >= 3:1 gate

Entry rules (from 三市场 v4.1):
- Stable position gate: 2 AND conditions + 1 OR condition must pass
- Breakout position: unified score >= 6.5
- Pullback confirmation: price within 2% of MA20 + rising lows pattern
- Dual volume check: current volume > 1.5x avg AND previous bar > 1.2x avg
- False breakout protection: if price breaks high then immediately reverses,
  lock the symbol for 24h
"""

import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import numpy as np

from .signal_engine import SignalResult
from .cycle_detector import CyclePhase
from .direction_engine import Direction

logger = logging.getLogger(__name__)


class EntryMode(Enum):
    BREAKOUT = "BREAKOUT"
    PULLBACK = "PULLBACK"
    CONFIRMATION = "CONFIRMATION"


@dataclass
class EntrySignal:
    """Entry signal produced by the entry engine."""
    symbol: str
    mode: EntryMode
    direction: str
    entry_price: float
    stop_loss: float
    take_profit: float
    rr_ratio: float
    confidence: float
    reason: str


class EntryEngine:
    """
    Three-mode entry engine.

    Scans a set of symbols and returns a list of EntrySignal. For each symbol
    the three mode evaluators are tried; the highest-confidence candidate wins
    (ties broken by priority BREAKOUT > PULLBACK > CONFIRMATION), so at most one
    entry is emitted per symbol.
    """

    def __init__(self, config: dict):
        bo_cfg = config.get("breakout_entry", {})
        pb_cfg = config.get("pullback_entry", {})
        sig_cfg = config.get("signal", {})
        sl_cfg = config.get("stop_loss", {})
        risk_cfg = config.get("risk", {})

        # Breakout mode
        self.lookback_bars = bo_cfg.get("lookback_bars", 20)
        self.volume_multiplier = bo_cfg.get("volume_multiplier", 1.5)
        self.prev_volume_multiplier = bo_cfg.get("prev_volume_multiplier", 1.2)

        # Pullback mode
        self.pullback_ma_deviation = pb_cfg.get("ma_deviation", 0.02)  # within 2% of MA20

        # 三市场 gates
        self.unified_score_threshold = sig_cfg.get("unified_score_threshold", 6.5)
        self.rr_min = sl_cfg.get("net_rr_min", 3.0)
        self.false_breakout_lock_hours = risk_cfg.get("false_breakout_lock_hours", 24)

        # False-breakout lock state: {symbol: unlock_epoch_seconds}
        self._locked_symbols: dict = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def generate_entries(self, symbols_data: dict, signal_results: dict) -> list:
        """
        Scan symbols and generate entry signals.

        Args:
            symbols_data: {symbol: indicator_data}
            signal_results: {symbol: SignalResult}

        Returns:
            list[EntrySignal]: at most one entry per symbol.
        """
        entries: list = []

        for symbol, indicator_data in symbols_data.items():
            if indicator_data is None:
                continue

            signal = signal_results.get(symbol)
            if signal is None or not signal.allow_trade:
                continue

            if self._is_locked(symbol):
                logger.debug(f"跳过假突破锁定交易对: {symbol}")
                continue

            candidates = []
            for evaluator in (self._evaluate_breakout,
                              self._evaluate_pullback,
                              self._evaluate_confirmation):
                sig = evaluator(symbol, signal, indicator_data)
                if sig is not None:
                    candidates.append(sig)

            if not candidates:
                continue

            # Highest confidence wins; ties broken by mode priority.
            priority = {EntryMode.BREAKOUT: 0, EntryMode.PULLBACK: 1,
                        EntryMode.CONFIRMATION: 2}
            candidates.sort(key=lambda s: (-s.confidence, priority.get(s.mode, 9)))
            entries.append(candidates[0])

        return entries

    # ------------------------------------------------------------------
    # Mode 1: Breakout entry (Nexus style + 三市场 unified-score gate)
    # ------------------------------------------------------------------
    def _evaluate_breakout(self, symbol: str, signal: SignalResult,
                           indicator_data: dict) -> Optional[EntrySignal]:
        """
        Breakout entry.

        Preconditions:
        - cycle phase in [CONSOLIDATION_END, UPTREND_START]
        - unified score (signal.total_score) >= 6.5
        - close breaks above the N-bar lookback high
        - dual volume check passes
        - false-breakout protection: pierced high that fails to hold -> 24h lock
        """
        cycle = signal.cycle
        if cycle is None or cycle.phase not in (
                CyclePhase.CONSOLIDATION_END, CyclePhase.UPTREND_START):
            return None

        # 三市场 unified-score gate for breakout positions
        if signal.total_score < self.unified_score_threshold:
            return None

        closes = indicator_data.get("closes")
        highs = indicator_data.get("highs")
        lows = indicator_data.get("lows")
        volumes = indicator_data.get("volumes")

        if closes is None or len(closes) < self.lookback_bars + 2:
            return None

        lookback_high = float(np.max(highs[-self.lookback_bars - 1:-1]))
        current_close = float(closes[-1])
        current_high = float(highs[-1])

        # False-breakout protection: intrabar high pierced the level but close
        # failed to hold above it -> lock symbol for 24h, no entry.
        if current_high > lookback_high and current_close <= lookback_high:
            self._lock_symbol(symbol, self.false_breakout_lock_hours)
            logger.info(
                f"假突破锁定{self.false_breakout_lock_hours}h: {symbol} "
                f"冲高{current_high:.6f} 未站稳{lookback_high:.6f}")
            return None

        # Genuine breakout: close above the lookback high.
        if current_close <= lookback_high:
            return None

        # Dual volume confirmation (current > 1.5x avg AND prev > 1.2x avg)
        if not self._dual_volume_check(volumes):
            logger.debug(f"突破未通过双量确认: {symbol}")
            return None

        # Stop / target with RR >= rr_min gate
        stop_loss = float(np.min(lows[-5:]))
        risk = current_close - stop_loss
        if risk <= 0:
            return None
        take_profit = current_close + risk * self.rr_min
        rr_ratio = self.rr_min

        return EntrySignal(
            symbol=symbol,
            mode=EntryMode.BREAKOUT,
            direction="LONG",
            entry_price=current_close,
            stop_loss=stop_loss,
            take_profit=take_profit,
            rr_ratio=rr_ratio,
            confidence=min(1.0, signal.total_score / 10.0),
            reason=(f"突破入场: 收盘{current_close:.6f}突破{self.lookback_bars}根高"
                    f"{lookback_high:.6f}, 双量确认, 统一分{signal.total_score:.1f}>="
                    f"{self.unified_score_threshold}"),
        )

    # ------------------------------------------------------------------
    # Mode 2: Pullback entry (Nexus + 三市场 confirmation)
    # ------------------------------------------------------------------
    def _evaluate_pullback(self, symbol: str, signal: SignalResult,
                           indicator_data: dict) -> Optional[EntrySignal]:
        """
        Pullback entry.

        Preconditions:
        - direction == LONG
        - cycle phase in [UPTREND_MID, UPTREND_LATE]
        - price within 2% of MA20 (三市场 pullback confirmation)
        - rising-lows pattern intact
        - RR >= rr_min
        """
        direction = signal.direction
        cycle = signal.cycle

        if direction is None or direction.direction != Direction.LONG:
            return None
        if cycle is None or cycle.phase not in (
                CyclePhase.UPTREND_MID, CyclePhase.UPTREND_LATE):
            return None

        closes = indicator_data.get("closes")
        lows = indicator_data.get("lows")
        highs = indicator_data.get("highs")
        if closes is None or len(closes) < 20:
            return None

        # MA20 (fallback to EMA21) for pullback proximity
        ma20 = indicator_data.get("ma20")
        if ma20 is None:
            ma20 = indicator_data.get("ema21")
        if ma20 is None or np.isnan(ma20[-1]):
            return None
        ma_val = float(ma20[-1])

        current_close = float(closes[-1])
        deviation = abs(current_close - ma_val) / ma_val
        if deviation > self.pullback_ma_deviation:
            return None

        # 三市场 rising-lows pattern
        if not self._rising_lows(lows):
            return None

        # Stop below support / target at recent high, RR gate
        stop_loss = float(np.min(lows[-10:])) * 0.995
        risk = current_close - stop_loss
        if risk <= 0:
            return None
        take_profit = float(np.max(highs[-20:]))
        if take_profit <= current_close:
            take_profit = current_close + risk * self.rr_min
        rr_ratio = (take_profit - current_close) / risk
        if rr_ratio < self.rr_min:
            return None

        return EntrySignal(
            symbol=symbol,
            mode=EntryMode.PULLBACK,
            direction="LONG",
            entry_price=current_close,
            stop_loss=stop_loss,
            take_profit=take_profit,
            rr_ratio=rr_ratio,
            confidence=min(1.0, signal.total_score / 10.0),
            reason=(f"回调入场: 价格距MA20 {deviation:.1%}, 低点抬高, "
                    f"RR={rr_ratio:.1f}>={self.rr_min}"),
        )

    # ------------------------------------------------------------------
    # Mode 3: Confirmation entry (三市场 稳仓 / stable position)
    # ------------------------------------------------------------------
    def _evaluate_confirmation(self, symbol: str, signal: SignalResult,
                               indicator_data: dict) -> Optional[EntrySignal]:
        """
        Confirmation entry (三市场 stable position).

        Preconditions:
        - stable gate passes (2 AND + 1 OR)
        - dual consecutive volume increase
        - MA alignment (price > EMA21 and EMA21 rising)
        - RR >= rr_min
        """
        # Stable position gate: 2 AND conditions + 1 OR condition
        if not self._check_stable_gate(signal):
            return None

        closes = indicator_data.get("closes")
        lows = indicator_data.get("lows")
        volumes = indicator_data.get("volumes")
        ema = indicator_data.get("ema21")

        if closes is None or len(closes) < 22:
            return None

        # Dual consecutive volume increase
        if not self._dual_volume_check(volumes):
            return None

        # MA alignment: price above EMA21 and EMA21 sloping up
        if ema is None or len(ema) < 5 or np.isnan(ema[-1]) or np.isnan(ema[-5]):
            return None
        current_close = float(closes[-1])
        ma_aligned = (current_close > float(ema[-1])) and (float(ema[-1]) > float(ema[-5]))
        if not ma_aligned:
            return None

        # Stop / target with RR >= rr_min gate
        stop_loss = float(np.min(lows[-10:]))
        risk = current_close - stop_loss
        if risk <= 0:
            return None
        take_profit = current_close + risk * self.rr_min
        rr_ratio = self.rr_min

        return EntrySignal(
            symbol=symbol,
            mode=EntryMode.CONFIRMATION,
            direction="LONG",
            entry_price=current_close,
            stop_loss=stop_loss,
            take_profit=take_profit,
            rr_ratio=rr_ratio,
            confidence=min(1.0, (signal.total_score + 2) / 12.0),
            reason=(f"确认入场(稳仓): 稳仓闸门通过, 双量确认, MA多头排列, "
                    f"RR={rr_ratio:.1f}>={self.rr_min}"),
        )

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------
    def _check_stable_gate(self, signal: SignalResult) -> bool:
        """
        三市场 stable-position gate: 2 AND conditions + 1 OR condition.

        AND 1: signal.allow_trade is True
        AND 2: direction is LONG
        OR  : cycle in an uptrend phase  OR  macro signal_score >= 1
        """
        cond_and1 = signal.allow_trade
        cond_and2 = (signal.direction is not None
                     and signal.direction.direction == Direction.LONG)

        cond_or = False
        if signal.cycle is not None and signal.cycle.phase in (
                CyclePhase.UPTREND_START, CyclePhase.UPTREND_MID, CyclePhase.UPTREND_LATE):
            cond_or = True
        if signal.macro is not None and signal.macro.signal_score is not None \
                and signal.macro.signal_score >= 1:
            cond_or = True

        return cond_and1 and cond_and2 and cond_or

    def _dual_volume_check(self, volumes: Optional[np.ndarray]) -> bool:
        """
        三市场 dual consecutive volume verification:
        current volume > 1.5x avg AND previous bar > 1.2x avg.

        The baseline average excludes the current and previous bars.
        """
        if volumes is None or len(volumes) < 22:
            return False
        avg = float(np.mean(volumes[-22:-2]))  # 20-bar baseline
        if avg <= 0:
            return False
        cur = float(volumes[-1])
        prev = float(volumes[-2])
        return cur > avg * self.volume_multiplier and prev > avg * self.prev_volume_multiplier

    @staticmethod
    def _rising_lows(lows: Optional[np.ndarray]) -> bool:
        """三市场 rising-lows pattern: recent low > prior low > earlier low."""
        if lows is None or len(lows) < 15:
            return False
        w = 5
        l1 = float(np.min(lows[-w:]))
        l2 = float(np.min(lows[-2 * w:-w]))
        l3 = float(np.min(lows[-3 * w:-2 * w]))
        return l1 > l2 > l3

    # ------------------------------------------------------------------
    # False-breakout lock management
    # ------------------------------------------------------------------
    def _is_locked(self, symbol: str) -> bool:
        """Whether a symbol is currently locked due to a false breakout."""
        lock_until = self._locked_symbols.get(symbol)
        if lock_until is None:
            return False
        if time.time() < lock_until:
            return True
        # Lock expired -> clean up.
        del self._locked_symbols[symbol]
        return False

    def _lock_symbol(self, symbol: str, hours: float) -> None:
        """Lock a symbol for the given number of hours."""
        self._locked_symbols[symbol] = time.time() + hours * 3600.0
