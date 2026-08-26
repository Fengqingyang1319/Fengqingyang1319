"""
涅克萨斯融合交易系统 - 风控模块
仓位计算、杠杆分级、止损校验、硬性禁止规则
"""

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)


class SymbolType(Enum):
    BTC_ETH = "btc_eth"
    ALTCOIN = "altcoin"


@dataclass
class RiskAssessment:
    """风控评估结果"""
    approved: bool
    max_position_size: float      # 最大开仓金额 (USDT)
    max_leverage: int             # 最大杠杆
    stop_loss_percentage: float   # 止损比例
    max_loss_amount: float        # 最大亏损金额
    reject_reason: str = ""       # 拒绝原因


class RiskManager:
    """
    风控模块
    硬性规则：
    - 禁止扛单
    - 禁止逆势加仓
    - 禁止无止损开仓
    """

    def __init__(self, config: dict, risk_config: dict):
        self.config = config
        self.risk_config = risk_config

        # 杠杆配置
        lev_cfg = config.get("leverage", {})
        self.btc_eth_max_leverage = lev_cfg.get("btc_eth_max", 10)
        self.altcoin_max_leverage = lev_cfg.get("altcoin_max", 5)
        self.absolute_redline = lev_cfg.get("absolute_redline", 35)
        self.high_vol_threshold = lev_cfg.get("high_volatility_threshold", 0.10)
        self.high_vol_btc_eth = lev_cfg.get("high_vol_btc_eth", 5)
        self.high_vol_altcoin = lev_cfg.get("high_vol_altcoin", 3)

        # 止损配置
        sl_cfg = config.get("stop_loss", {})
        self.max_loss_per_trade = sl_cfg.get("max_loss_per_trade", 0.10)
        self.max_daily_losses = sl_cfg.get("max_daily_losses", 3)

        # 资金配置
        cap_cfg = risk_config.get("capital", {})
        self.total_portions = cap_cfg.get("total_portions", 5)
        self.position_ratio = cap_cfg.get("position_ratio", 0.33)
        self.strong_mult = cap_cfg.get("strong_signal_multiplier", 1.5)
        self.weak_mult = cap_cfg.get("weak_signal_multiplier", 0.5)

        # 运行状态
        self.daily_loss_count = 0
        self.daily_trade_count = 0
        self.account_equity = 0.0
        self.initial_capital = 0.0

    def set_account_state(self, equity: float, initial_capital: float = None):
        """更新账户状态"""
        self.account_equity = equity
        if initial_capital:
            self.initial_capital = initial_capital

    def assess(self, symbol: str, signal_level: str, entry_price: float,
               stop_loss_price: float, is_long: bool = True,
               daily_volatility: float = 0.0) -> RiskAssessment:
        """
        风控评估

        Args:
            symbol: 交易对
            signal_level: 信号级别 (STRONG_BUY / BUY / WEAK_BUY)
            entry_price: 入场价格
            stop_loss_price: 止损价格
            is_long: 是否做多
            daily_volatility: 日振幅 (小数)

        Returns:
            RiskAssessment: 风控评估结果
        """
        sym_type = self._classify_symbol(symbol)

        # ─── 硬性禁止检查 ───
        # 连续止损停手
        if self.daily_loss_count >= self.max_daily_losses:
            return RiskAssessment(
                approved=False, max_position_size=0, max_leverage=0,
                stop_loss_percentage=0, max_loss_amount=0,
                reject_reason=f"当日连续止损{self.daily_loss_count}次，已停手",
            )

        # 无止损检查
        if stop_loss_price <= 0 or stop_loss_price >= entry_price:
            return RiskAssessment(
                approved=False, max_position_size=0, max_leverage=0,
                stop_loss_percentage=0, max_loss_amount=0,
                reject_reason="禁止无止损开仓",
            )

        # ─── 杠杆计算 ───
        max_leverage = self._calc_max_leverage(sym_type, daily_volatility)

        # ─── 仓位计算 ───
        single_portion = self.account_equity / self.total_portions
        base_position = single_portion * self.position_ratio

        # 信号调整
        if signal_level == "STRONG_BUY":
            position_size = base_position * self.strong_mult
        elif signal_level == "WEAK_BUY":
            position_size = base_position * self.weak_mult
        else:
            position_size = base_position

        # ─── 止损校验 ───
        stop_loss_pct = abs(entry_price - stop_loss_price) / entry_price
        max_loss = position_size * stop_loss_pct

        if max_loss > self.account_equity * self.max_loss_per_trade:
            return RiskAssessment(
                approved=False, max_position_size=0, max_leverage=0,
                stop_loss_percentage=0, max_loss_amount=0,
                reject_reason=f"单笔止损金额{max_loss:.2f}超过账户权益{self.max_loss_per_trade:.0%}",
            )

        return RiskAssessment(
            approved=True,
            max_position_size=position_size,
            max_leverage=max_leverage,
            stop_loss_percentage=stop_loss_pct,
            max_loss_amount=max_loss,
        )

    def _calc_max_leverage(self, sym_type: SymbolType, daily_volatility: float) -> int:
        """计算最大杠杆"""
        if daily_volatility > self.high_vol_threshold:
            return self.high_vol_btc_eth if sym_type == SymbolType.BTC_ETH else self.high_vol_altcoin

        if sym_type == SymbolType.BTC_ETH:
            return self.btc_eth_max_leverage
        else:
            return self.altcoin_max_leverage

    def _classify_symbol(self, symbol: str) -> SymbolType:
        """分类交易对"""
        btc_eth = self.risk_config.get("symbols", {}).get("btc_eth", ["BTC/USDT", "ETH/USDT"])
        if symbol in btc_eth:
            return SymbolType.BTC_ETH
        return SymbolType.ALTCOIN

    def record_loss(self):
        """记录一次止损"""
        self.daily_loss_count += 1
        if self.daily_loss_count >= self.max_daily_losses:
            logger.warning(f"当日连续止损{self.daily_loss_count}次，建议停手！")

    def record_trade(self):
        """记录一次交易"""
        self.daily_trade_count += 1

    def reset_daily(self):
        """重置每日计数"""
        self.daily_loss_count = 0
        self.daily_trade_count = 0

    def check_leverage_redline(self, current_leverage: float) -> bool:
        """检查杠杆是否接近红线"""
        return current_leverage >= self.absolute_redline * 0.8