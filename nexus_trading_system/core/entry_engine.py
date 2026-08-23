"""
涅克萨斯融合交易系统 - 双模式入场引擎
模式 A：突破入场 (风火 + tony)
模式 B：回调入场 (Bit浪浪)
"""

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import numpy as np

from .signal_engine import SignalResult, SignalLevel
from .cycle_detector import CyclePhase
from .direction_engine import Direction

logger = logging.getLogger(__name__)


class EntryMode(Enum):
    BREAKOUT = "突破入场"
    PULLBACK = "回调入场"
    NONE = "无入场"


@dataclass
class EntrySignal:
    """入场信号"""
    mode: EntryMode
    symbol: str
    direction: str
    price: float
    stop_loss: float
    take_profit: float
    position_size_ratio: float
    confidence: float
    details: str


class EntryEngine:
    """双模式入场引擎"""

    def __init__(self, config: dict):
        bo_cfg = config.get("breakout_entry", {})
        pb_cfg = config.get("pullback_entry", {})
        self.lookback_bars = bo_cfg.get("lookback_bars", 20)
        self.volume_multiplier = bo_cfg.get("volume_multiplier", 1.5)
        self.dragon_candidates = bo_cfg.get("dragon_candidates", 5)
        self.max_dragon = bo_cfg.get("max_dragon", 1)
        self.ema_deviation = pb_cfg.get("ema_deviation", 0.02)

    def evaluate(self, signal: SignalResult, indicator_data: dict,
                 symbol: str, top100_gainers: list[dict] = None) -> Optional[EntrySignal]:
        """
        评估入场信号

        Args:
            signal: 四维评分结果
            indicator_data: 技术指标数据
            symbol: 交易对
            top100_gainers: Top100 涨幅榜前5

        Returns:
            EntrySignal 或 None
        """
        if not signal.allow_trade:
            return None

        # 检查是否是龙1 (突破模式)
        if top100_gainers and self._is_dragon(symbol, top100_gainers):
            return self._evaluate_breakout(signal, indicator_data, symbol)
        else:
            return self._evaluate_pullback(signal, indicator_data, symbol)

    def _evaluate_breakout(self, signal: SignalResult, indicator_data: dict,
                            symbol: str) -> Optional[EntrySignal]:
        """
        模式 A：突破入场

        前置条件：
        - SignalEngine.total_score >= 0
        - CycleDetector.phase in [震荡末期, 主升启动]
        """
        cycle = signal.cycle
        if cycle is None:
            return None

        if cycle.phase not in [CyclePhase.CONSOLIDATION_END, CyclePhase.UPTREND_START]:
            return None

        closes = indicator_data.get("closes")
        highs = indicator_data.get("highs")
        lows = indicator_data.get("lows")
        volumes = indicator_data.get("volumes")
        ema = indicator_data.get("ema21")

        if closes is None or len(closes) < self.lookback_bars:
            return None

        n = len(closes)
        current_price = closes[-1]

        # 突破确认：价格突破前 N 根 K 线高点
        lookback_high = np.max(highs[-self.lookback_bars:-1])
        is_breakout = current_price > lookback_high

        # 成交量确认
        avg_vol_20 = np.mean(volumes[-21:-1])
        vol_confirm = volumes[-1] > avg_vol_20 * self.volume_multiplier

        if not is_breakout:
            return None

        if not vol_confirm:
            logger.debug(f"突破未放量确认: {symbol}")
            return None

        # 止损：小级别低点
        stop_loss = np.min(lows[-5:])

        # 止盈：大结构目标 (前高 + ATR * 2)
        atr = indicator_data.get("atr")
        atr_val = atr[~np.isnan(atr)][-1] if atr is not None and len(atr[~np.isnan(atr)]) > 0 else current_price * 0.02
        take_profit = current_price + atr_val * 3

        # 仓位比例
        if signal.level == SignalLevel.STRONG_BUY:
            position_ratio = 1.5
        elif signal.level == SignalLevel.BUY:
            position_ratio = 1.0
        else:
            position_ratio = 0.5

        return EntrySignal(
            mode=EntryMode.BREAKOUT,
            symbol=symbol,
            direction="LONG",
            price=current_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            position_size_ratio=position_ratio,
            confidence=min(1.0, signal.total_score / 6),
            details=f"突破入场：{symbol} 突破{self.lookback_bars}根K线高点 {lookback_high:.2f}，"
                    f"放量 {volumes[-1]:.0f} > {avg_vol_20:.0f}×{self.volume_multiplier}",
        )

    def _evaluate_pullback(self, signal: SignalResult, indicator_data: dict,
                            symbol: str) -> Optional[EntrySignal]:
        """
        模式 B：回调入场

        前置条件：
        - DirectionEngine.direction = LONG
        - CycleDetector.phase in [主升中期, 主升后期]
        """
        direction = signal.direction
        cycle = signal.cycle

        if direction is None or direction.direction != Direction.LONG:
            return None

        if cycle is None:
            return None

        if cycle.phase not in [CyclePhase.UPTREND_MID, CyclePhase.UPTREND_LATE]:
            return None

        closes = indicator_data.get("closes")
        lows = indicator_data.get("lows")
        volumes = indicator_data.get("volumes")
        ema = indicator_data.get("ema21")

        if closes is None or len(closes) < 20:
            return None

        n = len(closes)
        current_price = closes[-1]

        # EMA21 回调检测
        if ema is not None and not np.isnan(ema[-1]):
            ema_val = ema[-1]
            deviation = abs(current_price - ema_val) / ema_val

            # 价格在 EMA21 附近
            if deviation > self.ema_deviation:
                return None
        else:
            return None

        # 回调缩量确认
        if len(volumes) >= 10:
            recent_vol = np.mean(volumes[-5:])
            prev_vol = np.mean(volumes[-10:-5])
            if recent_vol > prev_vol * 1.2:
                return None  # 回调未缩量

        # 止损：支撑位下方
        support = np.min(lows[-10:])
        stop_loss = support * 0.995  # 支撑位下方 0.5%

        # 止盈：前高
        highs = indicator_data.get("highs")
        take_profit = np.max(highs[-20:])

        # 仓位比例
        position_ratio = 0.8

        return EntrySignal(
            mode=EntryMode.PULLBACK,
            symbol=symbol,
            direction="LONG",
            price=current_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            position_size_ratio=position_ratio,
            confidence=min(1.0, signal.total_score / 6),
            details=f"回调入场：{symbol} 回调至EMA21附近，价格={current_price:.2f}，"
                    f"止损={stop_loss:.2f}，止盈={take_profit:.2f}",
        )

    def _is_dragon(self, symbol: str, top100_gainers: list[dict]) -> bool:
        """检查是否是龙1 (涨幅榜前5)"""
        if not top100_gainers:
            return False
        for i, g in enumerate(top100_gainers[:self.dragon_candidates]):
            if symbol in g.get("symbol", ""):
                return True
        return False

    def select_dragon(self, top100_gainers: list[dict], indicator_data_map: dict) -> Optional[str]:
        """
        龙1选币量化

        dragon_score = 涨跌幅排名分 + 24h成交量排名分 + BTC相关性分 + 波动率适中分
        """
        if not top100_gainers:
            return None

        candidates = []
        for g in top100_gainers[:self.dragon_candidates]:
            sym = g["symbol"]
            change = g.get("change", 0)

            # 基础分：涨跌幅排名
            rank_score = 3 - min(3, top100_gainers.index(g))

            # 成交量分 (从指标数据中获取)
            vol_score = 0
            if sym in indicator_data_map:
                ind = indicator_data_map[sym]
                if ind.get("volumes") is not None and len(ind["volumes"]) > 0:
                    vol_score = 2

            # 波动率分
            vol_score_extra = 0
            if sym in indicator_data_map:
                ind = indicator_data_map[sym]
                if ind.get("atr") is not None:
                    atr_valid = ind["atr"][~np.isnan(ind["atr"])]
                    if len(atr_valid) > 0:
                        atr_pct = atr_valid[-1] / ind["closes"][-1]
                        if 0.01 < atr_pct < 0.08:
                            vol_score_extra = 1

            total = rank_score + vol_score + vol_score_extra
            candidates.append((sym, total))

        candidates.sort(key=lambda x: x[1], reverse=True)

        # 取最高分
        top3 = candidates[:3]
        if top3:
            return top3[0][0]
        return None