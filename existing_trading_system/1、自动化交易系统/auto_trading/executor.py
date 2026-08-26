#!/usr/bin/env python3
"""Bitget API 自动执行器 v3 — UTA 统一交易账户 (API v3)

基于 Bitget UTA (Unified Trading Account) API v3
- 下单: POST /api/v3/trade/place-order
- 账户: GET /api/v3/account/assets
- 持仓: GET /api/v3/position/all-position (category=USDT-FUTURES)
- 杠杆: POST /api/v3/account/set-leverage
- 止盈止损: POST /api/v3/trade/place-strategy-order
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_URL = "https://api.bitget.com"

logger = logging.getLogger("auto_trading.executor")


# ============================================================
# 数据类型
# ============================================================

class OrderSide(Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(Enum):
    MARKET = "market"
    LIMIT = "limit"


@dataclass
class OrderRequest:
    symbol: str
    side: OrderSide
    order_type: OrderType
    size: float                     # 合约张数（base coin）
    price: Optional[float] = None
    leverage: int = 20
    margin_mode: str = "isolated"   # isolated | crossed
    category: str = "USDT-FUTURES"


@dataclass
class OrderResult:
    success: bool
    order_id: str = ""
    symbol: str = ""
    side: str = ""
    size: float = 0.0
    error: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class PositionInfo:
    symbol: str
    hold_side: str
    open_price_avg: float
    margin_size: float
    leverage: int
    total: float
    unrealized_pl: float
    mark_price: float
    stop_loss_price: Optional[float] = None
    take_profit_price: Optional[float] = None
    margin_ratio: float = 0.0


# ============================================================
# Bitget UTA v3 执行器
# ============================================================

class BitgetExecutor:
    """Bitget UTA 统一交易账户执行器 (API v3)"""

    def __init__(self, api_key: str, api_secret: str, passphrase: str):
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.dry_run = False

    # ── 签名 (v3 兼容) ──

    @staticmethod
    def _build_timestamp() -> str:
        return str(int(time.time() * 1000))

    @staticmethod
    def _sign(secret: str, timestamp: str, method: str, path: str, body: str = "") -> str:
        message = timestamp + method.upper() + path
        if body:
            message += body
        mac = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode("utf-8")

    def _headers(self, method: str, path: str, body: str = "") -> dict:
        ts = self._build_timestamp()
        sig = self._sign(self.api_secret, ts, method, path, body)
        return {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": sig,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "locale": "zh-CN",
        }

    def _request(self, method: str, path: str, params: dict = None, body: dict = None) -> Optional[dict]:
        """发送签名请求 (v3)"""
        full_path = path
        body_str = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
            if query:
                full_path = f"{path}?{query}"
        if body:
            body_str = json.dumps(body)

        url = BASE_URL + full_path
        headers = self._headers(method, full_path, body_str)

        try:
            if method.upper() == "GET":
                resp = requests.get(url, headers=headers, timeout=15)
            else:
                resp = requests.post(url, headers=headers, json=body, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != "00000":
                logger.error(f"API错误 [{data.get('code')}]: {data.get('msg', 'unknown')}")
                return None
            return data.get("data")
        except Exception as e:
            # 持仓端点已知不可用，静默处理
            if "all-position" not in path:
                logger.error(f"请求异常: {e}")
            return None

    # ── 账户 ──

    def get_account(self) -> Optional[dict]:
        """获取账户资产 (v3 UTA — data 可能是 dict 含 assets 数组)"""
        if self.dry_run:
            try:
                data = self._request("GET", "/api/v3/account/assets")
                if data:
                    return self._parse_account_v3(data)
            except Exception:
                pass
            return {"equity": "2000.0", "available": "2000.0"}
        data = self._request("GET", "/api/v3/account/assets")
        if data:
            return self._parse_account_v3(data)
        return None

    @staticmethod
    def _parse_account_v3(data) -> dict:
        """解析 v3 账户返回: accountEquity 为含未实现盈亏的总权益"""
        if isinstance(data, dict):
            eq = float(data.get("accountEquity", data.get("usdtEquity", "0")))
            # 从 assets 找 USDT available 余额
            assets = data.get("assets", [])
            avail = eq
            for a in assets:
                if a.get("coin") == "USDT":
                    avail = float(a.get("available", eq))
                    break
            return {"accountEquity": str(eq), "available": str(avail), "equity": str(eq)}
        # 兼容旧格式: data 是列表
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("coin") == "USDT":
                    return {"accountEquity": item.get("equity", "0"), "available": item.get("available", "0"), "equity": item.get("equity", "0")}
            if data:
                d = data[0]
                return {"accountEquity": d.get("equity", "0"), "available": d.get("available", "0"), "equity": d.get("equity", "0")}
        return {"equity": "0", "available": "0"}

    def get_equity(self) -> float:
        acct = self.get_account()
        if acct:
            return float(acct.get("accountEquity", acct.get("equity", 0)))
        return 0.0

    def get_available(self) -> float:
        acct = self.get_account()
        if acct:
            return float(acct.get("available", 0))
        return 0.0

    def get_account_assets_raw(self) -> Optional[dict]:
        """获取 v3 /api/v3/account/assets 原始返回（含 positionValue, unrealisedPnl 等）"""
        return self._request("GET", "/api/v3/account/assets")

    def get_account_position_value(self) -> float:
        """
        从 API 实时获取已使用保证金(USDT)。
        公式: accountEquity - effEquity = 已使用保证金
        """
        data = self.get_account_assets_raw()
        if data:
            eq = float(data.get("accountEquity", 0))
            eff = float(data.get("effEquity", eq))
            return max(0.0, round(eq - eff, 2))
        return 0.0

    def get_account_equity(self) -> float:
        """从 API 实时获取账户权益"""
        data = self.get_account_assets_raw()
        if data:
            return float(data.get("accountEquity", 0))
        return 0.0

    def get_account_unrealized_pnl(self) -> float:
        """从 API 实时获取未实现盈亏"""
        data = self.get_account_assets_raw()
        if data:
            return float(data.get("unrealisedPnl", 0))
        return 0.0

    # ── 持仓 ──

    def get_positions(self, symbol: str = None) -> List[PositionInfo]:
        """获取合约持仓 (dry_run 也尝试实时)"""
        if self.dry_run:
            # dry_run 也尝试实时 API 读持仓
            try:
                return self._fetch_positions(symbol)
            except Exception:
                return []
        return self._fetch_positions(symbol)

    def _fetch_positions(self, symbol: str = None) -> List[PositionInfo]:
        """实际拉取持仓（v4.1: 已知 UTA 持仓端点不可用，静默返回空 + 冷却）"""
        # 冷却机制：已知持仓 API 不可用，避免频繁请求刷错误日志
        if not hasattr(self, '_pos_fail_until'):
            self._pos_fail_until = 0
        now = time.time()
        if now < self._pos_fail_until:
            return []

        data = self._request("GET", "/api/v3/position/all-position", 
                            params={"category": "USDT-FUTURES", **({"symbol": symbol} if symbol else {})})
        if data is None:
            # 持仓 API 不可用，冷却 5 分钟
            self._pos_fail_until = now + 300
            return []
        positions = []
        if data and isinstance(data, list):
            for p in data:
                total = float(p.get("total", 0))
                if total == 0:
                    continue
                positions.append(PositionInfo(
                    symbol=p.get("symbol", ""),
                    hold_side=p.get("holdSide", ""),
                    open_price_avg=float(p.get("openPriceAvg", 0)),
                    margin_size=float(p.get("marginSize", 0)),
                    leverage=int(float(p.get("leverage", 20))),
                    total=total,
                    unrealized_pl=float(p.get("unrealizedPL", 0)),
                    mark_price=float(p.get("markPrice", 0)),
                    margin_ratio=float(p.get("marginRatio", 0)),
                ))
        return positions

    # ── 下单 ──

    def place_order(self, req: OrderRequest) -> OrderResult:
        """下单 (v3 UTA)"""
        if self.dry_run:
            logger.info(f"[DRY RUN] {req.side.value.upper()} {req.symbol} size={req.size}")
            return OrderResult(success=True, order_id="dry_run", symbol=req.symbol)

        # 1. 设置杠杆
        self._set_leverage(req.symbol, req.leverage)

        # 2. 下单
        body = {
            "category": "USDT-FUTURES",
            "symbol": req.symbol,
            "side": req.side.value,
            "orderType": req.order_type.value,
            "qty": str(req.size),
            "marginMode": req.margin_mode,
        }
        # UTA hedge mode requires posSide
        body["posSide"] = "long" if req.side == OrderSide.BUY else "short"

        if req.price and req.order_type == OrderType.LIMIT:
            body["price"] = str(req.price)

        data = self._request("POST", "/api/v3/trade/place-order", body=body)

        if data:
            return OrderResult(
                success=True,
                order_id=data.get("orderId", ""),
                symbol=req.symbol,
                side=req.side.value,
                size=req.size,
            )
        return OrderResult(success=False, error="下单失败", symbol=req.symbol)

    def place_market_order(self, symbol: str, side: OrderSide, size: float,
                           leverage: int = 20) -> OrderResult:
        return self.place_order(OrderRequest(
            symbol=symbol, side=side, order_type=OrderType.MARKET,
            size=size, leverage=leverage,
        ))

    def _set_leverage(self, symbol: str, leverage: int):
        """设置杠杆 (v3)"""
        body = {
            "category": "USDT-FUTURES",
            "symbol": symbol,
            "leverage": str(leverage),
        }
        self._request("POST", "/api/v3/account/set-leverage", body=body)

    def _set_margin_mode(self, symbol: str, mode: str):
        """设置保证金模式 (v3)"""
        body = {
            "category": "USDT-FUTURES",
            "symbol": symbol,
            "marginMode": mode,
        }
        self._request("POST", "/api/v3/account/set-margin-mode", body=body)

    # ── 止盈止损 ──

    def set_stop_profit_loss(self, symbol: str, hold_side: str,
                              stop_loss_price: float, take_profit_price: float) -> bool:
        """设置止盈止损 (v3 - 通过 strategy order)"""
        if self.dry_run:
            logger.info(f"[DRY RUN] 设置 {symbol} SL={stop_loss_price} TP={take_profit_price}")
            return True

        # 止损单
        sl_body = {
            "category": "USDT-FUTURES",
            "symbol": symbol,
            "type": "stop_loss",
            "triggerBy": "mark_price",
            "triggerPrice": str(stop_loss_price),
            "side": "sell" if hold_side == "long" else "buy",
            "posSide": hold_side,
            "reduceOnly": "yes",
            "qty": "",
        }
        self._request("POST", "/api/v3/trade/place-strategy-order", body=sl_body)

        # 止盈单
        tp_body = {
            "category": "USDT-FUTURES",
            "symbol": symbol,
            "type": "take_profit",
            "triggerBy": "mark_price",
            "triggerPrice": str(take_profit_price),
            "side": "sell" if hold_side == "long" else "buy",
            "posSide": hold_side,
            "reduceOnly": "yes",
            "qty": "",
        }
        self._request("POST", "/api/v3/trade/place-strategy-order", body=tp_body)
        return True

    # ── 平仓 ──

    def close_position(self, symbol: str, hold_side: str) -> OrderResult:
        """限价全平指定持仓 (v4.1: 全部限价单，非市价)"""
        if self.dry_run:
            logger.info(f"[DRY RUN] 平仓 {symbol} {hold_side}")
            return OrderResult(success=True, symbol=symbol)

        # 先获取仓位大小
        positions = self.get_positions(symbol)
        for p in positions:
            if p.symbol == symbol and p.hold_side == hold_side:
                side = OrderSide.SELL if hold_side == "long" else OrderSide.BUY
                # 限价单：略差于市价确保成交
                ticker = self.get_ticker(symbol)
                price = 0
                if ticker:
                    last = float(ticker.get("lastPr") or ticker.get("lastPrice") or ticker.get("last") or 0)
                    if hold_side == "long":
                        price = round(last * 0.998, 6)   # 略低于市价
                    else:
                        price = round(last * 1.002, 6)   # 略高于市价
                
                body = {
                    "category": "USDT-FUTURES",
                    "symbol": symbol,
                    "side": side.value,
                    "orderType": "limit",
                    "qty": str(p.total),
                    "price": str(price) if price > 0 else None,
                    "posSide": hold_side,
                    "reduceOnly": "yes",
                    "marginMode": "isolated",
                }
                if not price:
                    body["orderType"] = "market"
                    del body["price"]
                data = self._request("POST", "/api/v3/trade/place-order", body=body)
                if data:
                    return OrderResult(success=True, order_id=data.get("orderId", ""), symbol=symbol)
        return OrderResult(success=False, error="未找到持仓", symbol=symbol)

    # ── 合约信息 ──

    def get_ticker(self, symbol: str) -> Optional[dict]:
        """获取ticker (v3 tickers, 在UTA下可用)"""
        data = self._request("GET", "/api/v3/market/tickers",
                             params={"symbol": symbol, "category": "USDT-FUTURES"})
        if data and isinstance(data, list):
            return data[0]
        # 回退 v2
        data = self._request("GET", "/api/v2/mix/market/ticker",
                             params={"symbol": symbol, "productType": "USDT-FUTURES"})
        if data and isinstance(data, list):
            return data[0]
        return data

    def get_symbol_size_precision(self, symbol: str) -> tuple:
        """获取合约信息 (v2, 在UTA下可用)"""
        data = self._request("GET", "/api/v2/mix/market/contracts",
                             params={"symbol": symbol, "productType": "USDT-FUTURES"})
        if data and isinstance(data, list) and data:
            item = data[0]
            size_place = int(item.get("sizePlace", 0))
            min_trade_num = float(item.get("minTradeNum", 1))
            return size_place, min_trade_num
        return 0, 0

    def calc_contract_size(self, symbol: str, usdt_value: float) -> float:
        """根据USDT价值计算合约张数"""
        ticker = self.get_ticker(symbol)
        if not ticker:
            return 0
        price = float(ticker.get("lastPr") or ticker.get("lastPrice") or ticker.get("last") or 0)
        if price <= 0:
            return 0
        _, min_size = self.get_symbol_size_precision(symbol)
        raw_size = usdt_value / price
        return max(round(raw_size / max(min_size, 0.001)) * max(min_size, 0.001), 0)


# ============================================================
# 工厂
# ============================================================

def create_executor(dry_run: bool = False) -> Optional[BitgetExecutor]:
    from .config import get_config
    cfg = get_config()
    if not cfg.api_key or not cfg.api_secret or not cfg.passphrase:
        logger.warning("API Key 未配置")
        if not dry_run:
            return None
    executor = BitgetExecutor(cfg.api_key, cfg.api_secret, cfg.passphrase)
    executor.dry_run = dry_run
    return executor
