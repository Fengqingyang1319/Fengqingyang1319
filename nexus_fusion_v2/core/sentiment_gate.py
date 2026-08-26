"""
涅克萨斯融合交易系统 - 情绪闸门
基于 BTC 涨跌幅 & Top100 涨跌比判定市场情绪
"""

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class SentimentResult:
    """情绪闸门输出"""
    score: int          # 情绪评分 -2 ~ +2
    label: str          # 情绪标签
    btc_change: float   # BTC 24h涨跌幅
    top100_up_ratio: float  # Top100 上涨比例
    allow_altcoin: bool  # 是否允许山寨币交易
    allow_breakout: bool  # 是否允许突破入场
    details: str        # 详细说明


class SentimentGate:
    """情绪闸门"""

    def __init__(self, config: dict):
        sent_cfg = config.get("sentiment", {})
        self.btc_best_threshold = sent_cfg.get("btc_best_threshold", 0.02)
        self.btc_neutral_threshold = sent_cfg.get("btc_neutral_threshold", 0.01)
        self.top100_best_threshold = sent_cfg.get("top100_best_threshold", 0.05)
        self.top100_neutral_threshold = sent_cfg.get("top100_neutral_threshold", 0.03)

    def evaluate(self, btc_change_24h: float, top100_up_ratio: float) -> SentimentResult:
        """
        评估当前市场情绪

        Args:
            btc_change_24h: BTC 24小时涨跌幅 (小数)
            top100_up_ratio: Top100 中上涨币种占比 (0~1)

        Returns:
            SentimentResult: 情绪评估结果
        """

        # 情绪好
        if btc_change_24h >= self.btc_best_threshold and top100_up_ratio >= self.top100_best_threshold:
            return SentimentResult(
                score=2,
                label="情绪好",
                btc_change=btc_change_24h,
                top100_up_ratio=top100_up_ratio,
                allow_altcoin=True,
                allow_breakout=True,
                details=f"BTC涨{btc_change_24h:.1%}，Top100上涨{top100_up_ratio:.0%}，情绪极佳，允许山寨交易和突破入场",
            )

        # 情绪中性
        if btc_change_24h >= self.btc_neutral_threshold and top100_up_ratio >= self.top100_neutral_threshold:
            return SentimentResult(
                score=1,
                label="情绪中性",
                btc_change=btc_change_24h,
                top100_up_ratio=top100_up_ratio,
                allow_altcoin=True,
                allow_breakout=True,
                details=f"BTC涨{btc_change_24h:.1%}，Top100上涨{top100_up_ratio:.0%}，情绪中性，谨慎交易",
            )

        # 情绪差
        return SentimentResult(
            score=-2,
            label="情绪差",
            btc_change=btc_change_24h,
            top100_up_ratio=top100_up_ratio,
            allow_altcoin=False,
            allow_breakout=False,
            details=f"情绪差：BTC涨{btc_change_24h:.1%}，Top100上涨{top100_up_ratio:.0%}。禁止突破入场，山寨全部停手，仅保留BTC/ETH顺势单",
        )