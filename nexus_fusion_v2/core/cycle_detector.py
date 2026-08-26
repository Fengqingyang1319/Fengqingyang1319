"""
涅克萨斯融合交易系统 - 周期阶段检测器
基于 Bit浪浪 的周期划分：震荡/主升/主跌/转震荡 等阶段识别
"""

import logging
from dataclasses import dataclass
from enum import Enum

import numpy as np

logger = logging.getLogger(__name__)


class CyclePhase(Enum):
    """周期阶段"""
    CONSOLIDATION_MID = "震荡中期"
    CONSOLIDATION_END = "震荡末期"
    UPTREND_START = "主升启动"
    UPTREND_MID = "主升中期"
    UPTREND_LATE = "主升后期"
    DOWNTREND = "主跌"
    TURNING = "转震荡/二波"


@dataclass
class CycleResult:
    """周期检测结果"""
    phase: CyclePhase
    score: int          # -1 ~ +3
    confidence: float   # 0~1 置信度
    details: str


class CycleDetector:
    """周期阶段检测器"""

    def __init__(self, config: dict):
        ind_cfg = config.get("indicators", {})
        self.adx_threshold = ind_cfg.get("adx_threshold", 25)
        self.atr_period = ind_cfg.get("atr_period", 14)
        self.ema_period = ind_cfg.get("ema_period", 21)

    def detect(self, indicator_data: dict) -> CycleResult:
        """
        检测当前周期阶段

        Args:
            indicator_data: DataLayer.get_indicator_data() 返回的指标数据

        Returns:
            CycleResult: 周期阶段检测结果
        """
        closes = indicator_data.get("closes")
        highs = indicator_data.get("highs")
        lows = indicator_data.get("lows")
        volumes = indicator_data.get("volumes")
        ema = indicator_data.get("ema21")
        adx = indicator_data.get("adx")
        atr = indicator_data.get("atr")
        rsi = indicator_data.get("rsi")
        bb_upper = indicator_data.get("bb_upper")
        bb_mid = indicator_data.get("bb_mid")
        bb_lower = indicator_data.get("bb_lower")

        if closes is None or len(closes) < 50:
            return CycleResult(
                phase=CyclePhase.CONSOLIDATION_MID,
                score=0, confidence=0.5,
                details="数据不足，默认震荡中期",
            )

        # 获取有效值
        last_adx = adx[~np.isnan(adx)][-1] if len(adx[~np.isnan(adx)]) > 0 else 20
        last_ema = ema[~np.isnan(ema)][-1] if len(ema[~np.isnan(ema)]) > 0 else closes[-1]
        last_close = closes[-1]
        last_rsi = rsi[~np.isnan(rsi)][-1] if len(rsi[~np.isnan(rsi)]) > 0 else 50

        # ─── 震荡末期检测 ───
        atr_valid = atr[~np.isnan(atr)]
        if len(atr_valid) >= 20:
            recent_atr = atr_valid[-20:]
            # 波动率持续收窄
            atr_contracting = self._check_atr_contracting(recent_atr)
            # 低点逐步抬高
            lows_trend = self._check_higher_lows(lows[-20:])
            # 价格在布林带中轨附近穿越
            bb_cross_count = self._count_bb_mid_crosses(closes[-20:], bb_mid[-20:])

            if atr_contracting and lows_trend and bb_cross_count >= 3:
                confidence = min(1.0, (atr_contracting + float(lows_trend) + bb_cross_count / 10) / 3)
                return CycleResult(
                    phase=CyclePhase.CONSOLIDATION_END,
                    score=2, confidence=confidence,
                    details=f"震荡末期：波动收窄+底部抬高+中轨反复穿越，等待突破",
                )

        # ─── 主升/主跌检测 ───
        if last_adx > self.adx_threshold:
            # EMA21 斜率
            ema_valid = ema[~np.isnan(ema)]
            if len(ema_valid) >= 10:
                ema_slope = (ema_valid[-1] - ema_valid[-10]) / ema_valid[-10]
                if abs(ema_slope) > 0.005:
                    # 道氏高低点
                    hh = self._check_higher_highs(highs[-20:])
                    if ema_slope > 0 and hh:
                        # 主升检测
                        return self._detect_uptrend_phase(
                            closes, volumes, ema_valid, last_close, last_ema, last_rsi, last_adx
                        )
                    elif ema_slope < 0 and not hh:
                        return CycleResult(
                            phase=CyclePhase.DOWNTREND,
                            score=3, confidence=0.7,
                            details=f"主跌确认：ADX={last_adx:.1f}，EMA21斜率向下，道氏低点下移",
                        )

        # ─── 转震荡检测 ───
        if last_adx < 20:
            return CycleResult(
                phase=CyclePhase.TURNING,
                score=-1, confidence=0.6,
                details=f"趋势衰竭：ADX={last_adx:.1f}，波动率下降，建议止盈离场",
            )

        # 默认：震荡中期
        return CycleResult(
            phase=CyclePhase.CONSOLIDATION_MID,
            score=0, confidence=0.5,
            details=f"震荡中期：ADX={last_adx:.1f}，无明显方向，观望",
        )

    def _detect_uptrend_phase(self, closes, volumes, ema, last_close, last_ema, last_rsi, last_adx) -> CycleResult:
        """检测主升的具体阶段"""
        # 加速放量检测
        vol_recent = volumes[-5:].mean() if len(volumes) >= 5 else volumes[-1]
        vol_prev = volumes[-20:-5].mean() if len(volumes) >= 20 else vol_recent
        volume_surge = vol_recent > vol_prev * 1.5

        # 价格远离 EMA21
        price_deviation = abs(last_close - last_ema) / last_ema

        # 主升后期
        if volume_surge and price_deviation > 0.08 and last_rsi > 70:
            return CycleResult(
                phase=CyclePhase.UPTREND_LATE,
                score=2, confidence=0.7,
                details=f"主升后期：加速放量+偏离EMA21={price_deviation:.1%}+RSI={last_rsi:.0f}，建议减仓",
            )

        # 主升中期
        if price_deviation > 0.03 and last_adx > 30:
            return CycleResult(
                phase=CyclePhase.UPTREND_MID,
                score=2, confidence=0.75,
                details=f"主升中期：EMA21趋势明确，ADX={last_adx:.1f}，回调入场",
            )

        # 主升启动
        return CycleResult(
            phase=CyclePhase.UPTREND_START,
            score=3, confidence=0.65,
            details=f"主升启动：ADX={last_adx:.1f}，EMA21向上，顺势做多",
        )

    @staticmethod
    def _check_atr_contracting(atr_vals: np.ndarray) -> bool:
        """检查 ATR 是否持续收窄"""
        if len(atr_vals) < 10:
            return False
        half = len(atr_vals) // 2
        return np.mean(atr_vals[:half]) > np.mean(atr_vals[half:])

    @staticmethod
    def _check_higher_lows(lows: np.ndarray) -> bool:
        """检查低点是否逐步抬高"""
        if len(lows) < 10:
            return False
        # 找最近3个低点
        window = len(lows) // 3
        l1 = np.min(lows[-window:])
        l2 = np.min(lows[-2 * window:-window])
        l3 = np.min(lows[-3 * window:-2 * window])
        return l1 > l2 > l3

    @staticmethod
    def _check_higher_highs(highs: np.ndarray) -> bool:
        """检查高点是否逐步抬高"""
        if len(highs) < 10:
            return False
        window = len(highs) // 3
        h1 = np.max(highs[-window:])
        h2 = np.max(highs[-2 * window:-window])
        h3 = np.max(highs[-3 * window:-2 * window])
        return h1 > h2 > h3

    @staticmethod
    def _count_bb_mid_crosses(closes: np.ndarray, bb_mid: np.ndarray) -> int:
        """计算价格穿越布林带中轨的次数"""
        crosses = 0
        for i in range(1, len(closes)):
            if (closes[i - 1] < bb_mid[i - 1] and closes[i] > bb_mid[i]) or \
               (closes[i - 1] > bb_mid[i - 1] and closes[i] < bb_mid[i]):
                crosses += 1
        return crosses