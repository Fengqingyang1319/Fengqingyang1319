#!/usr/bin/env python3
"""AI 策略优化层 — 从市场数据和报告文本中提取信号，动态调整策略参数

职责：
  1. 从每日报告提取市场状态（牛/熊/震荡）
  2. 动态调整评分阈值（基于目标达成率、连续空仓天数等）
  3. 动态调整仓位权重（基于进度阶段）
  4. 生成策略优化建议

不负责：
  - 实时交易决策（那是规则引擎的事）
  - API调用（那是executor的事）
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, date
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .config import get_config, get_equity, TradingConfig

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

logger = logging.getLogger("auto_trading.ai_optimizer")


# ============================================================
# 数据类型
# ============================================================

class MarketRegime(Enum):
    BULL = "BULL"
    BEAR = "BEAR"
    SIDEWAYS = "SIDEWAYS"


class ProgressStage(Enum):
    DRAWDOWN = "drawdown"       # 回撤修复 (<0%)
    SEEDING = "seeding"          # 稳仓试错 (0-10%)
    CLIMBING = "climbing"        # 爬坡 (10-30%)
    ACCELERATING = "accelerating"  # 加速 (30-60%)
    SPRINTING = "sprinting"      # 冲刺 (60-100%)
    ACHIEVED = "achieved"        # 达成 (>=100%)


@dataclass
class MarketState:
    regime: MarketRegime = MarketRegime.SIDEWAYS
    fng_value: int = 50
    macro_score: float = 0.0
    btc_price: float = 0.0
    eth_price: float = 0.0
    ad_ratio: float = 1.0         # 涨跌比
    trend_score: float = 0.0


@dataclass
class StrategyAdjustment:
    """策略参数调整建议"""
    score_threshold_adjust: float = 0.0        # 评分门槛调整
    max_positions_adjust: int = 0              # 持仓上限调整
    weight_stable_adjust: float = 0.0          # 稳仓权重调整
    weight_breakout_adjust: float = 0.0        # 爆发仓权重调整
    daily_risk_cap_adjust: float = 0.0         # 日风险上限调整
    reason: str = ""


# ============================================================
# AI 优化器
# ============================================================

class AIOptimizer:
    """AI策略优化器 — 基于规则+数据动态调参"""

    def __init__(self):
        self.config = get_config()
        self.market_state = MarketState()
        self.progress_stage = ProgressStage.DRAWDOWN
        self.consecutive_empty_days = 0
        self._load_state()

    def _load_state(self):
        """从最新报告加载状态"""
        self._load_consecutive_empty()

    def _find_report_path(self):
        """查找最新报告路径：v41优先，v35兜底"""
        today = datetime.now().strftime('%Y%m%d')
        v41_path = os.path.join(PROJECT_ROOT, f"v41_daily_report_{today}.md")
        if os.path.exists(v41_path):
            return v41_path
        v35_path = os.path.join(PROJECT_ROOT, f"v35_daily_report_{today}.md")
        if os.path.exists(v35_path):
            return v35_path
        import glob
        v41_files = sorted(glob.glob(os.path.join(PROJECT_ROOT, "v41_daily_report_*.md")), reverse=True)
        if v41_files:
            return v41_files[0]
        v35_files = sorted(glob.glob(os.path.join(PROJECT_ROOT, "v35_daily_report_*.md")), reverse=True)
        return v35_files[0] if v35_files else None

    def _load_consecutive_empty(self):
        """读取连续空仓天数"""
        # 从最新报告检查
        report_path = self._find_report_path()
        if report_path and os.path.exists(report_path):
            with open(report_path, "r", encoding="utf-8") as f:
                content = f.read()
            # 检查是否空仓
            if "今日空仓" in content or "保留额度" in content:
                # 尝试从内容中找到连续天数
                m = re.search(r"连续\s*(?:空仓)?\s*(\d+)\s*(?:天|日)", content)
                if m:
                    self.consecutive_empty_days = int(m.group(1))
                else:
                    self.consecutive_empty_days = 1
            else:
                self.consecutive_empty_days = 0

    def analyze(self) -> dict:
        """综合分析，返回状态+建议"""
        equity = get_equity()
        cfg = self.config

        # 市场状态
        self._detect_market_regime()

        # 进度阶段 (v4.1: DRAWDOWN 放宽到 -2%，小浮亏不触发限制)
        start_eq = cfg.capital.start_equity
        target = cfg.capital.target_capital
        progress = (equity - start_eq) / (target - start_eq) * 100 if target > start_eq else 0

        if progress < -2:
            self.progress_stage = ProgressStage.DRAWDOWN
        elif progress < 10:
            self.progress_stage = ProgressStage.SEEDING
        elif progress < 30:
            self.progress_stage = ProgressStage.CLIMBING
        elif progress < 60:
            self.progress_stage = ProgressStage.ACCELERATING
        elif progress < 100:
            self.progress_stage = ProgressStage.SPRINTING
        else:
            self.progress_stage = ProgressStage.ACHIEVED

        # 策略调整
        adjustment = self._compute_adjustments()

        # 计算剩余天数
        today = date.today()
        try:
            start = datetime.strptime(cfg.capital.start_date, "%Y-%m-%d").date()
            end = datetime.strptime(cfg.capital.end_date, "%Y-%m-%d").date()
            elapsed = max((today - start).days, 1)
            natural_remaining = max((end - today).days, 0)
            gained = equity - start_eq
            if gained <= 0:
                remaining_days = natural_remaining
            else:
                delta = target - equity
                linear_proj = int(round(max(delta * elapsed / gained, 0)))
                remaining_days = min(linear_proj, natural_remaining)
        except Exception:
            remaining_days = 24

        required_daily = ((target / equity) ** (1 / max(remaining_days, 1)) - 1) * 100

        return {
            "timestamp": datetime.now().isoformat(),
            "equity": round(equity, 2),
            "start_equity": start_eq,
            "target": target,
            "progress_pct": round(progress, 1),
            "progress_stage": self.progress_stage.value,
            "remaining_days": remaining_days,
            "required_daily_return_pct": round(required_daily, 2),
            "market_regime": self.market_state.regime.value,
            "fng": self.market_state.fng_value,
            "macro_score": self.market_state.macro_score,
            "consecutive_empty_days": self.consecutive_empty_days,
            "adjustment": {
                "score_threshold_adjust": adjustment.score_threshold_adjust,
                "max_positions_adjust": adjustment.max_positions_adjust,
                "weight_stable_adjust": adjustment.weight_stable_adjust,
                "weight_breakout_adjust": adjustment.weight_breakout_adjust,
                "daily_risk_cap_adjust": adjustment.daily_risk_cap_adjust,
                "reason": adjustment.reason,
            },
            "effective_params": {
                "breakout_score_threshold": self.config.breakout.score_threshold + adjustment.score_threshold_adjust,
                "short_score_threshold": self.config.short.score_threshold + adjustment.score_threshold_adjust,
                "max_positions": self.config.risk.max_positions + adjustment.max_positions_adjust,
                "stable_weight": self.config.stable.weight + adjustment.weight_stable_adjust,
                "breakout_weight": self.config.breakout.weight + adjustment.weight_breakout_adjust,
                "daily_risk_cap_pct": self.config.risk.daily_risk_cap_pct + adjustment.daily_risk_cap_adjust,
            }
        }

    def _detect_market_regime(self):
        """从报告/数据检测市场状态"""
        # 尝试从 FNG API 获取
        try:
            import requests
            resp = requests.get("https://api.alternative.me/fng/?limit=1", timeout=10)
            data = resp.json()
            fng = int(data.get("data", [{}])[0].get("value", 50))
            self.market_state.fng_value = fng
        except Exception:
            fng = 50

        # 从最新报告提取宏观评分
        report_path = self._find_report_path()
        if report_path and os.path.exists(report_path):
            with open(report_path, "r", encoding="utf-8") as f:
                content = f.read()

            # 提取宏观评分
            macro_m = re.search(r"综合.*?[-−]?(\d+\.\d+)", content)
            if macro_m:
                self.market_state.macro_score = -abs(float(macro_m.group(1))) if "偏空" in content else float(macro_m.group(1))

            # 提取市场状态
            if "BEAR" in content or "空头" in content:
                self.market_state.regime = MarketRegime.BEAR
            elif "BULL" in content or "多头" in content:
                self.market_state.regime = MarketRegime.BULL
            else:
                self.market_state.regime = MarketRegime.SIDEWAYS

            # 提取BTC和ETH价格
            btc_m = re.search(r"BTCUSDT.*?\$([0-9,]+\.[0-9]+)", content)
            eth_m = re.search(r"ETHUSDT.*?\$([0-9,]+\.[0-9]+)", content)
            if btc_m:
                self.market_state.btc_price = float(btc_m.group(1).replace(",", ""))
            if eth_m:
                self.market_state.eth_price = float(eth_m.group(1).replace(",", ""))

    def _compute_adjustments(self) -> StrategyAdjustment:
        """综合进度、市场状态、空仓天数计算策略调整"""
        adj = StrategyAdjustment()
        reasons = []

        # ---- 进度阶段调整 ----
        stage = self.progress_stage
        regime = self.market_state.regime

        if stage == ProgressStage.DRAWDOWN:
            # v4.1: 回撤修复期宽松化 — BEAR市场做空是方向正确的交易，不应限制
            if regime != MarketRegime.BEAR:
                adj.weight_stable_adjust = 0.15     # 稳仓 30→45
                adj.weight_breakout_adjust = -0.15  # 爆发仓 70→55
            reasons.append("回撤修复期：保守调整权重")
        elif stage == ProgressStage.SEEDING:
            adj.max_positions_adjust = -1       # 最多2笔
            reasons.append("稳仓试错期")
        elif stage == ProgressStage.CLIMBING:
            reasons.append("爬坡期：标准配置")
        elif stage == ProgressStage.ACCELERATING:
            adj.daily_risk_cap_adjust = 0.01    # 放宽到7%
            reasons.append("加速期：风险放宽1%")
        elif stage == ProgressStage.SPRINTING:
            adj.daily_risk_cap_adjust = -0.02   # 收紧到4%
            reasons.append("冲刺期：收紧风险防回吐")
        elif stage == ProgressStage.ACHIEVED:
            adj.max_positions_adjust = -2       # 1笔
            adj.daily_risk_cap_adjust = -0.03   # 3%
            reasons.append("目标达成：极度保守")

        # ---- 连续空仓调整 ----
        if self.consecutive_empty_days >= 5:
            adj.score_threshold_adjust = -1.5
            reasons.append(f"连空{self.consecutive_empty_days}天：降门槛1.5分")
        elif self.consecutive_empty_days >= 3:
            adj.score_threshold_adjust = -1.0
            reasons.append(f"连空{self.consecutive_empty_days}天：降门槛1.0分")
        elif self.consecutive_empty_days >= 2:
            adj.score_threshold_adjust = -0.5
            reasons.append(f"连空{self.consecutive_empty_days}天：降门槛0.5分")

        # ---- 市场状态调整 ----
        regime = self.market_state.regime
        if regime == MarketRegime.BEAR:
            # 偏空市场：优先做空，降做多评分门槛
            reasons.append("空头市场：优先做空策略")

        adj.reason = "；".join(reasons) if reasons else "标准配置"
        return adj

    def get_effective_config(self) -> TradingConfig:
        """获取应用了动态调整后的有效配置"""
        cfg = get_config()
        adj = self._compute_adjustments()

        # 创建调整后的配置副本
        import copy
        effective = copy.deepcopy(cfg)
        effective.breakout.score_threshold += adj.score_threshold_adjust
        effective.short.score_threshold += adj.score_threshold_adjust
        effective.risk.max_positions = max(1, effective.risk.max_positions + adj.max_positions_adjust)
        effective.stable.weight = max(0.0, min(1.0, effective.stable.weight + adj.weight_stable_adjust))
        effective.breakout.weight = max(0.0, min(1.0, effective.breakout.weight + adj.weight_breakout_adjust))
        effective.risk.daily_risk_cap_pct = max(0.01, min(0.10, effective.risk.daily_risk_cap_pct + adj.daily_risk_cap_adjust))
        return effective


def get_optimizer() -> AIOptimizer:
    """获取优化器实例"""
    return AIOptimizer()
