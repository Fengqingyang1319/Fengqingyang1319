#!/usr/bin/env python3
"""Nexus Fusion v2.0 — AI 策略优化层

从宏观分析结果 + 信号数据中提取市场状态，结合资金进度阶段，动态调整策略参数。

职责：
  1. ``extract_market_state`` — 从宏观分析结果 + 信号数据判定市场状态 (BULL/BEAR/SIDEWAYS)
  2. ``calc_progress_stage``    — 基于当前权益 vs 初始资金判定进度阶段
  3. ``generate_adjustments``   — 基于市场状态 + 进度阶段输出参数调整建议
  4. ``adjust_config``         — 将调整建议动态应用到 config dict

不负责：
  - 实时交易决策 (那是规则引擎 / RiskManager 的事)
  - 下单 / API 调用 (那是 OrderExecutor 的事)

本模块只接收 config dict 与市场数据，输出参数调整建议，不触碰交易。
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ============================================================
# 枚举与数据类型
# ============================================================

class MarketRegime(Enum):
    """市场状态。"""
    BULL = "BULL"
    BEAR = "BEAR"
    SIDEWAYS = "SIDEWAYS"


class ProgressStage(Enum):
    """资金进度阶段 (相对初始资金 → 目标资金的完成率)。"""
    DRAWDOWN = "drawdown"            # 回撤修复 (<0%)
    SEEDING = "seeding"             # 稳仓试错 (0-10%)
    CLIMBING = "climbing"           # 爬坡 (10-30%)
    ACCELERATING = "accelerating"   # 加速 (30-60%)
    SPRINTING = "sprinting"         # 冲刺 (60-100%)
    ACHIEVED = "achieved"           # 达成 (>=100%)


@dataclass
class MarketState:
    """从宏观分析 + 信号数据中抽取的市场状态快照。"""
    regime: MarketRegime = MarketRegime.SIDEWAYS
    fng_value: int = 50
    macro_score: float = 0.0           # 宏观综合分 (归一 [-1, +1])
    btc_price: float = 0.0
    eth_price: float = 0.0
    ad_ratio: float = 1.0              # 涨跌比
    trend_score: float = 0.0          # 信号综合趋势分


@dataclass
class StrategyAdjustment:
    """策略参数调整建议。

    所有 ``*_adjust`` 字段为 **增量**，叠加到 config 基线值上。
    """
    score_threshold_adjust: float = 0.0       # 评分门槛增量 (+收紧 / -放宽)
    max_positions_adjust: int = 0              # 持仓上限增量
    weight_stable_adjust: float = 0.0         # 稳仓权重增量
    weight_breakout_adjust: float = 0.0       # 爆发仓权重增量
    daily_risk_cap_adjust: float = 0.0         # 日风险上限增量 (百分点)
    reason: str = ""


# ============================================================
# AI 优化器
# ============================================================

class AIOptimizer:
    """AI 策略优化器 — 基于规则+数据动态调参。

    本类只产出参数调整建议并应用到 config dict，不做任何交易决策。

    用法::

        opt = AIOptimizer(config_dict)
        state = opt.extract_market_state(macro_result, signal_data)
        stage = opt.calc_progress_stage(equity, initial, target)
        adj  = opt.generate_adjustments(state, stage, consecutive_empty_days=3)
        new_cfg = opt.adjust_config(config_dict, adj)

        # 便捷编排
        report = opt.analyze(macro_result, equity, initial, target, signal_data)
    """

    # 连续空仓天数 → 评分门槛放宽幅度
    _EMPTY_DAY_THRESHOLDS = (
        (5, -1.5),
        (3, -1.0),
        (2, -0.5),
    )

    def __init__(self, config: Optional[dict] = None) -> None:
        """初始化优化器。

        Args:
            config: 系统配置 dict (settings.yaml 解析结果)。可为 None，
                此时各方法仍可独立调用并使用合理默认值。
        """
        self.config: dict = config or {}
        self.market_state: MarketState = MarketState()
        self.progress_stage: ProgressStage = ProgressStage.DRAWDOWN
        self.consecutive_empty_days: int = 0

    # ============================================================
    # 公开 API
    # ============================================================

    def extract_market_state(
        self,
        macro_result: Any,
        signal_data: Optional[dict] = None,
    ) -> MarketState:
        """从宏观分析结果 + 信号数据提取市场状态。

        Args:
            macro_result: ``MacroAnalyzer.run_analysis()`` 返回的 dict
                (含 ``summary`` / ``markets`` / ``macro`` 节)。
                也兼容 ``MacroResult`` dataclass (鸭子类型)。
            signal_data: 可选的信号数据 dict，可含 ``total_score``,
                ``ad_ratio`` (涨跌比), ``trend_score`` 等字段。

        Returns:
            填充后的 :class:`MarketState`。
        """
        state = MarketState()

        # 宏观综合分 (归一 [-1, +1])
        summary = self._get(macro_result, "summary", macro_result)
        macro_composite = self._get(summary, "macro_composite_score", None)
        macro_score = self._get(macro_result, "macro_score", None)
        if macro_composite is not None:
            state.macro_score = float(macro_composite)
        elif macro_score is not None:
            state.macro_score = float(macro_score)

        # 三市场 regime 字符串 (bull / bull_lean / sideways / bear_lean / bear)
        crypto_regime = self._get(summary, "regime_crypto", "") or ""

        # BTC / ETH 现价 + FNG (run_analysis() 将其置于 markets.crypto)
        markets = self._get(macro_result, "markets", {})
        crypto_block = self._get(markets, "crypto", {}) if isinstance(markets, dict) else {}
        coins = self._get(crypto_block, "coins", {}) if isinstance(crypto_block, dict) else {}
        btc = self._get(coins, "BTC", {}) if isinstance(coins, dict) else {}
        eth = self._get(coins, "ETH", {}) if isinstance(coins, dict) else {}
        state.btc_price = float(self._get(btc, "price", 0.0) or 0.0)
        state.eth_price = float(self._get(eth, "price", 0.0) or 0.0)

        # FNG: markets.crypto.fng_value → top-level fng/fng_value 兜底
        fng = self._get(crypto_block, "fng_value", None)
        if fng is None:
            fng = self._get(macro_result, "fng_value",
                  self._get(macro_result, "fng", 50))
        try:
            state.fng_value = int(fng) if fng is not None else 50
        except (TypeError, ValueError):
            state.fng_value = 50

        # --- 信号数据补充 ---
        if signal_data:
            ad = signal_data.get("ad_ratio")
            if ad is not None:
                try:
                    state.ad_ratio = float(ad)
                except (TypeError, ValueError):
                    pass
            trend = signal_data.get("trend_score", signal_data.get("total_score"))
            if trend is not None:
                try:
                    state.trend_score = float(trend)
                except (TypeError, ValueError):
                    pass

        # --- 判定 regime ---
        state.regime = self._classify_regime(state, crypto_regime)

        # 缓存到实例，便于 analyze() 编排
        self.market_state = state
        return state

    def calc_progress_stage(
        self,
        equity: float,
        initial_capital: float,
        target_capital: float,
    ) -> ProgressStage:
        """基于当前权益 vs 初始资金 / 目标资金判定进度阶段。

        progress = (equity - initial) / (target - initial) * 100

        Args:
            equity: 当前账户权益。
            initial_capital: 初始资金。
            target_capital: 目标资金。

        Returns:
            对应的 :class:`ProgressStage`。
        """
        if target_capital <= initial_capital:
            # 无明确目标 → 仅按相对盈亏判定
            progress = 0.0 if equity >= initial_capital else -1.0
        else:
            progress = (equity - initial_capital) / (target_capital - initial_capital) * 100

        if progress < 0:
            stage = ProgressStage.DRAWDOWN
        elif progress < 10:
            stage = ProgressStage.SEEDING
        elif progress < 30:
            stage = ProgressStage.CLIMBING
        elif progress < 60:
            stage = ProgressStage.ACCELERATING
        elif progress < 100:
            stage = ProgressStage.SPRINTING
        else:
            stage = ProgressStage.ACHIEVED

        self.progress_stage = stage
        return stage

    def generate_adjustments(
        self,
        market_state: Optional[MarketState] = None,
        progress_stage: Optional[ProgressStage] = None,
        consecutive_empty_days: int = 0,
    ) -> StrategyAdjustment:
        """基于市场状态 + 进度阶段生成参数调整建议。

        Args:
            market_state: 市场状态快照 (None 时使用实例缓存)。
            progress_stage: 进度阶段 (None 时使用实例缓存)。
            consecutive_empty_days: 连续空仓天数 (连续无开仓时逐步放宽门槛)。

        Returns:
            :class:`StrategyAdjustment` 增量建议。
        """
        state = market_state or self.market_state
        stage = progress_stage or self.progress_stage
        regime = state.regime

        adj = StrategyAdjustment()
        reasons: list[str] = []

        # ---- 进度阶段调整 ----
        if stage == ProgressStage.DRAWDOWN:
            # 回撤修复期：收紧门槛、降低风险 (除非 BEAR 市场做空方向正确)
            if regime != MarketRegime.BEAR:
                adj.score_threshold_adjust += 0.5
                adj.max_positions_adjust -= 1
                adj.daily_risk_cap_adjust -= 0.02
            reasons.append("回撤修复期：收紧门槛、降低风险")
        elif stage == ProgressStage.SEEDING:
            # 稳仓试错期：保守配置、标准门槛
            adj.max_positions_adjust -= 1
            reasons.append("稳仓试错期：保守配置、标准门槛")
        elif stage == ProgressStage.CLIMBING:
            # 爬坡期：略微放宽门槛、小幅加仓
            adj.score_threshold_adjust -= 0.3
            adj.weight_breakout_adjust += 0.05
            reasons.append("爬坡期：略微放宽门槛、小幅加仓")
        elif stage == ProgressStage.ACCELERATING:
            # 加速期：提升爆发仓权重
            adj.score_threshold_adjust -= 0.5
            adj.weight_breakout_adjust += 0.10
            adj.weight_stable_adjust -= 0.10
            reasons.append("加速期：提升爆发仓权重")
        elif stage == ProgressStage.SPRINTING:
            # 冲刺期：最大化激进配置
            adj.score_threshold_adjust -= 1.0
            adj.max_positions_adjust += 1
            adj.weight_breakout_adjust += 0.15
            adj.weight_stable_adjust -= 0.10
            adj.daily_risk_cap_adjust += 0.01
            reasons.append("冲刺期：最大化激进配置")
        elif stage == ProgressStage.ACHIEVED:
            # 目标达成：锁定利润、降低风险
            adj.score_threshold_adjust += 1.0
            adj.max_positions_adjust -= 2
            adj.daily_risk_cap_adjust -= 0.03
            adj.weight_stable_adjust += 0.10
            reasons.append("目标达成：锁定利润、降低风险")

        # ---- 连续空仓调整 (逐步放宽门槛以激活开仓) ----
        for days, delta in self._EMPTY_DAY_THRESHOLDS:
            if consecutive_empty_days >= days:
                adj.score_threshold_adjust += delta
                reasons.append(f"连空{consecutive_empty_days}天：门槛{delta:+.1f}")
                break

        # ---- 市场状态叠加 ----
        if regime == MarketRegime.BEAR:
            # 偏空市场：优先做空，略微放宽门槛以释放做空信号
            adj.score_threshold_adjust -= 0.5
            reasons.append("空头市场：优先做空策略")
        elif regime == MarketRegime.BULL:
            # 多头市场：略微提升爆发仓权重
            adj.weight_breakout_adjust += 0.05
            reasons.append("多头市场：偏向爆发仓")

        adj.reason = "；".join(reasons) if reasons else "标准配置"
        logger.debug(
            "AI adjustment: stage=%s regime=%s empty_days=%d → "
            "score%+.2f pos%+d w_stable%+.2f w_breakout%+.2f cap%+.3f",
            stage.value, regime.value, consecutive_empty_days,
            adj.score_threshold_adjust, adj.max_positions_adjust,
            adj.weight_stable_adjust, adj.weight_breakout_adjust,
            adj.daily_risk_cap_adjust,
        )
        return adj

    def adjust_config(
        self,
        config: Optional[dict] = None,
        adjustment: Optional[StrategyAdjustment] = None,
    ) -> dict:
        """将调整建议动态应用到 config dict。

        返回 **深拷贝** 的新 config (不修改原 dict)，包含以下键的增量调整：

          - ``config["signal"]["unified_score_threshold"]`` += score_threshold_adjust
          - ``config["risk"]["max_positions"]``            += max_positions_adjust (默认 5)
          - ``config["stable"]["weight"]``                 += weight_stable_adjust (钳到 [0,1])
          - ``config["breakout"]["weight"]``               += weight_breakout_adjust (钳到 [0,1])
          - ``config["stop_loss"]["daily_risk_cap_pct"]``  += daily_risk_cap_adjust (钳到 [1,10])

        Args:
            config: 原始 config dict (None 时使用实例缓存)。
            adjustment: 调整建议 (None 时按当前 state/stage 重新计算)。

        Returns:
            应用了调整后的新 config dict。
        """
        cfg = copy.deepcopy(config if config is not None else self.config)
        if adjustment is None:
            adjustment = self.generate_adjustments()

        signal_cfg = cfg.setdefault("signal", {})
        risk_cfg = cfg.setdefault("risk", {})
        stable_cfg = cfg.setdefault("stable", {})
        breakout_cfg = cfg.setdefault("breakout", {})
        stop_cfg = cfg.setdefault("stop_loss", {})

        # 评分门槛
        base_threshold = float(signal_cfg.get("unified_score_threshold", 6.5))
        signal_cfg["unified_score_threshold"] = round(
            max(0.0, base_threshold + adjustment.score_threshold_adjust), 3
        )

        # 持仓上限 (config 无显式字段时默认 5)
        base_pos = int(risk_cfg.get("max_positions", 5))
        risk_cfg["max_positions"] = max(1, base_pos + adjustment.max_positions_adjust)

        # 仓位权重 (钳到 [0,1])
        base_stable = float(stable_cfg.get("weight", 0.30))
        stable_cfg["weight"] = round(max(0.0, min(1.0, base_stable + adjustment.weight_stable_adjust)), 3)
        base_breakout = float(breakout_cfg.get("weight", 0.70))
        breakout_cfg["weight"] = round(
            max(0.0, min(1.0, base_breakout + adjustment.weight_breakout_adjust)), 3
        )

        # 日风险上限 (百分点, 钳到 [1,10])
        base_cap = float(stop_cfg.get("daily_risk_cap_pct", 6.0))
        stop_cfg["daily_risk_cap_pct"] = round(
            max(1.0, min(10.0, base_cap + adjustment.daily_risk_cap_adjust)), 3
        )

        # 记录本次调整元信息 (便于下游追溯)
        cfg.setdefault("_ai_adjustment", {})
        cfg["_ai_adjustment"].update({
            "score_threshold_adjust": adjustment.score_threshold_adjust,
            "max_positions_adjust": adjustment.max_positions_adjust,
            "weight_stable_adjust": adjustment.weight_stable_adjust,
            "weight_breakout_adjust": adjustment.weight_breakout_adjust,
            "daily_risk_cap_adjust": adjustment.daily_risk_cap_adjust,
            "reason": adjustment.reason,
            "applied_at": datetime.now().isoformat(timespec="seconds"),
        })
        return cfg

    # ============================================================
    # 便捷编排
    # ============================================================

    def analyze(
        self,
        macro_result: Any,
        equity: float,
        initial_capital: float,
        target_capital: float,
        signal_data: Optional[dict] = None,
        consecutive_empty_days: Optional[int] = None,
    ) -> dict:
        """综合分析：抽取状态 → 判定阶段 → 生成建议 → 输出完整报告。

        Args:
            macro_result: 宏观分析结果 (dict 或 MacroResult)。
            equity: 当前权益。
            initial_capital: 初始资金。
            target_capital: 目标资金。
            signal_data: 可选信号数据 dict。
            consecutive_empty_days: 连续空仓天数 (None 时沿用实例缓存)。

        Returns:
            完整分析报告 dict (含状态、阶段、调整建议、有效参数)。
        """
        state = self.extract_market_state(macro_result, signal_data)
        stage = self.calc_progress_stage(equity, initial_capital, target_capital)
        empty_days = (
            self.consecutive_empty_days if consecutive_empty_days is None
            else consecutive_empty_days
        )
        adj = self.generate_adjustments(state, stage, empty_days)

        progress = 0.0
        if target_capital > initial_capital:
            progress = (equity - initial_capital) / (target_capital - initial_capital) * 100

        # 预估剩余天数所需日化收益 (基于线性外推)
        remaining_days = self._estimate_remaining_days(
            equity, initial_capital, target_capital
        )
        required_daily = self._required_daily_return(equity, target_capital, remaining_days)

        return {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "equity": round(equity, 2),
            "start_equity": initial_capital,
            "target": target_capital,
            "progress_pct": round(progress, 2),
            "progress_stage": stage.value,
            "remaining_days": remaining_days,
            "required_daily_return_pct": round(required_daily, 2),
            "market_regime": state.regime.value,
            "fng": state.fng_value,
            "macro_score": round(state.macro_score, 3),
            "btc_price": state.btc_price,
            "eth_price": state.eth_price,
            "ad_ratio": round(state.ad_ratio, 3),
            "trend_score": round(state.trend_score, 2),
            "consecutive_empty_days": empty_days,
            "adjustment": {
                "score_threshold_adjust": adj.score_threshold_adjust,
                "max_positions_adjust": adj.max_positions_adjust,
                "weight_stable_adjust": adj.weight_stable_adjust,
                "weight_breakout_adjust": adj.weight_breakout_adjust,
                "daily_risk_cap_adjust": adj.daily_risk_cap_adjust,
                "reason": adj.reason,
            },
            "effective_params": {
                "unified_score_threshold": round(
                    float(self.config.get("signal", {}).get("unified_score_threshold", 6.5))
                    + adj.score_threshold_adjust, 3
                ),
                "max_positions": max(
                    1, int(self.config.get("risk", {}).get("max_positions", 5))
                    + adj.max_positions_adjust
                ),
                "stable_weight": round(max(0.0, min(1.0,
                    float(self.config.get("stable", {}).get("weight", 0.30))
                    + adj.weight_stable_adjust)), 3),
                "breakout_weight": round(max(0.0, min(1.0,
                    float(self.config.get("breakout", {}).get("weight", 0.70))
                    + adj.weight_breakout_adjust)), 3),
                "daily_risk_cap_pct": round(max(1.0, min(10.0,
                    float(self.config.get("stop_loss", {}).get("daily_risk_cap_pct", 6.0))
                    + adj.daily_risk_cap_adjust)), 3),
            },
        }

    # ============================================================
    # 内部工具
    # ============================================================

    def _classify_regime(self, state: MarketState, crypto_regime: str) -> MarketRegime:
        """综合宏观综合分 + 三市场 regime 字符串判定市场状态。"""
        score = state.macro_score
        reg_lower = (crypto_regime or "").lower()

        # 显式 bull / bear 优先
        if reg_lower.startswith("bull") or score > 0.2:
            return MarketRegime.BULL
        if reg_lower.startswith("bear") or score < -0.2:
            return MarketRegime.BEAR

        # FNG 极端值兜底
        if state.fng_value >= 75:
            return MarketRegime.BULL
        if state.fng_value <= 25:
            return MarketRegime.BEAR

        return MarketRegime.SIDEWAYS

    @staticmethod
    def _estimate_remaining_days(
        equity: float, initial: float, target: float,
    ) -> int:
        """基于线性外推预估到达目标剩余天数 (与系统时间窗一致)。"""
        today = date.today()
        # 无 start/end 日期时退化为保守 30 天预估
        try:
            from datetime import timedelta
            natural = 30
            gained = equity - initial
            if gained <= 0:
                return natural
            delta = target - equity
            linear_proj = int(round(max(delta * 1 / gained, 0))) if gained else natural
            return min(linear_proj, natural)
        except Exception:
            return 30

    @staticmethod
    def _required_daily_return(equity: float, target: float, remaining_days: int) -> float:
        """计算剩余天数内所需的日化复利收益率 (百分比)。"""
        if equity <= 0 or remaining_days <= 0:
            return 0.0
        try:
            return ((target / equity) ** (1.0 / remaining_days) - 1.0) * 100.0
        except (ValueError, ZeroDivisionError, OverflowError):
            return 0.0

    @staticmethod
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        """兼容 dict / dataclass / 对象的取值助手。"""
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)


def get_optimizer(config: Optional[dict] = None) -> AIOptimizer:
    """获取 :class:`AIOptimizer` 实例的便捷工厂。"""
    return AIOptimizer(config)
