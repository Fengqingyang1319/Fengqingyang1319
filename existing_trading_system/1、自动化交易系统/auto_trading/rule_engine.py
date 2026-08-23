#!/usr/bin/env python3
"""核心规则引擎 — 所有硬约束的最终防线

职责：
  1. 开仓前置校验（保证金/笔数/冷却期/黑名单/熔断）
  2. 盈亏比强制验证（必须 ≥ 3:1 才放行）
  3. 期望值强制校验（EV > 0 才推荐）
  4. 仓位大小自动计算（9步仓位计算法）
  5. 熔断机制管理

设计原则：
  - 规则引擎是"最后一道闸门"，AI不能绕过
  - 所有校验返回 (approved: bool, reason: str) 元组
  - 规则失败时明确标注被哪条规则拦截
"""

from __future__ import annotations

import json
import os
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

from .config import TradingConfig, get_config, get_equity, V35_CONFIG_PATH

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CIRCUIT_BREAKER_PATH = os.path.join(PROJECT_ROOT, "circuit_breaker_state.json")
BLACKLIST_PATH = os.path.join(PROJECT_ROOT, "blacklist.json")
LOCKLIST_PATH = os.path.join(PROJECT_ROOT, "defense_locklist.json")

logger = logging.getLogger("auto_trading.rule_engine")


# ============================================================
# 数据类型
# ============================================================

class SignalType(Enum):
    STABLE_LONG = "stable_long"      # 稳仓做多
    BREAKOUT_LONG = "breakout_long"  # 爆发仓做多
    SHORT = "short"                  # 做空


class RuleResult(Enum):
    APPROVED = "APPROVED"
    REJECTED_COOLDOWN = "REJECTED_COOLDOWN"
    REJECTED_CIRCUIT_BREAKER = "REJECTED_CIRCUIT_BREAKER"
    REJECTED_BLACKLIST = "REJECTED_BLACKLIST"
    REJECTED_POSITION_LIMIT = "REJECTED_POSITION_LIMIT"
    REJECTED_MARGIN_EXCEEDED = "REJECTED_MARGIN_EXCEEDED"
    REJECTED_RR_INSUFFICIENT = "REJECTED_RR_INSUFFICIENT"
    REJECTED_EV_NEGATIVE = "REJECTED_EV_NEGATIVE"
    REJECTED_DAILY_LIMIT = "REJECTED_DAILY_LIMIT"
    REJECTED_RISK_EXCEEDED = "REJECTED_RISK_EXCEEDED"
    REJECTED_GATE_FAILED = "REJECTED_GATE_FAILED"
    REJECTED_SCORE_INSUFFICIENT = "REJECTED_SCORE_INSUFFICIENT"


@dataclass
class TradeSignal:
    """交易信号 — 从 v3.7 分析报告 / 独立三市场分析提取"""
    symbol: str                          # 交易对（如 "ETHUSDT" 或 "XAUUSD"、"SPY"）
    signal_type: SignalType              # 信号类型
    direction: str                       # "long" 或 "short"
    entry_price: float                   # 入场价
    stop_loss_pct: float                 # 止损百分比
    take_profit_pct: float               # 止盈百分比（tp1）
    score: float = 0.0                   # v3.7 评分 / 独立分析 10 分制
    volume_24h: float = 0.0              # 24h成交量
    atr_pct: float = 0.0                 # ATR百分比
    atr14_value: float = 0.0             # 真实 ATR(14)
    funding_rate: float = 0.0            # 资金费率
    risk_usd: float = 0.0                # 计划风险金额
    gate_passed: bool = False            # 稳仓门槛是否通过
    ev_pct: float = 0.0                  # 期望值百分比
    rr_ratio: float = 0.0                # 净盈亏比
    reason: str = ""                     # 信号理由
    market: str = "crypto"               # ★ 三市场来源：crypto / us_stocks / gold / cross_market（独立分析新增）
    extra: dict = None                   # ★ 扩展字段：独立分析的 regime / weight / rank / source 等（不会影响旧代码默认值为 None 的分支）


