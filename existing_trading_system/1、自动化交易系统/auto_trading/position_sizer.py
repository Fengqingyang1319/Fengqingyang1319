#!/usr/bin/env python3
"""仓位计算引擎 v2 — 统一10%总仓位上限

规则:
  1. 所有持仓总价值 ≤ 权益 × 10%
  2. 不区分稳仓/爆发仓，统一分配
  3. 开仓前检查现存持仓，超限则等待
  4. 最低合约量校验，超预算自动跳过
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import requests
import hmac
import hashlib
import base64

from .config import get_config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
logger = logging.getLogger("auto_trading.position_sizer")


@dataclass
class SizeResult:
    valid: bool
    symbol: str = ""
    price: float = 0.0
    risk_usd: float = 0.0
    position_value: float = 0.0
    contracts: float = 0.0
    margin: float = 0.0
    min_contracts: float = 0.01
    total_exposure_pct: float = 0.0      # 开仓后总仓位占比
    max_allowed: float = 0.0              # 最大允许仓位总价值
    reason: str = ""


class PositionSizer:
    """动态仓位计算器 v2"""

    def __init__(self):
        self.config = get_config()
        self._contract_cache: dict = {}

    def calculate(self, symbol: str, direction: str, stop_loss_pct: float,
                  equity: float = None, existing_exposure: float = 0.0) -> SizeResult:
        """
        Args:
            existing_exposure: 已存在的所有持仓总价值(USDT)
        """
        cfg = self.config

        if equity is None or equity <= 0:
            equity = self._get_live_equity()

        # ① 总仓位上限 = 权益 × 总保证金上限(v4.1: 10%)
        max_total = equity * cfg.risk.total_margin_cap_pct

        # ② 剩余可开仓位 = 上限 - 已有持仓
        remaining = max_total - existing_exposure

        if remaining <= 0:
            return SizeResult(
                valid=False, symbol=symbol,
                max_allowed=max_total,
                total_exposure_pct=existing_exposure / equity * 100 if equity > 0 else 0,
                reason=f"总仓位已达{existing_exposure/equity*100:.1f}%上限, 需等待盈利后减仓"
            )

        # ③ 获取价格和合约规格
        price, min_trade_num, size_multiplier = self._get_contract_info(symbol)
        if price <= 0:
            return SizeResult(valid=False, symbol=symbol, reason="无法获取价格")

        # ④ 计算单笔仓位
        # 单笔风险 = 权益 × 6% (日风险上限)
        single_risk = equity * cfg.risk.daily_risk_cap_pct
        # 仓位价值 = 风险 / 止损%
        position_value = single_risk / (stop_loss_pct / 100)

        # ⑤ 不超过剩余额度
        if position_value > remaining:
            position_value = remaining

        # ⑥ 合约张数
        raw_contracts = position_value / price
        contracts = round(raw_contracts / size_multiplier) * size_multiplier

        # ⑦ 最低合约量校验
        if contracts < min_trade_num:
            contracts = min_trade_num
            actual_position = contracts * price
            if actual_position > remaining * 1.2:
                return SizeResult(
                    valid=False, symbol=symbol, price=price,
                    position_value=actual_position,
                    contracts=contracts, min_contracts=min_trade_num,
                    max_allowed=max_total,
                    total_exposure_pct=existing_exposure / equity * 100 if equity > 0 else 0,
                    reason=f"最低{min_trade_num}张=${actual_position:.0f}超出剩余额度${remaining:.0f}"
                )

        actual_pos = contracts * price
        total_after = existing_exposure + actual_pos

        # ⑧ 保证金
        margin = actual_pos / cfg.risk.leverage_fixed
        max_margin = equity * cfg.risk.single_position_margin_cap_pct
        if margin > max_margin:
            return SizeResult(valid=False, symbol=symbol,
                reason=f"保证金${margin:.2f}>上限${max_margin:.2f}")

        return SizeResult(
            valid=True, symbol=symbol, price=price,
            risk_usd=round(single_risk, 2),
            position_value=round(actual_pos, 2),
            contracts=contracts, margin=round(margin, 2),
            min_contracts=min_trade_num,
            max_allowed=max_total,
            total_exposure_pct=round(total_after / equity * 100, 1) if equity > 0 else 0,
        )

    def _get_contract_info(self, symbol: str) -> Tuple[float, float, float]:
        now = time.time()
        if symbol in self._contract_cache:
            cached = self._contract_cache[symbol]
            if now - cached["ts"] < 60:
                return cached["price"], cached["min"], cached["mult"]

        price, min_num, mult = 0.0, 0.01, 0.01
        try:
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]

            ts = str(int(time.time() * 1000))
            p = f"/api/v2/mix/market/ticker?symbol={symbol}&productType=USDT-FUTURES"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + p).encode(), hashlib.sha256).digest()).decode()
            r = requests.get("https://api.bitget.com" + p, headers={"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}, timeout=10).json()
            if r.get("code") == "00000" and r.get("data"):
                td = r["data"][0] if isinstance(r["data"], list) else r["data"]
                price = float(td.get("lastPr", td.get("last", 0)))

            ts2 = str(int(time.time() * 1000))
            p2 = f"/api/v2/mix/market/contracts?symbol={symbol}&productType=USDT-FUTURES"
            sig2 = base64.b64encode(hmac.new(sk.encode(), (ts2 + "GET" + p2).encode(), hashlib.sha256).digest()).decode()
            r2 = requests.get("https://api.bitget.com" + p2, headers={"ACCESS-KEY": ak, "ACCESS-SIGN": sig2, "ACCESS-TIMESTAMP": ts2, "ACCESS-PASSPHRASE": pp}, timeout=10).json()
            if r2.get("code") == "00000" and r2.get("data"):
                cd = r2["data"][0] if isinstance(r2["data"], list) else r2["data"]
                min_num = float(cd.get("minTradeNum", 0.01))
                mult = float(cd.get("sizeMultiplier", 0.01))
        except Exception as e:
            logger.warning(f"合约信息获取失败: {e}")

        self._contract_cache[symbol] = {"ts": now, "price": price, "min": min_num, "mult": mult}
        return price, min_num, mult

    def _get_live_equity(self) -> float:
        try:
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]
            ts = str(int(time.time() * 1000))
            p = "/api/v3/account/assets"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + p).encode(), hashlib.sha256).digest()).decode()
            r = requests.get("https://api.bitget.com" + p, headers={"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}, timeout=10).json()
            if r.get("code") == "00000":
                d = r.get("data", {})
                return float(d.get("accountEquity", 1650))
        except Exception:
            pass
        return 1650.0

    def get_existing_exposure(self) -> float:
        """
        获取当前已使用保证金(USDT)。
        公式: accountEquity - effEquity
        兜底: 本地账本
        """
        # ① 优先从 API 实时获取
        try:
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]
            ts = str(int(time.time() * 1000))
            p = "/api/v3/account/assets"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + p).encode(), hashlib.sha256).digest()).decode()
            r = requests.get("https://api.bitget.com" + p, headers={
                "ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp
            }, timeout=10).json()
            if r.get("code") == "00000":
                d = r.get("data", {})
                eq = float(d.get("accountEquity", 0))
                eff = float(d.get("effEquity", eq))
                margin_used = max(0.0, round(eq - eff, 2))
                if margin_used > 0:
                    return margin_used
        except Exception:
            pass

        # ② 兜底: 账本
        try:
            from .ledger import get_ledger
            ledger = get_ledger()
            return ledger.get_total_exposure()
        except Exception:
            pass

        return 0.0


def get_sizer() -> PositionSizer:
    return PositionSizer()
