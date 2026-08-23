#!/usr/bin/env python3
"""
智能交易守护引擎 v1.0
====================
整合三大功能:
  1. 本地止盈止损 — Bitget UTA策略订单API不可用，本地监控价格→触发→API平仓
  2. 下单前二次校验 — K线趋势+成交量确认后再下单
  3. 实时盯盘 — 趋势反转检测+K线形态+成交量异动→自动调整或平仓

设计原则:
  - 所有操作通过 Bitget API 执行(非 dry-run)
  - 本地守护独立线程运行，不受 Web 面板影响
  - 止损优先于止盈，风控优先于收益
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import hmac
import hashlib
import base64

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
logger = logging.getLogger("auto_trading.guardian")


# ============================================================
# 数据类型
# ============================================================

class TrendState(Enum):
    UPTREND = "uptrend"
    DOWNTREND = "downtrend"
    SIDEWAYS = "sideways"
    REVERSAL_UP = "reversal_up"      # 底部反转
    REVERSAL_DOWN = "reversal_down"  # 顶部反转


class KlineSignal(Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    DOJI = "doji"
    HAMMER = "hammer"
    SHOOTING_STAR = "shooting_star"
    ENGULFING_BULL = "engulfing_bull"
    ENGULFING_BEAR = "engulfing_bear"


@dataclass
class PositionGuard:
    """持仓守护状态"""
    symbol: str
    direction: str                      # "long" / "short"
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    position_value: float = 0.0         # 开仓仓位价值(USDT), margin×leverage
    contracts: float = 0.0              # 合约张数
    trailing_active: bool = False       # 移动止损是否激活
    trailing_high: float = 0.0          # 做多: 最高价; 做空: 最低价
    trailing_pct: float = 3.0           # 移动止损回撤百分比
    last_price: float = 0.0
    trend_state: TrendState = TrendState.SIDEWAYS
    volume_surge: bool = False          # 成交量异动
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())


# ============================================================
# API 辅助
# ============================================================

class _ApiClient:
    """Bitget API 客户端(单例)"""
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init()
        return cls._instance

    def _init(self):
        with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
            cfg = json.load(f)
        self.ak = cfg["api_key"]
        self.sk = cfg["api_secret"]
        self.pp = cfg["passphrase"]
        self.BASE = "https://api.bitget.com"

    def _sign(self, method: str, path: str, body: str = "") -> str:
        ts = str(int(time.time() * 1000))
        msg = ts + method.upper() + path + body
        sig = base64.b64encode(hmac.new(self.sk.encode(), msg.encode(), hashlib.sha256).digest()).decode()
        return ts, sig

    def get(self, path: str, params: dict = None) -> dict:
        fp = path
        if params:
            fp = path + "?" + "&".join(f"{k}={v}" for k, v in params.items() if v)
        ts, sig = self._sign("GET", fp)
        h = {"ACCESS-KEY": self.ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self.pp}
        try:
            r = requests.get(self.BASE + fp, headers=h, timeout=10)
            return r.json()
        except Exception as e:
            return {"code": "-1", "msg": str(e)}

    def post(self, path: str, body: dict) -> dict:
        bs = json.dumps(body)
        ts, sig = self._sign("POST", path, bs)
        h = {"ACCESS-KEY": self.ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self.pp, "Content-Type": "application/json"}
        try:
            r = requests.post(self.BASE + path, headers=h, json=body, timeout=10)
            return r.json()
        except Exception as e:
            return {"code": "-1", "msg": str(e)}

    def get_ticker(self, symbol: str) -> float:
        r = self.get("/api/v2/mix/market/ticker", {"symbol": symbol, "productType": "USDT-FUTURES"})
        if r.get("code") == "00000" and r.get("data"):
            d = r["data"][0] if isinstance(r["data"], list) else r["data"]
            return float(d.get("lastPr", d.get("last", 0)))
        return 0.0

    def get_klines(self, symbol: str, granularity: str = "15m", limit: int = 20) -> list:
        """获取K线数据"""
        r = self.get("/api/v2/mix/market/candles", {
            "symbol": symbol, "productType": "USDT-FUTURES",
            "granularity": granularity, "limit": str(limit)
        })
        if r.get("code") == "00000" and r.get("data"):
            return r["data"] if isinstance(r["data"], list) else []
        return []

    def close_position(self, symbol: str, hold_side: str, quantity: str) -> bool:
        """平仓 (v4.1: 限价单)"""
        side = "sell" if hold_side == "long" else "buy"
        # 获取市价做限价单参考
        price_val = self.get_ticker(symbol)
        limit_price = ""
        if price_val > 0:
            if hold_side == "long":
                limit_price = str(round(price_val * 0.998, 6))
            else:
                limit_price = str(round(price_val * 1.002, 6))
        
        body = {
            "category": "USDT-FUTURES", "symbol": symbol,
            "side": side, "orderType": "limit",
            "qty": quantity, "posSide": hold_side,
            "price": limit_price,
            "reduceOnly": "yes", "marginMode": "isolated",
        }
        r = self.post("/api/v3/trade/place-order", body)
        return r.get("code") == "00000"


# ============================================================
# K线分析
# ============================================================

class KlineAnalyzer:
    """K线技术分析"""

    @staticmethod
    def calc_ma(klines: list, period: int) -> float:
        """计算移动平均线"""
        if len(klines) < period:
            return 0.0
        closes = [float(k[4]) for k in klines[-period:]]  # index 4 = close
        return sum(closes) / len(closes)

    @staticmethod
    def calc_volume_ratio(klines: list) -> float:
        """计算量比: 最新根 / 前N根均值"""
        if len(klines) < 6:
            return 1.0
        latest_vol = float(klines[-1][5])  # index 5 = volume
        avg_vol = sum(float(k[5]) for k in klines[-6:-1]) / 5
        return latest_vol / avg_vol if avg_vol > 0 else 1.0

    @staticmethod
    def detect_trend(klines: list) -> TrendState:
        """检测趋势: 用MA5/MA20排列"""
        ma5 = KlineAnalyzer.calc_ma(klines, 5)
        ma20 = KlineAnalyzer.calc_ma(klines, 20)
        if ma5 <= 0 or ma20 <= 0:
            return TrendState.SIDEWAYS
        current = float(klines[-1][4])  # close
        if current > ma5 > ma20:
            return TrendState.UPTREND
        elif current < ma5 < ma20:
            return TrendState.DOWNTREND
        return TrendState.SIDEWAYS

    @staticmethod
    def detect_kline_pattern(klines: list) -> KlineSignal:
        """检测K线形态"""
        if len(klines) < 3:
            return KlineSignal.NEUTRAL
        curr = klines[-1]
        prev = klines[-2]
        o, c = float(curr[1]), float(curr[4])   # open, close
        h, l = float(curr[2]), float(curr[3])   # high, low
        body = abs(c - o)
        upper_shadow = h - max(o, c)
        lower_shadow = min(o, c) - l
        total_range = h - l

        if total_range == 0:
            return KlineSignal.NEUTRAL

        # 十字星
        if body < total_range * 0.1:
            return KlineSignal.DOJI

        # 锤子线 (长下影, 小实体, 在底部)
        if lower_shadow > body * 2 and upper_shadow < body * 0.5:
            return KlineSignal.HAMMER

        # 射击之星 (长上影, 小实体, 在顶部)
        if upper_shadow > body * 2 and lower_shadow < body * 0.5:
            return KlineSignal.SHOOTING_STAR

        # 吞没形态
        prev_o, prev_c = float(prev[1]), float(prev[4])
        if c > o and prev_c < prev_o and c > prev_o and o < prev_c:
            return KlineSignal.ENGULFING_BULL
        if c < o and prev_c > prev_o and c < prev_o and o > prev_c:
            return KlineSignal.ENGULFING_BEAR

        if c > o:
            return KlineSignal.BULLISH
        return KlineSignal.BEARISH


# ============================================================
# 下单前二次校验
# ============================================================

class PreTradeChecker:
    """下单前实时校验 — v4.1: 多周期共振确认"""

    def __init__(self):
        self.api = _ApiClient()
        self.analyzer = KlineAnalyzer()

    def verify(self, symbol: str, direction: str) -> Tuple[bool, str]:
        """
        二次校验: 实时K线确认趋势+成交量验证 + 多周期共振
        
        Returns: (通过, 原因)
        """
        klines = self.api.get_klines(symbol, "15m", 20)
        if len(klines) < 10:
            return False, "K线数据不足"

        # 1. 趋势确认
        trend = self.analyzer.detect_trend(klines)
        price = self.api.get_ticker(symbol)

        if direction == "long" and trend == TrendState.DOWNTREND:
            return False, f"做多信号但15m趋势为DOWNTREND, 逆势风险"
        if direction == "short" and trend == TrendState.UPTREND:
            return False, f"做空信号但15m趋势为UPTREND, 逆势风险"

        # 2. 成交量验证
        vol_ratio = self.analyzer.calc_volume_ratio(klines)
        if vol_ratio < 0.5:
            return False, f"量比{vol_ratio:.1f}<0.5, 缩量不宜入场"
        if vol_ratio > 5.0:
            return False, f"量比{vol_ratio:.1f}>5, 异常放量可能有陷阱"

        # 3. K线形态
        pattern = self.analyzer.detect_kline_pattern(klines)
        if direction == "long" and pattern == KlineSignal.SHOOTING_STAR:
            return False, "射击之星形态，可能见顶"
        if direction == "short" and pattern == KlineSignal.HAMMER:
            return False, "锤子线形态，可能见底"

        # 4. 多周期共振确认 (v4.1)
        mtf_ok, mtf_detail = self.verify_multiframe(symbol, direction)
        if not mtf_ok:
            return False, f"多周期共振不足: {mtf_detail}"

        return True, f"趋势{trend.value} 量比{vol_ratio:.1f} 形态{pattern.value} 共振{mtf_detail}"

    def verify_multiframe(self, symbol: str, direction: str) -> Tuple[bool, str]:
        """
        多周期共振确认 (v4.1): 15m/1H/4H/1D 需 ≥ 2/4 一致
        Returns: (通过, "3/4" 等详情)
        """
        timeframes = [
            ("15m", "15m"),
            ("1H", "1h"),
            ("4H", "4h"),
            ("1D", "1d"),
        ]
        aligned = 0
        details = []
        
        for label, granularity in timeframes:
            klines = self.api.get_klines(symbol, granularity, 20)
            if len(klines) < 10:
                details.append(f"{label}:N/A")
                continue
            
            trend = self.analyzer.detect_trend(klines)
            is_aligned = False
            
            if direction == "long" and trend in (TrendState.UPTREND, TrendState.SIDEWAYS):
                is_aligned = True
            elif direction == "short" and trend in (TrendState.DOWNTREND, TrendState.SIDEWAYS):
                is_aligned = True
            
            if is_aligned:
                aligned += 1
            
            details.append(f"{label}:{trend.value[:4]}{'✓' if is_aligned else '✗'}")

        detail_str = f"{aligned}/4 [{','.join(details)}]"
        return aligned >= 2, detail_str


# ============================================================
# 本地止盈止损 + 实时盯盘
# ============================================================

class PositionGuardian:
    """持仓守护引擎 — 本地监控 + 移动止损 + 趋势调整"""

    def __init__(self):
        self.api = _ApiClient()
        self.analyzer = KlineAnalyzer()
        self.guards: Dict[str, PositionGuard] = {}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._check_interval = 5  # 秒
        self.on_stop_loss: Optional[Callable] = None
        self.on_take_profit: Optional[Callable] = None
        self.on_trend_exit: Optional[Callable] = None
        self.on_circuit_breaker: Optional[Callable] = None
        # v4.1: 日/周亏损追踪（合并 risk_controller）
        self._day_start_equity: float = 0.0
        self._week_start_equity: float = 0.0
        self._circuit_breaker_triggered = False

    def add_position(self, symbol: str, direction: str, entry_price: float,
                     stop_loss_pct: float, take_profit_pct: float,
                     trailing_pct: float = 3.0,
                     position_value: float = 0.0, contracts: float = 0.0):
        """注册一个需要守护的持仓"""
        if direction == "long":
            sl_price = entry_price * (1 - stop_loss_pct / 100)
            tp_price = entry_price * (1 + take_profit_pct / 100)
        else:
            sl_price = entry_price * (1 + stop_loss_pct / 100)
            tp_price = entry_price * (1 - take_profit_pct / 100)

        guard = PositionGuard(
            symbol=symbol, direction=direction,
            entry_price=entry_price,
            stop_loss_price=round(sl_price, 6),
            take_profit_price=round(tp_price, 6),
            trailing_pct=trailing_pct,
            last_price=entry_price,
            position_value=position_value,
            contracts=contracts,
        )
        self.guards[symbol] = guard
        logger.info(f"守护 {symbol} {direction}: SL={guard.stop_loss_price} TP={guard.take_profit_price} 仓位=${position_value:,.0f}")

    def remove_position(self, symbol: str):
        """移除守护"""
        if symbol in self.guards:
            del self.guards[symbol]

    def start(self):
        """启动后台守护线程 — 先从账本加载全部持仓"""
        if self._running:
            return
        # 从账本加载所有未平仓持仓到守护
        self._load_all_from_ledger()
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._guard_loop, daemon=True, name="PositionGuardian")
        self._thread.start()
        logger.info(f"持仓守护引擎已启动，守护 {len(self.guards)} 个持仓")

    def _load_all_from_ledger(self):
        """从本地账本加载所有未平仓持仓，注册到守护"""
        try:
            from .ledger import get_ledger
            ledger = get_ledger()
            open_positions = ledger.get_open_positions()
            for p in open_positions:
                symbol = p.get("symbol", "")
                direction = p.get("direction", "")
                if not symbol or symbol in self.guards:
                    continue
                entry_price = p.get("entry_price", 0)
                position_value = p.get("position_value", 0)
                contracts = p.get("contracts", 0)
                margin = p.get("margin", 0)
                if entry_price <= 0:
                    continue

                # v4.1: 使用配置默认止损/止盈（账本加载用爆发仓参数作为保守默认）
                from .config import get_config
                cfg = get_config()
                sl_pct = cfg.breakout.sl_pct_range[0]       # 3%
                tp_pct = sl_pct * cfg.breakout.tp_ratio     # 9% (3x)
                if direction == "long":
                    sl_price = round(entry_price * (1 - sl_pct / 100), 6)
                    tp_price = round(entry_price * (1 + tp_pct / 100), 6)
                else:
                    sl_price = round(entry_price * (1 + sl_pct / 100), 6)
                    tp_price = round(entry_price * (1 - tp_pct / 100), 6)

                guard = PositionGuard(
                    symbol=symbol, direction=direction,
                    entry_price=entry_price,
                    stop_loss_price=round(sl_price, 6),
                    take_profit_price=round(tp_price, 6),
                    trailing_pct=3.0,
                    last_price=entry_price,
                    position_value=position_value,
                    contracts=contracts,
                )
                self.guards[symbol] = guard
                logger.info(f"从账本加载 {symbol} {direction} 开仓@{entry_price} 仓位${position_value}")
        except Exception as e:
            logger.error(f"从账本加载持仓失败: {e}")

    def stop(self):
        """停止守护"""
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _guard_loop(self):
        """守护主循环 — 逐笔守护 + 账户级兜底"""
        last_account_check = 0
        while not self._stop_event.is_set():
            try:
                # 逐笔持仓守护（账本中的）
                for symbol, guard in list(self.guards.items()):
                    self._check_guard(guard)
                
                # 每 60 秒做一次账户级健康检查（兜底未知持仓）
                now = time.time()
                if now - last_account_check > 60:
                    self._check_account_health()
                    last_account_check = now
            except Exception as e:
                logger.error(f"守护异常: {e}")
            self._stop_event.wait(self._check_interval)

    def _check_account_health(self):
        """
        账户级健康检查 — 保证金率/回撤/日亏损/周亏损（v4.1 统一风控层）。
        """
        try:
            data = self.api.get("/api/v3/account/assets")
            if data.get("code") != "00000":
                return
            d = data.get("data", {})
            equity = float(d.get("accountEquity", 0))
            mgn_ratio = float(d.get("mgnRatio", 0))

            # ── 初始化日/周基准 ──
            if self._day_start_equity == 0:
                self._day_start_equity = equity
            if self._week_start_equity == 0:
                self._week_start_equity = equity

            # ── 日亏损熔断 (v4.1: 亏损 > 权益×6%) ──
            from .config import get_config
            cfg = get_config()
            daily_risk = self._day_start_equity * cfg.risk.daily_risk_cap_pct
            daily_loss = self._day_start_equity - equity
            if daily_loss > daily_risk and not self._circuit_breaker_triggered:
                logger.critical(f"🚨 日亏损熔断! 日亏${daily_loss:.0f} > 限额${daily_risk:.0f}")
                self._circuit_breaker_triggered = True
                if self.on_circuit_breaker:
                    self.on_circuit_breaker({"reason": "日亏损超限", "loss": daily_loss, "limit": daily_risk})
                self._write_circuit_breaker("日亏损超限", equity)

            # ── 周亏损熔断 ──
            weekly_risk = self._week_start_equity * cfg.risk.weekly_risk_cap_pct
            weekly_loss = self._week_start_equity - equity
            if weekly_loss > weekly_risk and not self._circuit_breaker_triggered:
                logger.critical(f"🚨 周亏损熔断! 周亏${weekly_loss:.0f} > 限额${weekly_risk:.0f}")
                self._circuit_breaker_triggered = True
                if self.on_circuit_breaker:
                    self.on_circuit_breaker({"reason": "周亏损超限", "loss": weekly_loss, "limit": weekly_risk})
                self._write_circuit_breaker("周亏损超限", equity)

            # ── 保证金率 > 50% (v4.1) ──
            if mgn_ratio > cfg.risk.guardian_margin_ratio_alert:
                logger.critical(f"🚨 保证金率 {mgn_ratio:.1%} 危险！建议立即减仓")
                if self.on_trend_exit:
                    self.on_trend_exit({"reason": "保证金率过高", "mgn_ratio": mgn_ratio})

            # ── 权益回撤 > 6% (v4.1) ──
            if not hasattr(self, '_start_equity'):
                self._start_equity = equity
            drawdown = (self._start_equity - equity) / self._start_equity if self._start_equity > 0 else 0
            if drawdown > cfg.risk.guardian_drawdown_alert:
                logger.critical(f"🚨 权益回撤 {drawdown:.1%}！建议暂停交易")
        except Exception as e:
            logger.debug(f"账户健康检查失败: {e}")

    def _write_circuit_breaker(self, reason: str, equity: float):
        """写入熔断状态文件"""
        try:
            import json
            path = os.path.join(PROJECT_ROOT, "circuit_breaker_state.json")
            with open(path, "w") as f:
                json.dump({
                    "triggered_at": datetime.now().isoformat(),
                    "trigger_reason": reason,
                    "level": "BLOCKED",
                    "equity_at_trigger": round(equity, 2),
                }, f, indent=2)
        except Exception:
            pass

    def reset_daily(self):
        """跨日重置日统计"""
        data = self.api.get("/api/v3/account/assets")
        if data.get("code") == "00000":
            eq = float(data.get("data", {}).get("accountEquity", 0))
            if eq > 0:
                self._day_start_equity = eq
            if self._week_start_equity == 0:
                self._week_start_equity = eq

    def _check_guard(self, guard: PositionGuard):
        """检查单个持仓"""
        price = self.api.get_ticker(guard.symbol)
        if price <= 0:
            return

        guard.last_price = price
        guard.updated_at = datetime.now().isoformat()

        # 1. 止损检查（最高优先级）
        if guard.direction == "long" and price <= guard.stop_loss_price:
            logger.warning(f"🔴 止损触发 {guard.symbol} long: {price} <= {guard.stop_loss_price}")
            self._execute_close(guard, "止损")
            return
        if guard.direction == "short" and price >= guard.stop_loss_price:
            logger.warning(f"🔴 止损触发 {guard.symbol} short: {price} >= {guard.stop_loss_price}")
            self._execute_close(guard, "止损")
            return

        # 2. 止盈检查
        if guard.direction == "long" and price >= guard.take_profit_price:
            logger.info(f"🟢 止盈触发 {guard.symbol}: {price} >= {guard.take_profit_price}")
            self._execute_close(guard, "止盈")
            return
        if guard.direction == "short" and price <= guard.take_profit_price:
            logger.info(f"🟢 止盈触发 {guard.symbol}: {price} <= {guard.take_profit_price}")
            self._execute_close(guard, "止盈")
            return

        # 3. 移动止损更新
        self._update_trailing(guard, price)

        # 4. 趋势反转检测（每30秒检查一次K线）
        if int(time.time()) % 30 < self._check_interval:
            klines = self.api.get_klines(guard.symbol, "15m", 20)
            if len(klines) >= 10:
                trend = self.analyzer.detect_trend(klines)
                vol_ratio = self.analyzer.calc_volume_ratio(klines)
                pattern = self.analyzer.detect_kline_pattern(klines)

                # 趋势反转检测
                if guard.direction == "long" and trend == TrendState.REVERSAL_DOWN:
                    logger.warning(f"⚠️ 趋势反转 {guard.symbol}: 多头持仓遇见顶信号")
                    if vol_ratio > 2.0:
                        self._execute_close(guard, f"趋势反转+放量{vol_ratio:.1f}x")
                        return

                if guard.direction == "short" and trend == TrendState.REVERSAL_UP:
                    logger.warning(f"⚠️ 趋势反转 {guard.symbol}: 空头持仓遇见底信号")
                    if vol_ratio > 2.0:
                        self._execute_close(guard, f"趋势反转+放量{vol_ratio:.1f}x")
                        return

                # K线形态警报
                if guard.direction == "long" and pattern == KlineSignal.SHOOTING_STAR:
                    logger.warning(f"⚠️ 射击之星 {guard.symbol}: 可能见顶, 收紧止损")
                    guard.trailing_pct = max(1.5, guard.trailing_pct - 1.0)

                if guard.direction == "short" and pattern == KlineSignal.HAMMER:
                    logger.warning(f"⚠️ 锤子线 {guard.symbol}: 可能见底, 收紧止损")
                    guard.trailing_pct = max(1.5, guard.trailing_pct - 1.0)

    def _update_trailing(self, guard: PositionGuard, price: float):
        """更新移动止损"""
        if not guard.trailing_active:
            guard.trailing_active = True
            guard.trailing_high = price if guard.direction == "long" else price
            return

        if guard.direction == "long":
            if price > guard.trailing_high:
                guard.trailing_high = price
                # 移动止损 = 最高价 × (1 - 回撤%)
                new_sl = guard.trailing_high * (1 - guard.trailing_pct / 100)
                if new_sl > guard.stop_loss_price:
                    guard.stop_loss_price = round(new_sl, 6)
                    logger.info(f"📈 移动止损 {guard.symbol}: SL→{guard.stop_loss_price} (高{guard.trailing_high})")
        else:
            if price < guard.trailing_high:
                guard.trailing_high = price
                new_sl = guard.trailing_high * (1 + guard.trailing_pct / 100)
                if new_sl < guard.stop_loss_price:
                    guard.stop_loss_price = round(new_sl, 6)
                    logger.info(f"📉 移动止损 {guard.symbol}: SL→{guard.stop_loss_price} (低{guard.trailing_high})")

    def _execute_close(self, guard: PositionGuard, reason: str):
        """执行平仓并记账 (v4.1: 限价单 + 账本张数兜底)"""
        logger.warning(f"💥 执行平仓 {guard.symbol} {guard.direction}: {reason}")

        close_price = guard.last_price
        
        # ── 记账: PnL = position_value × 涨跌幅 ──
        try:
            from .ledger import get_ledger
            ledger = get_ledger()
            if guard.direction == "long":
                pnl_pct = (close_price - guard.entry_price) / guard.entry_price
            else:
                pnl_pct = (guard.entry_price - close_price) / guard.entry_price
            realized_pnl = round(guard.position_value * pnl_pct, 2)
            ledger.record_close(guard.symbol, guard.direction, close_price, 
                              pnl=realized_pnl, reason=reason)
        except Exception as e:
            logger.error(f"记账失败: {e}")

        # ── 获取合约张数：优先 API, 兜底 guard.contracts ──
        qty = str(guard.contracts) if guard.contracts > 0 else "0.01"
        from .executor import create_executor
        ex = create_executor(dry_run=False)
        if ex:
            try:
                for pos in ex.get_positions(guard.symbol):
                    if pos.symbol == guard.symbol and pos.hold_side == guard.direction:
                        qty = str(max(0.01, pos.total))
                        break
            except Exception:
                pass  # API 不可用，用 guard.contracts 兜底

        ok = self.api.close_position(guard.symbol, guard.direction, qty)
        if ok:
            logger.info(f"✅ 平仓成功 {guard.symbol} {qty}张 @${close_price}")
            if reason == "止损" and self.on_stop_loss:
                self.on_stop_loss(guard)
            elif reason == "止盈" and self.on_take_profit:
                self.on_take_profit(guard)
            else:
                if self.on_trend_exit:
                    self.on_trend_exit(guard)
        else:
            logger.error(f"❌ 平仓失败 {guard.symbol}")
        self.remove_position(guard.symbol)

        # 全部平仓后自动生成每日总结
        if len(self.guards) == 0:
            try:
                import subprocess, sys
                subprocess.Popen([sys.executable, os.path.join(PROJECT_ROOT, "daily_summary.py"), "--auto"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                logger.info("📊 持仓全部清空，已触发每日交易总结生成")
            except Exception:
                pass


# ============================================================
# 全局单例
# ============================================================

_guardian: Optional[PositionGuardian] = None
_pre_checker: Optional[PreTradeChecker] = None
_sizer: Optional[PositionSizer] = None


def get_guardian() -> PositionGuardian:
    global _guardian
    if _guardian is None:
        _guardian = PositionGuardian()
    return _guardian


def get_pre_checker() -> PreTradeChecker:
    global _pre_checker
    if _pre_checker is None:
        _pre_checker = PreTradeChecker()
    return _pre_checker