@dataclass
class RuleCheckResult:
    """规则检查结果"""
    approved: bool
    result: RuleResult
    reason: str
    suggested_position_size: float = 0.0     # 建议仓位价值(USDT)
    suggested_margin: float = 0.0             # 建议保证金
    suggested_sl_price: float = 0.0           # 建议止损价
    suggested_tp_price: float = 0.0           # 建议止盈价


# ============================================================
# 规则引擎主类
# ============================================================

class RuleEngine:
    """交易规则引擎 — 所有硬约束的最终执行者"""

    def __init__(self):
        self.config = get_config()
        self.daily_trades: List[TradeSignal] = []
        self.last_trade_time: Optional[datetime] = None
        self._load_state()

    def _load_state(self):
        """加载熔断/黑名单等状态"""
        # 读取熔断状态
        if os.path.exists(CIRCUIT_BREAKER_PATH):
            try:
                with open(CIRCUIT_BREAKER_PATH) as f:
                    cb = json.load(f)
                if cb.get("level") == "BLOCKED":
                    self.config.circuit_breaker_active = True
            except Exception:
                pass

        # 读取黑名单合集
        self.blacklist: Set[str] = set()
        self._load_blacklist()

    def _load_blacklist(self):
        """加载多层黑名单"""
        # v35_config.json 永久黑名单
        try:
            with open(V35_CONFIG_PATH) as f:
                v35 = json.load(f)
            perma = (v35.get("automation_defenses", {})
                     .get("symbol_blacklist_v37", {})
                     .get("permanent_blacklist_symbols", []))
            self.blacklist.update(perma)
        except Exception:
            pass

        # defense_locklist.json
        if os.path.exists(LOCKLIST_PATH):
            try:
                with open(LOCKLIST_PATH) as f:
                    data = json.load(f)
                entries = data.get("entries", {})
                now = datetime.now()
                for sym, info in entries.items():
                    unlock_str = info.get("unlock_at", "")
                    if unlock_str:
                        try:
                            if now < datetime.fromisoformat(unlock_str):
                                self.blacklist.add(sym)
                        except Exception:
                            self.blacklist.add(sym)
                    else:
                        self.blacklist.add(sym)
            except Exception:
                pass

        # blacklist.json
        if os.path.exists(BLACKLIST_PATH):
            try:
                with open(BLACKLIST_PATH) as f:
                    data = json.load(f)
                now = datetime.now()
                for s in data.get("symbols", []):
                    sym = s.get("symbol", "")
                    lu = s.get("lock_until", "")
                    if lu:
                        try:
                            if now < datetime.fromisoformat(lu):
                                self.blacklist.add(sym)
                        except Exception:
                            pass
            except Exception:
                pass

    # ============================================================
    # 核心检查方法
    # ============================================================

    def check_signal(self, signal: TradeSignal, market_regime: str = None) -> RuleCheckResult:
        """对交易信号执行全量规则检查，返回通过/拒绝+原因
        
        Args:
            market_regime: "BULL"/"BEAR"/"SIDEWAYS" — v4.1 方向过滤
        """

        equity = get_equity()
        cfg = self.config
        now = datetime.now()

        # --- 0. 方向过滤 (v4.1) ---
        if market_regime:
            if market_regime == "BULL" and signal.direction == "short":
                return RuleCheckResult(approved=False, result=RuleResult.REJECTED_GATE_FAILED,
                    reason="多头市场禁止做空")
            if market_regime == "BEAR" and signal.direction == "long":
                return RuleCheckResult(approved=False, result=RuleResult.REJECTED_GATE_FAILED,
                    reason="空头市场禁止做多")

        # --- 1. 熔断检查 ---
        if cfg.circuit_breaker_active:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_CIRCUIT_BREAKER,
                reason="熔断生效中，禁止所有开仓。先运行 trade_attribution.py 复盘后手动重置"
            )

        # --- 2. 黑名单检查 ---
        base_symbol = signal.symbol.replace("USDT", "")
        if signal.symbol in self.blacklist or base_symbol in self.blacklist:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_BLACKLIST,
                reason=f"{signal.symbol} 在黑名单中，禁止交易"
            )

        # --- 3. 每日交易笔数限制 ---
        if len(self.daily_trades) >= cfg.risk.max_daily_trades:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_DAILY_LIMIT,
                reason=f"已达每日最大交易笔数 ({cfg.risk.max_daily_trades}笔)"
            )

        # --- 4. 冷却期检查 ---
        if self.last_trade_time and cfg.risk.cooldown_minutes > 0:
            cooldown_end = self.last_trade_time + timedelta(minutes=cfg.risk.cooldown_minutes)
            if now < cooldown_end:
                remaining = int((cooldown_end - now).total_seconds() / 60) + 1
                return RuleCheckResult(
                    approved=False,
                    result=RuleResult.REJECTED_COOLDOWN,
                    reason=f"冷却期中，还需等待 {remaining} 分钟"
                )

        # --- 5. 评分门槛检查 (v4.1: 统一6.5) ---
        UNIFIED_THRESHOLD = 6.5
        if signal.score < UNIFIED_THRESHOLD:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_SCORE_INSUFFICIENT,
                reason=f"评分 {signal.score:.1f} < 统一门槛 {UNIFIED_THRESHOLD}"
            )

        # --- 6. 稳仓门槛检查 ---
        if signal.signal_type == SignalType.STABLE_LONG:
            if not signal.gate_passed:
                return RuleCheckResult(
                    approved=False,
                    result=RuleResult.REJECTED_GATE_FAILED,
                    reason="稳仓进场门槛未通过（需 MA突破 AND 量能放大 AND RR≥3:1）"
                )

        # --- 7. 盈亏比检查 (v4.1: 震荡市用不同阈值) ---
        rr = signal.rr_ratio if signal.rr_ratio > 0 else self._calc_rr(signal)
        rr_min = cfg.risk.net_rr_sideways if market_regime == "SIDEWAYS" else cfg.risk.net_rr_min
        if rr < rr_min:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_RR_INSUFFICIENT,
                reason=f"净盈亏比 {rr:.2f}:1 < 最低要求 {rr_min}:1 ({market_regime or 'N/A'})"
            )

        # --- 8. 期望值检查 ---
        ev = signal.ev_pct if signal.ev_pct != 0 else self._calc_ev(signal)
        if ev <= 0:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_EV_NEGATIVE,
                reason=f"期望值 {ev:.2f}% ≤ 0，不交易"
            )

        # --- 9. 仓位计算 ---
        pos_calc = self._calc_position(signal, equity)
        if pos_calc is None:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_MARGIN_EXCEEDED,
                reason="仓位计算失败"
            )

        margin = pos_calc["margin"]
        max_margin = equity * cfg.risk.single_position_margin_cap_pct

        if margin > max_margin:
            return RuleCheckResult(
                approved=False,
                result=RuleResult.REJECTED_MARGIN_EXCEEDED,
                reason=f"保证金 ${margin:.2f} > 上限 ${max_margin:.2f}"
            )

        # --- 10. 全部通过 ---
        return RuleCheckResult(
            approved=True,
            result=RuleResult.APPROVED,
            reason="全部规则通过",
            suggested_position_size=pos_calc["position_value"],
            suggested_margin=margin,
            suggested_sl_price=pos_calc["sl_price"],
            suggested_tp_price=pos_calc["tp_price"],
        )

    # ============================================================
    # 辅助计算
    # ============================================================

    def _calc_rr(self, signal: TradeSignal) -> float:
        """计算净盈亏比（扣手续费后）"""
        fee = self.config.risk.fee_rate_total_pct * 100  # 转为百分比
        return (signal.take_profit_pct - fee) / (signal.stop_loss_pct + fee)

    def _calc_ev(self, signal: TradeSignal) -> float:
        """计算期望值百分比"""
        if signal.signal_type == SignalType.STABLE_LONG:
            wr = self.config.stable.win_rate_assumption
        elif signal.signal_type == SignalType.BREAKOUT_LONG:
            wr = self.config.breakout.win_rate_assumption
        else:
            wr = self.config.short.win_rate_assumption

        fee = self.config.risk.fee_rate_total_pct * 100
        return wr * (signal.take_profit_pct - fee) - (1 - wr) * (signal.stop_loss_pct + fee)

    def _calc_position(self, signal: TradeSignal, equity: float) -> Optional[dict]:
        """仓位计算 (v4.1: 稳仓30%/爆发仓70%)"""
        cfg = self.config

        # ② 单日总风险
        daily_risk = equity * cfg.risk.daily_risk_cap_pct  # 6%

        # ③ 单笔风险分配 (v4.1: 稳仓30%, 爆发仓70%)
        if signal.signal_type == SignalType.STABLE_LONG:
            single_risk = daily_risk * cfg.stable.weight  # 30%
        else:
            single_risk = daily_risk * cfg.breakout.weight  # 70%

        # ④ 止损幅度
        sl_pct = signal.stop_loss_pct

        # ⑤ 仓位价值
        position_value = single_risk / (sl_pct / 100)

        # ⑥ 保证金
        margin = position_value / cfg.risk.leverage_fixed

        # ⑦ 手续费
        fee = position_value * cfg.risk.fee_rate_total_pct

        # ⑧ 净盈亏比验证
        tp_value = position_value * (signal.take_profit_pct / 100)
        net_rr = (tp_value - fee) / (single_risk)
        if net_rr < cfg.risk.net_rr_min:
            return None

        # ⑨ 硬约束检查
        max_margin = equity * cfg.risk.single_position_margin_cap_pct
        if margin > max_margin:
            return None

        entry = signal.entry_price
        if signal.direction == "long":
            sl_price = entry * (1 - sl_pct / 100)
            tp_price = entry * (1 + signal.take_profit_pct / 100)
        else:
            sl_price = entry * (1 + sl_pct / 100)
            tp_price = entry * (1 - signal.take_profit_pct / 100)

        return {
            "position_value": round(position_value, 2),
            "margin": round(margin, 2),
            "risk_usd": round(single_risk, 2),
            "fee_est": round(fee, 2),
            "sl_price": round(sl_price, 6),
            "tp_price": round(tp_price, 6),
            "leverage": cfg.risk.leverage_fixed,
        }

    def record_trade(self, signal: TradeSignal):
        """记录一次交易（用于冷却期/日限制）"""
        self.daily_trades.append(signal)
        self.last_trade_time = datetime.now()

    def reset_daily(self):
        """重置每日计数（每日0点调用）"""
        self.daily_trades.clear()

    def get_daily_summary(self) -> dict:
        """获取当日交易摘要"""
        return {
            "trades_today": len(self.daily_trades),
            "max_daily": self.config.risk.max_daily_trades,
            "in_cooldown": self._in_cooldown(),
            "circuit_breaker": self.config.circuit_breaker_active,
            "blacklist_count": len(self.blacklist),
        }

    def _in_cooldown(self) -> bool:
        if not self.last_trade_time:
            return False
        cooldown_end = self.last_trade_time + timedelta(minutes=self.config.risk.cooldown_minutes)
        return datetime.now() < cooldown_end

    def disable_circuit_breaker(self):
        """手动解除熔断（需要确认操作）"""
        self.config.circuit_breaker_active = False
        if os.path.exists(CIRCUIT_BREAKER_PATH):
            try:
                with open(CIRCUIT_BREAKER_PATH) as f:
                    cb = json.load(f)
                cb["level"] = "CLEARED"
                cb["cleared_at"] = datetime.now().isoformat()
                with open(CIRCUIT_BREAKER_PATH, "w") as f:
                    json.dump(cb, f, indent=2, default=str)
            except Exception:
                pass
        logger.warning("⚠️ 熔断已手动解除")


# ============================================================
# 全局单例
# ============================================================

_engine_instance: Optional[RuleEngine] = None


def get_rule_engine() -> RuleEngine:
    global _engine_instance
    if _engine_instance is None:
        _engine_instance = RuleEngine()
    return _engine_instance
