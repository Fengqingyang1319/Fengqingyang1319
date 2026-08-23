"""
Nexus Fusion v2.0 - Fused Risk Management Engine

Merges Nexus's hard prohibitions with the 三市场 v4.1 multi-module risk system:
  - Hard rules (Nexus): no holding losers, no counter-trend adds, no open w/o stop-loss
  - Circuit breaker (三市场): daily loss > 6% -> 24h block; weekly DD > 10% -> block
  - Dual-layer blacklist (三市场): permanent + dynamic 72h + false-breakout 24h lock
  - Expectancy value (EV) gate: EV = wr*(tp-fee) - (1-wr)*(sl+fee); EV <= 0 -> reject
  - Net RR ratio gate: >= 3:1 default, 2:1 in sideways market
  - Daily trade limit: max 4 trades/day with 15min cooldown
  - Leverage grading (Nexus): BTC/ETH 10x, alt 5x; high-vol -> 5x/3x
  - Position margin caps (三市场): single <= 5% equity, total <= 10% equity
  - Unified signal score threshold: >= 6.5 for breakout entries
Persistent circuit-breaker and blacklist state in JSON.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)


# ============================================================
# Enums & dataclasses
# ============================================================

class SymbolType(Enum):
    BTC_ETH = "btc_eth"
    ALTCOIN = "altcoin"


class RuleResult(Enum):
    """Outcome of a rule-engine assessment."""
    APPROVED = "APPROVED"
    REJECTED_NO_STOP_LOSS = "REJECTED_NO_STOP_LOSS"
    REJECTED_HOLDING_LOSER = "REJECTED_HOLDING_LOSER"
    REJECTED_COUNTER_TREND_ADD = "REJECTED_COUNTER_TREND_ADD"
    REJECTED_CIRCUIT_BREAKER = "REJECTED_CIRCUIT_BREAKER"
    REJECTED_BLACKLIST = "REJECTED_BLACKLIST"
    REJECTED_DAILY_LIMIT = "REJECTED_DAILY_LIMIT"
    REJECTED_COOLDOWN = "REJECTED_COOLDOWN"
    REJECTED_SCORE_INSUFFICIENT = "REJECTED_SCORE_INSUFFICIENT"
    REJECTED_EV_NEGATIVE = "REJECTED_EV_NEGATIVE"
    REJECTED_RR_INSUFFICIENT = "REJECTED_RR_INSUFFICIENT"
    REJECTED_MARGIN_EXCEEDED = "REJECTED_MARGIN_EXCEEDED"
    REJECTED_POSITION_LIMIT = "REJECTED_POSITION_LIMIT"
    REJECTED_RISK_EXCEEDED = "REJECTED_RISK_EXCEEDED"
    REJECTED_GATE_FAILED = "REJECTED_GATE_FAILED"


@dataclass
class RiskAssessment:
    """Fused risk-assessment result returned by RiskManager.assess()."""
    approved: bool
    result: RuleResult = RuleResult.APPROVED
    max_position_size: float = 0.0       # Max notional value (USDT)
    max_leverage: int = 0
    stop_loss_pct: float = 0.0           # Stop-loss percent (e.g. 2.0 = 2%)
    max_loss_amount: float = 0.0         # Max loss amount (USDT)
    ev_pct: float = 0.0                  # Expectancy value (%)
    rr_ratio: float = 0.0                # Net risk-reward ratio
    reject_reason: str = ""


# ============================================================
# RiskManager
# ============================================================

class RiskManager:
    """
    Fused risk management engine (Nexus + 三市场 v4.1).

    Hard prohibitions (Nexus):
      - No opening without stop-loss
      - No holding / adding to losing positions
      - No counter-trend adding
    Plus 三市场 circuit breaker, dual-layer blacklist, EV/RR/score/daily-limit
    gates, leverage grading and position margin caps.
    """

    UNIFIED_SCORE_THRESHOLD = 6.5

    def __init__(self, config: dict, risk_config: dict, state_dir: str = "logs"):
        self.config = config
        self.risk_config = risk_config
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)

        # --- Leverage grading (Nexus) ---
        lev_cfg = config.get("leverage", {})
        self.btc_eth_max_leverage = lev_cfg.get("btc_eth_max", 10)
        self.altcoin_max_leverage = lev_cfg.get("altcoin_max", 5)
        self.absolute_redline = lev_cfg.get("absolute_redline", 35)
        self.high_vol_threshold = lev_cfg.get("high_volatility_threshold", 0.10)
        self.high_vol_btc_eth = lev_cfg.get("high_vol_btc_eth", 5)
        self.high_vol_altcoin = lev_cfg.get("high_vol_altcoin", 3)

        # --- Stop-loss / single-trade risk (Nexus) ---
        sl_cfg = config.get("stop_loss", {})
        self.max_loss_per_trade = sl_cfg.get("max_loss_per_trade", 0.10)
        self.max_daily_losses = sl_cfg.get("max_daily_losses", 3)

        # --- Fund splitting (Nexus) ---
        cap_cfg = risk_config.get("capital", {})
        self.total_portions = cap_cfg.get("total_portions", 5)
        self.position_ratio = cap_cfg.get("position_ratio", 0.33)
        self.strong_mult = cap_cfg.get("strong_signal_multiplier", 1.5)
        self.weak_mult = cap_cfg.get("weak_signal_multiplier", 0.5)

        # --- Circuit breaker (三市场) ---
        cb_cfg = risk_config.get("circuit_breaker", {})
        self.cb_enabled = cb_cfg.get("enabled", True)
        self.daily_loss_threshold_pct = cb_cfg.get("daily_loss_threshold_pct", 6.0)
        self.weekly_drawdown_threshold_pct = cb_cfg.get("weekly_drawdown_threshold_pct", 10.0)
        self.cb_cooldown_hours = cb_cfg.get("cooldown_hours", 24)
        self.circuit_breaker_state_file = os.path.join(
            self.state_dir,
            os.path.basename(cb_cfg.get("state_file", "circuit_breaker_state.json")),
        )

        # --- Dual-layer blacklist (三市场) ---
        bl_cfg = risk_config.get("blacklist", {})
        self.permanent_blacklist: Set[str] = set(bl_cfg.get("permanent", []))
        self.dynamic_blacklist_hours = bl_cfg.get("dynamic_duration_hours", 72)
        self.false_breakout_hours = bl_cfg.get("false_breakout_hours", 24)
        self.blacklist_state_file = os.path.join(
            self.state_dir,
            os.path.basename(bl_cfg.get("state_file", "blacklist.json")),
        )
        self.locklist_state_file = os.path.join(
            self.state_dir,
            os.path.basename(bl_cfg.get("locklist_file", "defense_locklist.json")),
        )

        # --- Daily trade limit + cooldown (三市场) ---
        self.max_daily_trades = config.get("max_daily_trades", 4)
        self.cooldown_minutes = config.get("cooldown_minutes", 15)

        # --- Fees / RR / margin caps (三市场) ---
        self.fee_rate_total_pct = config.get("fee_rate_total_pct", 0.001)
        self.net_rr_min = config.get("net_rr_min", 3.0)
        self.net_rr_sideways = config.get("net_rr_sideways", 2.0)
        self.single_position_margin_cap_pct = config.get(
            "single_position_margin_cap_pct", 0.05
        )
        self.total_margin_cap_pct = config.get("total_margin_cap_pct", 0.10)
        self.daily_risk_cap_pct = config.get("daily_risk_cap_pct", 0.06)

        # --- Win-rate assumptions by signal type (三市场) ---
        self.win_rate_assumptions = config.get(
            "win_rate_assumptions",
            {"stable_long": 0.55, "breakout_long": 0.40, "short": 0.45},
        )

        # --- Runtime state ---
        self.daily_loss_count = 0
        self.daily_trade_count = 0
        self.daily_loss_pct = 0.0
        self.weekly_drawdown_pct = 0.0
        self.last_trade_time: Optional[datetime] = None
        self.daily_trades: List[str] = []
        self.account_equity = 0.0
        self.initial_capital = 0.0
        self._cb_block_until: Optional[datetime] = None

        # Loaded dynamic blacklists: symbol -> unlock_at
        self.dynamic_blacklist: Dict[str, datetime] = {}

        self._load_state()

    # ============================================================
    # State persistence
    # ============================================================

    def _load_state(self):
        """Load circuit-breaker and blacklist state from disk."""
        if os.path.exists(self.circuit_breaker_state_file):
            try:
                with open(self.circuit_breaker_state_file) as f:
                    cb = json.load(f)
                self.daily_loss_pct = float(cb.get("daily_loss_pct", 0.0))
                self.weekly_drawdown_pct = float(cb.get("weekly_drawdown_pct", 0.0))
                block_until_str = cb.get("block_until", "")
                if block_until_str:
                    try:
                        self._cb_block_until = datetime.fromisoformat(block_until_str)
                    except Exception:
                        self._cb_block_until = None
            except Exception as e:
                logger.warning(f"Failed to load circuit-breaker state: {e}")

        now = datetime.now()
        for path in (self.blacklist_state_file, self.locklist_state_file):
            if not os.path.exists(path):
                continue
            try:
                with open(path) as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning(f"Failed to load blacklist file {path}: {e}")
                continue

            # blacklist.json style: { "symbols": [ {"symbol":.., "lock_until":..} ] }
            for entry in data.get("symbols", []):
                sym = entry.get("symbol", "")
                lu = entry.get("lock_until", "")
                if not sym:
                    continue
                if not lu:
                    self.dynamic_blacklist.setdefault(
                        sym, now + timedelta(hours=self.dynamic_blacklist_hours)
                    )
                    continue
                try:
                    unlock = datetime.fromisoformat(lu)
                    if now < unlock:
                        self.dynamic_blacklist.setdefault(sym, unlock)
                except Exception:
                    self.dynamic_blacklist.setdefault(
                        sym, now + timedelta(hours=self.dynamic_blacklist_hours)
                    )

            # locklist.json style: { "entries": { sym: {"unlock_at":..} } }
            for sym, info in (data.get("entries") or {}).items():
                unlock_str = (info or {}).get("unlock_at", "")
                if not unlock_str:
                    self.dynamic_blacklist.setdefault(
                        sym, now + timedelta(hours=self.dynamic_blacklist_hours)
                    )
                    continue
                try:
                    unlock = datetime.fromisoformat(unlock_str)
                    if now < unlock:
                        self.dynamic_blacklist.setdefault(sym, unlock)
                except Exception:
                    self.dynamic_blacklist.setdefault(
                        sym, now + timedelta(hours=self.dynamic_blacklist_hours)
                    )

    def _save_circuit_breaker(self):
        try:
            payload = {
                "daily_loss_pct": self.daily_loss_pct,
                "weekly_drawdown_pct": self.weekly_drawdown_pct,
                "block_until": self._cb_block_until.isoformat() if self._cb_block_until else "",
                "level": "BLOCKED" if self.is_circuit_blocked() else "CLEARED",
                "updated_at": datetime.now().isoformat(),
            }
            with open(self.circuit_breaker_state_file, "w") as f:
                json.dump(payload, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"Failed to save circuit-breaker state: {e}")

    def _save_blacklist(self):
        try:
            now = datetime.now()
            active = {s: u for s, u in self.dynamic_blacklist.items() if now < u}
            payload = {
                "symbols": [
                    {"symbol": s, "lock_until": u.isoformat()} for s, u in active.items()
                ],
                "entries": {s: {"unlock_at": u.isoformat()} for s, u in active.items()},
                "updated_at": now.isoformat(),
            }
            with open(self.blacklist_state_file, "w") as f:
                json.dump(payload, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"Failed to save blacklist state: {e}")

    # ============================================================
    # Account state
    # ============================================================

    def set_account_state(self, equity: float, initial_capital: Optional[float] = None):
        """Update account equity / initial capital."""
        self.account_equity = equity
        if initial_capital is not None:
            self.initial_capital = initial_capital

    # ============================================================
    # Core assessment
    # ============================================================

    def assess(
        self,
        symbol: str,
        signal_level: str,
        entry_price: float,
        stop_loss_pct: float,
        take_profit_pct: float,
        signal_score: float = 0.0,
        signal_type: str = "breakout_long",
        is_long: bool = True,
        daily_volatility: float = 0.0,
        market_regime: Optional[str] = None,
        existing_exposure: float = 0.0,
        holding_losing_position: bool = False,
        counter_trend_add: bool = False,
    ) -> RiskAssessment:
        """
        Fused risk assessment. Nexus hard prohibitions first, then 三市场 gates.

        Args:
            symbol:                   e.g. "BTC/USDT" or "ETHUSDT"
            signal_level:             STRONG_BUY / BUY / WEAK_BUY (Nexus fund split)
            entry_price:              entry price
            stop_loss_pct:            stop-loss as percent (e.g. 2.0 = 2%)
            take_profit_pct:          take-profit percent (tp1)
            signal_score:             10-point unified score (>=6.5 required for breakout)
            signal_type:              stable_long / breakout_long / short
            is_long:                  long/short direction
            daily_volatility:         daily amplitude (decimal, e.g. 0.08)
            market_regime:            BULL / BEAR / SIDEWAYS
            existing_exposure:        total notional currently open (USDT)
            holding_losing_position:  True if entry would add to a losing position
            counter_trend_add:        True if signal contradicts existing position direction
        """
        sym_type = self._classify_symbol(symbol)

        # === (1) Nexus hard prohibition: no opening without stop-loss ===
        if stop_loss_pct is None or stop_loss_pct <= 0:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_NO_STOP_LOSS,
                reject_reason="Hard rule: opening without stop-loss is forbidden",
            )

        # === (2) Nexus hard prohibition: no holding / adding to losers ===
        if holding_losing_position:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_HOLDING_LOSER,
                reject_reason="Hard rule: holding/adding to losing positions is forbidden",
            )

        # === (3) Nexus hard prohibition: no counter-trend adding ===
        if counter_trend_add:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_COUNTER_TREND_ADD,
                reject_reason="Hard rule: counter-trend adding is forbidden",
            )

        # === (4) 三市场 circuit breaker ===
        if not self.check_circuit_breaker():
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_CIRCUIT_BREAKER,
                reject_reason=(
                    f"Circuit breaker active: daily_loss={self.daily_loss_pct:.2f}% "
                    f"weekly_dd={self.weekly_drawdown_pct:.2f}%"
                ),
            )

        # === (5) 三市场 dual-layer blacklist ===
        if self.is_blacklisted(symbol):
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_BLACKLIST,
                reject_reason=f"{symbol} is blacklisted (permanent/dynamic/false-breakout)",
            )

        # === (6) 三市场 daily trade limit (max 4 trades/day) ===
        if self.daily_trade_count >= self.max_daily_trades:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_DAILY_LIMIT,
                reject_reason=(
                    f"Daily trade limit reached ({self.max_daily_trades} trades/day)"
                ),
            )

        # === (7) 三市场 15-minute cooldown ===
        now = datetime.now()
        if self.last_trade_time and self.cooldown_minutes > 0:
            cooldown_end = self.last_trade_time + timedelta(minutes=self.cooldown_minutes)
            if now < cooldown_end:
                remaining = int((cooldown_end - now).total_seconds() / 60) + 1
                return RiskAssessment(
                    approved=False,
                    result=RuleResult.REJECTED_COOLDOWN,
                    reject_reason=f"Cooldown active, {remaining} minutes remaining",
                )

        # === (8) 三市场 unified signal score threshold (>=6.5 for breakout) ===
        if signal_type == "breakout_long" and signal_score < self.UNIFIED_SCORE_THRESHOLD:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_SCORE_INSUFFICIENT,
                reject_reason=(
                    f"Signal score {signal_score:.2f} < unified threshold "
                    f"{self.UNIFIED_SCORE_THRESHOLD}"
                ),
            )

        # === (9) 三市场 net RR ratio check (>=3:1 default, 2:1 in sideways) ===
        rr = self._calc_rr(stop_loss_pct, take_profit_pct)
        rr_min = self.net_rr_sideways if market_regime == "SIDEWAYS" else self.net_rr_min
        if rr < rr_min:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_RR_INSUFFICIENT,
                ev_pct=self._calc_ev(signal_type, stop_loss_pct, take_profit_pct),
                rr_ratio=rr,
                reject_reason=(
                    f"Net RR {rr:.2f}:1 < minimum {rr_min}:1 "
                    f"(regime={market_regime or 'N/A'})"
                ),
            )

        # === (10) 三市场 expectancy value check (EV > 0) ===
        ev = self._calc_ev(signal_type, stop_loss_pct, take_profit_pct)
        if ev <= 0:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_EV_NEGATIVE,
                ev_pct=ev,
                rr_ratio=rr,
                reject_reason=f"EV {ev:.2f}% <= 0, rejected",
            )

        # === (11) Nexus leverage grading ===
        max_leverage = self._calc_max_leverage(sym_type, daily_volatility)
        if max_leverage <= 0:
            max_leverage = 1

        # === (12) Nexus fund splitting -> position notional ===
        position_size = self._calc_position_size(signal_level)
        sl_pct_decimal = stop_loss_pct / 100.0
        max_loss = position_size * sl_pct_decimal

        # === (13) Nexus single-loss cap ===
        if max_loss > self.account_equity * self.max_loss_per_trade:
            return RiskAssessment(
                approved=False,
                result=RuleResult.REJECTED_RISK_EXCEEDED,
                max_position_size=position_size,
                max_leverage=max_leverage,
                stop_loss_pct=stop_loss_pct,
                max_loss_amount=max_loss,
                ev_pct=ev,
                rr_ratio=rr,
                reject_reason=(
                    f"Single loss {max_loss:.2f} exceeds account cap "
                    f"{self.account_equity * self.max_loss_per_trade:.2f}"
                ),
            )

        # === (14) 三市场 margin caps: single 5% / total 10% ===
        margin = position_size / max_leverage
        max_single_margin = self.account_equity * self.single_position_margin_cap_pct
        if margin > max_single_margin:
            # Clamp position notional so margin hits single-position cap.
            position_size = max_single_margin * max_leverage
            margin = max_single_margin
            max_loss = position_size * sl_pct_decimal

        existing_margin = existing_exposure / max_leverage if max_leverage > 0 else 0.0
        total_margin_after = existing_margin + margin
        max_total_margin = self.account_equity * self.total_margin_cap_pct
        if total_margin_after > max_total_margin:
            remaining_margin = max(0.0, max_total_margin - existing_margin)
            if remaining_margin <= 0:
                return RiskAssessment(
                    approved=False,
                    result=RuleResult.REJECTED_POSITION_LIMIT,
                    max_position_size=position_size,
                    max_leverage=max_leverage,
                    stop_loss_pct=stop_loss_pct,
                    max_loss_amount=max_loss,
                    ev_pct=ev,
                    rr_ratio=rr,
                    reject_reason="Total margin cap reached, no room for new position",
                )
            position_size = remaining_margin * max_leverage
            margin = remaining_margin
            max_loss = position_size * sl_pct_decimal

        # === (15) All gates passed ===
        return RiskAssessment(
            approved=True,
            result=RuleResult.APPROVED,
            max_position_size=position_size,
            max_leverage=max_leverage,
            stop_loss_pct=stop_loss_pct,
            max_loss_amount=max_loss,
            ev_pct=ev,
            rr_ratio=rr,
            reject_reason="All checks passed",
        )

    # ============================================================
    # Helpers
    # ============================================================

    def _calc_rr(self, stop_loss_pct: float, take_profit_pct: float) -> float:
        """Net RR after fees: (tp - fee) / (sl + fee)."""
        fee = self.fee_rate_total_pct * 100  # decimal -> percent
        denom = stop_loss_pct + fee
        if denom <= 0:
            return 0.0
        return (take_profit_pct - fee) / denom

    def _calc_ev(self, signal_type: str, stop_loss_pct: float, take_profit_pct: float) -> float:
        """EV (%) = win_rate * (tp - fee) - (1 - win_rate) * (sl + fee)."""
        wr = self.win_rate_assumptions.get(signal_type, 0.45)
        fee = self.fee_rate_total_pct * 100
        return wr * (take_profit_pct - fee) - (1 - wr) * (stop_loss_pct + fee)

    def _calc_max_leverage(self, sym_type: SymbolType, daily_volatility: float) -> int:
        """Nexus leverage grading: BTC/ETH 10x, alt 5x; high-vol -> 5x/3x."""
        if daily_volatility > self.high_vol_threshold:
            return self.high_vol_btc_eth if sym_type == SymbolType.BTC_ETH else self.high_vol_altcoin
        if sym_type == SymbolType.BTC_ETH:
            return self.btc_eth_max_leverage
        return self.altcoin_max_leverage

    def _classify_symbol(self, symbol: str) -> SymbolType:
        btc_eth = self.risk_config.get("symbols", {}).get(
            "btc_eth", ["BTC/USDT", "ETH/USDT"]
        )
        if symbol in btc_eth:
            return SymbolType.BTC_ETH
        return SymbolType.ALTCOIN

    def _calc_position_size(self, signal_level: str) -> float:
        """Nexus fund splitting: equity/5 x 33% x signal multiplier."""
        single_portion = self.account_equity / self.total_portions
        base = single_portion * self.position_ratio
        if signal_level == "STRONG_BUY":
            return base * self.strong_mult
        if signal_level == "WEAK_BUY":
            return base * self.weak_mult
        return base

    # ============================================================
    # Circuit breaker
    # ============================================================

    def is_circuit_blocked(self) -> bool:
        """Whether the circuit breaker is currently blocking new entries."""
        if not self.cb_enabled:
            return False
        now = datetime.now()
        if self._cb_block_until and now < self._cb_block_until:
            return True
        if self.daily_loss_pct > self.daily_loss_threshold_pct:
            return True
        if self.weekly_drawdown_pct > self.weekly_drawdown_threshold_pct:
            return True
        return False

    def check_circuit_breaker(self) -> bool:
        """Return True if trading is currently allowed (not blocked)."""
        # Lazy-clean expired block.
        if self._cb_block_until and datetime.now() >= self._cb_block_until:
            self._cb_block_until = None
            self.daily_loss_pct = 0.0
            self.weekly_drawdown_pct = 0.0
            self._save_circuit_breaker()
        return not self.is_circuit_blocked()

    def trigger_circuit_breaker(
        self,
        daily_loss_pct: Optional[float] = None,
        weekly_drawdown_pct: Optional[float] = None,
        block_hours: Optional[int] = None,
    ):
        """Force circuit breaker into BLOCKED state for `block_hours`."""
        if daily_loss_pct is not None:
            self.daily_loss_pct = daily_loss_pct
        if weekly_drawdown_pct is not None:
            self.weekly_drawdown_pct = weekly_drawdown_pct
        self._cb_block_until = datetime.now() + timedelta(
            hours=block_hours or self.cb_cooldown_hours
        )
        self._save_circuit_breaker()
        logger.warning(
            f"Circuit breaker TRIGGERED: daily={self.daily_loss_pct:.2f}% "
            f"weekly={self.weekly_drawdown_pct:.2f}% block_until={self._cb_block_until}"
        )

    def clear_circuit_breaker(self):
        """Manually clear circuit-breaker state (post postmortem)."""
        self.daily_loss_pct = 0.0
        self.weekly_drawdown_pct = 0.0
        self._cb_block_until = None
        self._save_circuit_breaker()
        logger.warning("Circuit breaker manually cleared")

    # ============================================================
    # Dual-layer blacklist management
    # ============================================================

    def add_to_blacklist(
        self,
        symbol: str,
        reason: str = "",
        duration_hours: Optional[float] = None,
        false_breakout: bool = False,
    ):
        """
        Add a symbol to the dynamic blacklist.
        - false_breakout=True -> 24h lock
        - otherwise -> dynamic_blacklist_hours (72h by default)
        Permanent entries should be set via risk_config['blacklist']['permanent'].
        """
        if duration_hours is None:
            duration_hours = (
                self.false_breakout_hours if false_breakout else self.dynamic_blacklist_hours
            )
        unlock_at = datetime.now() + timedelta(hours=duration_hours)
        self.dynamic_blacklist[symbol] = unlock_at
        self._save_blacklist()
        logger.info(
            f"Blacklisted {symbol} for {duration_hours}h "
            f"(reason={reason or 'N/A'}, false_breakout={false_breakout})"
        )

    def is_blacklisted(self, symbol: str) -> bool:
        """Check if a symbol is currently blacklisted (permanent or dynamic)."""
        now = datetime.now()
        normalized = symbol.replace("/", "")
        base_symbol = normalized.replace("USDT", "")
        for variant in (symbol, normalized, base_symbol):
            if variant in self.permanent_blacklist:
                return True
        # Lazy cleanup of expired dynamic entries.
        expired = [s for s, u in self.dynamic_blacklist.items() if now >= u]
        for s in expired:
            self.dynamic_blacklist.pop(s, None)
        if expired:
            self._save_blacklist()
        for variant in (symbol, normalized, base_symbol):
            if variant in self.dynamic_blacklist:
                return True
        return False

    # ============================================================
    # Loss / trade recording
    # ============================================================

    def record_loss(self, loss_amount: float = 0.0, loss_pct: float = 0.0):
        """Record a stop-loss event; bumps daily loss counter & trips breaker."""
        self.daily_loss_count += 1
        if loss_pct > 0:
            self.daily_loss_pct += loss_pct
        if self.daily_loss_pct > self.daily_loss_threshold_pct:
            self.trigger_circuit_breaker(
                daily_loss_pct=self.daily_loss_pct,
                block_hours=self.cb_cooldown_hours,
            )
        else:
            self._save_circuit_breaker()
        if self.daily_loss_count >= self.max_daily_losses:
            logger.warning(
                f"Daily consecutive stop-losses={self.daily_loss_count}, recommend halting"
            )

    def record_trade(self, symbol: str = ""):
        """Record a trade execution (drives daily limit + cooldown)."""
        self.daily_trade_count += 1
        self.last_trade_time = datetime.now()
        if symbol:
            self.daily_trades.append(symbol)

    def record_weekly_drawdown(self, drawdown_pct: float):
        """Update weekly drawdown; trips breaker if threshold breached."""
        self.weekly_drawdown_pct = drawdown_pct
        if drawdown_pct > self.weekly_drawdown_threshold_pct:
            self.trigger_circuit_breaker(weekly_drawdown_pct=drawdown_pct)
        else:
            self._save_circuit_breaker()

    def reset_daily(self):
        """Reset daily counters (call at 00:00)."""
        self.daily_loss_count = 0
        self.daily_trade_count = 0
        self.daily_loss_pct = 0.0
        self.daily_trades.clear()
        self.last_trade_time = None
        self._save_circuit_breaker()

    def check_leverage_redline(self, current_leverage: float) -> bool:
        """Check whether current leverage is approaching the absolute redline."""
        return current_leverage >= self.absolute_redline * 0.8
