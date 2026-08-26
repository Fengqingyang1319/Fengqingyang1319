"""
Nexus Fusion v2.0 - Hybrid Position Manager

Merges Nexus's three-stage take-profit with 三市场's 9-step position sizer.

9-step position calculation (三市场):
  1. total position cap = equity x 10%
  2. remaining = cap - existing exposure
  3. get contract info (price, min size, multiplier)
  4. single risk = equity x 6% (daily risk cap)
  5. position value = single_risk / (sl_pct / 100)
  6. cap to remaining
  7. calculate contracts
  8. margin = position_value / leverage
  9. validate margin <= 5% equity

Fund splitting (Nexus): equity / 5 portions, each uses 33%, strong x1.5, weak x0.5.
Three-stage TP (Nexus + 三市场):
  - Stage 1: TP1 @ 3% -> close 50% + breakeven stop
  - Stage 2: TP2 @ 6% -> close 30%
  - Stage 3: trailing stop on SMA20 -> close remaining 20%
  Each TP level can use RR-based 3:1 / 5:1 / 7:1 targets (三市场 style).
Rolling position (Nexus): after TP1, can add to position if signal still strong.
Breakeven order (Nexus): when profit reaches 3%, move stop to entry price.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ============================================================
# Enums & dataclasses
# ============================================================

class PositionStage(Enum):
    """Active position lifecycle stage."""
    INITIAL = "initial"            # pre-TP1
    AFTER_TP1 = "after_tp1"        # breakeven set, 50% closed
    AFTER_TP2 = "after_tp2"        # 30% closed, trailing SMA20 active
    ROLLING = "rolling"            # rolling add-on active
    CLOSED = "closed"


@dataclass
class PositionResult:
    """Output of PositionManager.calculate()."""
    valid: bool
    position_value: float = 0.0     # notional (USDT)
    contracts: float = 0.0         # contract count
    margin: float = 0.0            # required margin (USDT)
    risk_usd: float = 0.0          # single-trade risk (USDT)
    sl_price: float = 0.0
    tp1_price: float = 0.0
    tp2_price: float = 0.0
    tp3_price: float = 0.0
    leverage: int = 1
    reason: str = ""


@dataclass
class _ActivePosition:
    """Internal tracking record for an open position."""
    symbol: str
    direction: str                  # "long" / "short"
    entry_price: float
    initial_contracts: float
    current_contracts: float
    sl_price: float
    tp1_price: float
    tp2_price: float
    tp3_price: float
    leverage: int
    margin: float
    stage: PositionStage = PositionStage.INITIAL
    breakeven_set: bool = False
    rolled: bool = False
    opened_at: datetime = field(default_factory=datetime.now)


# ============================================================
# PositionManager
# ============================================================

class PositionManager:
    """
    Hybrid position manager (Nexus + 三市场 v4.1).

    Position sizing uses 三市场's 9-step algorithm. Fund splitting
    (Nexus equity/5 x 33%) adjusts the per-trade risk allocation.
    Take-profit ladder fuses Nexus 3% / 6% / SMA20 stages with 三市场
    RR-based 3:1 / 5:1 / 7:1 targets.
    """

    # 9-step sizer defaults (三市场)
    DEFAULT_TOTAL_MARGIN_CAP_PCT = 0.10    # total margin cap = 10% equity
    DEFAULT_SINGLE_MARGIN_CAP_PCT = 0.05  # single position margin cap = 5% equity
    DEFAULT_DAILY_RISK_CAP_PCT = 0.06     # single risk = 6% equity
    DEFAULT_LEVERAGE = 5

    # Nexus fund splitting defaults
    DEFAULT_TOTAL_PORTIONS = 5
    DEFAULT_POSITION_RATIO = 0.33
    DEFAULT_STRONG_MULT = 1.5
    DEFAULT_WEAK_MULT = 0.5

    # Three-stage TP defaults (Nexus)
    DEFAULT_TP1_PCT = 0.03
    DEFAULT_TP2_PCT = 0.06
    DEFAULT_TP1_CLOSE_RATIO = 0.50
    DEFAULT_TP2_CLOSE_RATIO = 0.30
    DEFAULT_TP3_CLOSE_RATIO = 0.20
    DEFAULT_BREAKEVEN_TRIGGER_PCT = 0.03
    DEFAULT_TRAILING_SMA = 20

    # RR-based TP targets (三市场)
    DEFAULT_RR_TP1 = 3.0
    DEFAULT_RR_TP2 = 5.0
    DEFAULT_RR_TP3 = 7.0

    def __init__(self, config: Optional[dict] = None, risk_config: Optional[dict] = None):
        config = config or {}
        risk_config = risk_config or {}

        # --- 9-step sizer (三市场) ---
        self.total_margin_cap_pct = config.get(
            "total_margin_cap_pct", self.DEFAULT_TOTAL_MARGIN_CAP_PCT
        )
        self.single_margin_cap_pct = config.get(
            "single_margin_cap_pct", self.DEFAULT_SINGLE_MARGIN_CAP_PCT
        )
        self.daily_risk_cap_pct = config.get(
            "daily_risk_cap_pct", self.DEFAULT_DAILY_RISK_CAP_PCT
        )
        self.leverage_fixed = config.get("leverage_fixed", self.DEFAULT_LEVERAGE)
        self.fee_rate_total_pct = config.get("fee_rate_total_pct", 0.001)

        # --- Fund splitting (Nexus) ---
        cap_cfg = risk_config.get("capital", {})
        self.total_portions = cap_cfg.get("total_portions", self.DEFAULT_TOTAL_PORTIONS)
        self.position_ratio = cap_cfg.get("position_ratio", self.DEFAULT_POSITION_RATIO)
        self.strong_mult = cap_cfg.get("strong_signal_multiplier", self.DEFAULT_STRONG_MULT)
        self.weak_mult = cap_cfg.get("weak_signal_multiplier", self.DEFAULT_WEAK_MULT)

        # --- Three-stage TP (Nexus + 三市场) ---
        pm_cfg = risk_config.get("position_management", {})
        self.tp1_pct = pm_cfg.get("stage_1_tp_pct", self.DEFAULT_TP1_PCT)
        self.tp1_close_ratio = pm_cfg.get("stage_1_close_ratio", self.DEFAULT_TP1_CLOSE_RATIO)
        self.tp2_pct = pm_cfg.get("stage_2_tp_pct", self.DEFAULT_TP2_PCT)
        self.tp2_close_ratio = pm_cfg.get("stage_2_close_ratio", self.DEFAULT_TP2_CLOSE_RATIO)
        self.tp3_close_ratio = pm_cfg.get("stage_3_close_ratio", self.DEFAULT_TP3_CLOSE_RATIO)
        self.trailing_sma = pm_cfg.get("stage_3_trailing_sma", self.DEFAULT_TRAILING_SMA)
        self.breakeven_trigger_pct = pm_cfg.get(
            "breakeven_trigger_pct", self.DEFAULT_BREAKEVEN_TRIGGER_PCT
        )
        self.roll_after_tp1 = pm_cfg.get("roll_position_on_tp1", True)

        # RR-based TP multipliers (三市场)
        rr_cfg = pm_cfg.get("rr_targets", {})
        self.rr_tp1 = rr_cfg.get("tp1", self.DEFAULT_RR_TP1)
        self.rr_tp2 = rr_cfg.get("tp2", self.DEFAULT_RR_TP2)
        self.rr_tp3 = rr_cfg.get("tp3", self.DEFAULT_RR_TP3)

        # Roll controls (Nexus)
        self.roll_profit_threshold = pm_cfg.get("roll_profit_threshold", 0.20)
        self.roll_max_ratio = pm_cfg.get("roll_max_ratio", 0.5)

        # Active positions
        self._positions: Dict[str, _ActivePosition] = {}

    # ============================================================
    # 9-step position calculation (三市场)
    # ============================================================

    def calculate(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        stop_loss_pct: float,
        take_profit_pct: float,
        equity: float,
        existing_exposure: float = 0.0,
        leverage: Optional[int] = None,
        signal_level: str = "BUY",
        contract_info: Optional[Tuple[float, float, float]] = None,
    ) -> PositionResult:
        """
        Run the 9-step position calculation, then attach the TP ladder.

        Args:
            symbol:             e.g. "ETHUSDT"
            direction:          "long" / "short"
            entry_price:        entry price
            stop_loss_pct:      stop-loss percent (e.g. 2.0 = 2%)
            take_profit_pct:    tp1 percent (e.g. 6.0 = 6%) - used as RR fallback
            equity:             account equity (USDT)
            existing_exposure:  total notional currently open (USDT)
            leverage:           target leverage; defaults to leverage_fixed
            signal_level:       STRONG_BUY / BUY / WEAK_BUY (Nexus fund split)
            contract_info:      (price, min_size, multiplier); if None, use entry_price
        """
        if equity <= 0:
            return PositionResult(valid=False, reason="Equity must be > 0")
        if entry_price <= 0:
            return PositionResult(valid=False, reason="Entry price must be > 0")
        if stop_loss_pct <= 0:
            return PositionResult(valid=False, reason="stop_loss_pct must be > 0")
        lev = leverage or self.leverage_fixed
        if lev <= 0:
            lev = self.DEFAULT_LEVERAGE

        # === Nexus fund-splitting adjustment to single-trade risk ===
        # 三市场 base: single_risk = equity * 6% (daily risk cap).
        # Nexus scales risk by signal: equity/5 * 33% * signal_multiplier.
        # Use the smaller of the two as the per-trade risk budget.
        base_risk = equity * self.daily_risk_cap_pct
        single_portion = equity / self.total_portions
        signal_scaled_risk = single_portion * self.position_ratio
        if signal_level == "STRONG_BUY":
            signal_scaled_risk *= self.strong_mult
        elif signal_level == "WEAK_BUY":
            signal_scaled_risk *= self.weak_mult
        single_risk = min(base_risk, max(signal_scaled_risk, base_risk * 0.1))

        # === Step 1: total position cap = equity x 10% (margin-based) ===
        max_total_margin = equity * self.total_margin_cap_pct
        max_total_notional = max_total_margin * lev

        # === Step 2: remaining = cap - existing exposure ===
        # existing_exposure is in notional terms (USDT).
        remaining_notional = max_total_notional - existing_exposure
        if remaining_notional <= 0:
            return PositionResult(
                valid=False,
                reason=(
                    f"Total notional cap reached: existing={existing_exposure:.2f} "
                    f"cap={max_total_notional:.2f}"
                ),
            )

        # === Step 3: contract info (price, min size, multiplier) ===
        if contract_info is not None:
            price, min_size, multiplier = contract_info
        else:
            price, min_size, multiplier = entry_price, 0.01, 0.01
        if price <= 0:
            return PositionResult(valid=False, reason="Invalid contract price")

        # === Step 4: single risk = equity x 6% (daily risk cap, signal-scaled above) ===
        # (single_risk already computed)

        # === Step 5: position value = single_risk / (sl_pct / 100) ===
        sl_pct_decimal = stop_loss_pct / 100.0
        position_value = single_risk / sl_pct_decimal

        # === Step 6: cap to remaining ===
        if position_value > remaining_notional:
            position_value = remaining_notional

        # === Step 7: calculate contracts ===
        raw_contracts = position_value / price
        if multiplier > 0:
            contracts = max(min_size, round(raw_contracts / multiplier) * multiplier)
        else:
            contracts = max(min_size, raw_contracts)
        if contracts < min_size:
            return PositionResult(
                valid=False,
                reason=f"Contracts {contracts} below min_size {min_size}",
            )
        # Re-clamp notional to actual contract count.
        actual_position = contracts * price
        if actual_position > remaining_notional * 1.2:
            return PositionResult(
                valid=False,
                position_value=actual_position,
                contracts=contracts,
                reason=(
                    f"Min contract size {contracts} (${actual_position:.0f}) "
                    f"exceeds remaining room ${remaining_notional:.0f}"
                ),
            )
        position_value = actual_position

        # === Step 8: margin = position_value / leverage ===
        margin = position_value / lev

        # === Step 9: validate margin <= 5% equity ===
        max_single_margin = equity * self.single_margin_cap_pct
        if margin > max_single_margin:
            # Clamp position notional to single-margin cap.
            position_value = max_single_margin * lev
            contracts = position_value / price
            if multiplier > 0:
                contracts = max(min_size, round(contracts / multiplier) * multiplier)
            position_value = contracts * price
            margin = position_value / lev
            if margin > max_single_margin:
                return PositionResult(
                    valid=False,
                    position_value=position_value,
                    contracts=contracts,
                    margin=margin,
                    leverage=lev,
                    reason=(
                        f"Margin {margin:.2f} exceeds single-position cap "
                        f"{max_single_margin:.2f} even after clamping"
                    ),
                )

        # === Three-stage TP ladder (Nexus pct + 三市场 RR targets) ===
        tp1_price = self._calc_tp_price(
            entry_price, direction, self.tp1_pct, self.rr_tp1, stop_loss_pct
        )
        tp2_price = self._calc_tp_price(
            entry_price, direction, self.tp2_pct, self.rr_tp2, stop_loss_pct
        )
        tp3_price = self._calc_tp_price(
            entry_price, direction, None, self.rr_tp3, stop_loss_pct
        )

        # SL price
        if direction == "long":
            sl_price = entry_price * (1 - sl_pct_decimal)
        else:
            sl_price = entry_price * (1 + sl_pct_decimal)

        return PositionResult(
            valid=True,
            position_value=round(position_value, 2),
            contracts=round(contracts, 6),
            margin=round(margin, 2),
            risk_usd=round(single_risk, 2),
            sl_price=round(sl_price, 6),
            tp1_price=round(tp1_price, 6),
            tp2_price=round(tp2_price, 6),
            tp3_price=round(tp3_price, 6),
            leverage=lev,
            reason="9-step calculation passed",
        )

    def _calc_tp_price(
        self,
        entry_price: float,
        direction: str,
        tp_pct: Optional[float],
        rr_target: float,
        sl_pct: float,
    ) -> float:
        """
        Fuse Nexus pct-based TP with 三市场 RR-based TP. Use the closer of the two
        (smaller absolute distance from entry) so profits lock in earlier.

        Units:
          - tp_pct  is a Nexus fraction (0.03 = 3%)
          - rr_target is a dimensionless multiplier (3.0 = 3:1)
          - sl_pct  is in percent form (2.0 = 2%)
        rr_pct is converted to fraction form so min() compares like units.
        """
        # RR-based fraction distance: rr_target * (sl_pct / 100)
        rr_pct = rr_target * (sl_pct / 100.0)
        if tp_pct is None or tp_pct <= 0:
            effective_pct = rr_pct
        elif rr_pct <= 0:
            effective_pct = tp_pct
        else:
            effective_pct = min(tp_pct, rr_pct)
        if direction == "long":
            return entry_price * (1 + effective_pct)
        return entry_price * (1 - effective_pct)

    # ============================================================
    # Active position management
    # ============================================================

    def manage_position(
        self,
        symbol: str,
        current_price: float,
        sma20_value: Optional[float] = None,
        signal_still_strong: bool = False,
    ) -> dict:
        """
        Evaluate an active position and return a management action dict.

        Returns keys: action, close_ratio, new_stop_loss, close_contracts,
        roll_contracts, reason.
        Action types:
          - hold
          - breakeven                -> move stop to entry (Nexus breakeven order)
          - partial_close_tp1       -> close 50% + breakeven (Nexus Stage 1)
          - partial_close_tp2       -> close 30% (Nexus Stage 2)
          - trailing_close          -> close remaining 20% on SMA20 (Nexus Stage 3)
          - full_close               -> stop hit / trend reversal
          - roll                    -> rolling add-on after TP1 (Nexus)
          - register                -> no active position; call register_position() first
        """
        pos = self._positions.get(symbol)
        if pos is None:
            return {"action": "register", "reason": "Position not tracked; call register_position() first"}

        # Unrealized PnL (%)
        if pos.direction == "long":
            pnl_pct = (current_price - pos.entry_price) / pos.entry_price
        else:
            pnl_pct = (pos.entry_price - current_price) / pos.entry_price

        # === Stage 3 trailing-SMA20 ratchet ===
        # Once TP2 has fired, the stop switches to trailing SMA20 (with
        # favourable ratchet only) so the top-level stop-loss check below
        # uses the trailing stop rather than the breakeven.
        if pos.stage == PositionStage.AFTER_TP2 and sma20_value is not None:
            if pos.direction == "long":
                if sma20_value > pos.sl_price:
                    pos.sl_price = sma20_value
            else:
                if pos.sl_price == 0 or sma20_value < pos.sl_price:
                    pos.sl_price = sma20_value

        # === Stop-loss check ===
        if self._stop_hit(pos, current_price):
            was_trailing = pos.stage == PositionStage.AFTER_TP2
            remaining = pos.current_contracts
            self._close_position(symbol)
            return {
                "action": "trailing_close" if was_trailing else "full_close",
                "close_ratio": self.tp3_close_ratio if was_trailing else 1.0,
                "close_contracts": remaining,
                "reason": (
                    f"SMA20 trailing stop hit at {current_price}"
                    if was_trailing
                    else f"Stop-loss hit at {current_price}"
                ),
            }

        # === Stage 1: breakeven order + TP1 (close 50%) ===
        if pos.stage == PositionStage.INITIAL:
            # Nexus breakeven: profit reaches 3% -> move stop to entry.
            if pnl_pct >= self.breakeven_trigger_pct and not pos.breakeven_set:
                pos.breakeven_set = True
                pos.sl_price = pos.entry_price
                # If TP1 also reached in the same tick, fall through to TP1 handler.
                if not self._tp1_hit(pos, current_price):
                    return {
                        "action": "breakeven",
                        "new_stop_loss": pos.entry_price,
                        "reason": f"Breakeven triggered at PnL={pnl_pct:.2%}",
                    }
            if self._tp1_hit(pos, current_price):
                close_qty = pos.current_contracts * self.tp1_close_ratio
                pos.current_contracts = max(0.0, pos.current_contracts - close_qty)
                if not pos.breakeven_set:
                    pos.breakeven_set = True
                    pos.sl_price = pos.entry_price
                # Nexus rolling: after TP1, can add to position if signal still strong.
                if (
                    self.roll_after_tp1
                    and signal_still_strong
                    and not pos.rolled
                    and pnl_pct >= self.roll_profit_threshold
                ):
                    pos.rolled = True
                    pos.stage = PositionStage.ROLLING
                    roll_qty = min(
                        pos.initial_contracts * self.roll_max_ratio,
                        pos.initial_contracts * 0.3,
                    )
                    return {
                        "action": "partial_close_tp1",
                        "close_ratio": self.tp1_close_ratio,
                        "close_contracts": close_qty,
                        "new_stop_loss": pos.entry_price,
                        "roll_contracts": roll_qty,
                        "reason": (
                            f"TP1 hit at {current_price}; close 50% + breakeven "
                            f"+ roll {roll_qty} contracts"
                        ),
                    }
                pos.stage = PositionStage.AFTER_TP1
                return {
                    "action": "partial_close_tp1",
                    "close_ratio": self.tp1_close_ratio,
                    "close_contracts": close_qty,
                    "new_stop_loss": pos.entry_price,
                    "reason": f"TP1 hit at {current_price}; close 50% + breakeven",
                }
            return {"action": "hold", "reason": "Pre-TP1; waiting for breakeven/TP1"}

        # === Stage 2: TP2 (close 30%) ===
        if pos.stage in (PositionStage.AFTER_TP1, PositionStage.ROLLING):
            if self._tp2_hit(pos, current_price):
                close_qty = pos.current_contracts * self.tp2_close_ratio
                pos.current_contracts = max(0.0, pos.current_contracts - close_qty)
                pos.stage = PositionStage.AFTER_TP2
                return {
                    "action": "partial_close_tp2",
                    "close_ratio": self.tp2_close_ratio,
                    "close_contracts": close_qty,
                    "reason": f"TP2 hit at {current_price}; close 30%",
                }
            return {"action": "hold", "reason": "Post-TP1; waiting for TP2"}

        # === Stage 3: trailing stop on SMA20 (close remaining 20%) ===
        if pos.stage == PositionStage.AFTER_TP2:
            if sma20_value is not None and self._trailing_stop_hit(pos, current_price, sma20_value):
                remaining = pos.current_contracts
                pos.current_contracts = 0.0
                pos.stage = PositionStage.CLOSED
                return {
                    "action": "trailing_close",
                    "close_ratio": self.tp3_close_ratio,
                    "close_contracts": remaining,
                    "reason": (
                        f"SMA20 trailing stop hit at {current_price}; "
                        f"close remaining 20%"
                    ),
                }
            return {"action": "hold", "reason": "Post-TP2; trailing SMA20"}

        if pos.stage == PositionStage.CLOSED:
            return {"action": "hold", "reason": "Position closed"}

        return {"action": "hold", "reason": "No action"}

    # ============================================================
    # Position registration / lookup
    # ============================================================

    def register_position(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        contracts: float,
        sl_price: float,
        tp1_price: float,
        tp2_price: float,
        tp3_price: float,
        leverage: int,
        margin: float,
    ):
        """Register a newly opened position for active management."""
        self._positions[symbol] = _ActivePosition(
            symbol=symbol,
            direction=direction,
            entry_price=entry_price,
            initial_contracts=contracts,
            current_contracts=contracts,
            sl_price=sl_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            tp3_price=tp3_price,
            leverage=leverage,
            margin=margin,
        )

    def get_position(self, symbol: str) -> Optional[dict]:
        """Return a snapshot of the tracked position (or None)."""
        pos = self._positions.get(symbol)
        if pos is None:
            return None
        return {
            "symbol": pos.symbol,
            "direction": pos.direction,
            "entry_price": pos.entry_price,
            "initial_contracts": pos.initial_contracts,
            "current_contracts": pos.current_contracts,
            "sl_price": pos.sl_price,
            "tp1_price": pos.tp1_price,
            "tp2_price": pos.tp2_price,
            "tp3_price": pos.tp3_price,
            "leverage": pos.leverage,
            "margin": pos.margin,
            "stage": pos.stage.value,
            "breakeven_set": pos.breakeven_set,
            "rolled": pos.rolled,
        }

    def remove_position(self, symbol: str):
        """Drop tracking for a symbol."""
        self._positions.pop(symbol, None)

    def get_all_positions(self) -> List[dict]:
        """Snapshot of all tracked positions."""
        return [self.get_position(s) for s in list(self._positions.keys())]

    # ============================================================
    # Internal helpers
    # ============================================================

    def _stop_hit(self, pos: _ActivePosition, current_price: float) -> bool:
        if pos.direction == "long":
            return current_price <= pos.sl_price
        return current_price >= pos.sl_price

    def _tp1_hit(self, pos: _ActivePosition, current_price: float) -> bool:
        if pos.direction == "long":
            return current_price >= pos.tp1_price
        return current_price <= pos.tp1_price

    def _tp2_hit(self, pos: _ActivePosition, current_price: float) -> bool:
        if pos.direction == "long":
            return current_price >= pos.tp2_price
        return current_price <= pos.tp2_price

    def _trailing_stop_hit(
        self, pos: _ActivePosition, current_price: float, sma20: float
    ) -> bool:
        """Long: price crosses below SMA20. Short: price crosses above SMA20."""
        if pos.direction == "long":
            return current_price < sma20
        return current_price > sma20

    def _close_position(self, symbol: str):
        pos = self._positions.get(symbol)
        if pos is not None:
            pos.current_contracts = 0.0
            pos.stage = PositionStage.CLOSED
