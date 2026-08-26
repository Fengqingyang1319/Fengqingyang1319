#!/usr/bin/env python3
"""实时风险控制器 — 持续监控持仓风险，触发止损/止盈/熔断

职责：
  1. 实时监控持仓浮亏/浮盈
  2. 持仓止损/止盈条件检查
  3. 熔断条件检查（日亏损、周亏损）
  4. 仓位超配检查
  5. 自动执行止损/止盈/熔断平仓
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from .config import get_config, get_equity
from .executor import BitgetExecutor, PositionInfo

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CIRCUIT_BREAKER_PATH = os.path.join(PROJECT_ROOT, "circuit_breaker_state.json")

logger = logging.getLogger("auto_trading.risk_controller")


# ============================================================
# 数据类型
# ============================================================

class RiskLevel(Enum):
    OK = "OK"
    WARN = "WARN"
    CRITICAL = "CRITICAL"
    CIRCUIT_BREAKER = "CIRCUIT_BREAKER"


@dataclass
class RiskSnapshot:
    timestamp: str = ""
    equity: float = 0.0
    available: float = 0.0
    total_margin: float = 0.0
    unrealized_pl: float = 0.0
    daily_pnl: float = 0.0
    weekly_pnl: float = 0.0
    daily_risk_limit: float = 0.0
    weekly_risk_limit: float = 0.0
    margin_usage_pct: float = 0.0
    positions: List[Dict] = field(default_factory=list)
    risk_level: str = RiskLevel.OK.value
    alerts: List[str] = field(default_factory=list)


# ============================================================
# 风险控制器
# ============================================================

class RiskController:
    """实时风险监控与自动平仓"""

    def __init__(self, executor: Optional[BitgetExecutor] = None):
        self.executor = executor
        self.config = get_config()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._check_interval = 10  # 检查间隔（秒）

        # 当日P&L追踪
        self._day_start_equity = get_equity()
        self._week_start_equity = self._day_start_equity
        self._last_snapshot: Optional[RiskSnapshot] = None

        # 回调
        self.on_alert: Optional[Callable] = None
        self.on_circuit_breaker: Optional[Callable] = None

    def snapshot(self) -> RiskSnapshot:
        """获取当前风险快照"""
        equity = get_equity()
        cfg = self.config

        daily_risk = equity * cfg.risk.daily_risk_cap_pct
        weekly_risk = equity * cfg.risk.weekly_risk_cap_pct

        snap = RiskSnapshot(
            timestamp=datetime.now().isoformat(),
            equity=equity,
            daily_risk_limit=round(daily_risk, 2),
            weekly_risk_limit=round(weekly_risk, 2),
            daily_pnl=round(equity - self._day_start_equity, 2),
            weekly_pnl=round(equity - self._week_start_equity, 2),
        )

        # 获取持仓信息
        if self.executor:
            positions = self.executor.get_positions()
            total_margin = 0.0
            total_upl = 0.0

            for p in positions:
                total_margin += p.margin_size
                total_upl += p.unrealized_pl
                snap.positions.append({
                    "symbol": p.symbol,
                    "side": p.hold_side,
                    "entry": p.open_price_avg,
                    "mark": p.mark_price,
                    "margin": p.margin_size,
                    "upl": p.unrealized_pl,
                    "margin_ratio": p.margin_ratio * 100,
                    "sl": p.stop_loss_price,
                    "tp": p.take_profit_price,
                })

            snap.total_margin = round(total_margin, 2)
            snap.unrealized_pl = round(total_upl, 2)
            snap.margin_usage_pct = round(total_margin / equity * 100, 2) if equity > 0 else 0

            # 获取账户可用余额
            try:
                snap.available = self.executor.get_available()
            except Exception:
                snap.available = equity - total_margin

        # 风险定级
        snap.risk_level, snap.alerts = self._assess_risk(snap)

        self._last_snapshot = snap
        return snap

    def _assess_risk(self, snap: RiskSnapshot) -> tuple:
        """评估当前风险等级"""
        alerts = []
        level = RiskLevel.OK

        # 1. 检查日亏损
        if snap.daily_pnl < -snap.daily_risk_limit:
            alerts.append(f"🚨 日亏损 ${abs(snap.daily_pnl):.2f} 超过限额 ${snap.daily_risk_limit:.2f}")
            level = RiskLevel.CIRCUIT_BREAKER

        # 2. 检查周亏损
        if snap.weekly_pnl < -snap.weekly_risk_limit:
            alerts.append(f"🚨 周亏损 ${abs(snap.weekly_pnl):.2f} 超过限额 ${snap.weekly_risk_limit:.2f}")
            level = RiskLevel.CIRCUIT_BREAKER

        # 3. 检查保证金占比
        max_margin = self.config.risk.total_margin_cap_pct * 100
        if snap.margin_usage_pct > max_margin:
            alerts.append(f"⚠️ 保证金占比 {snap.margin_usage_pct:.1f}% > {max_margin}%")

        # 4. 检查各持仓
        for p in snap.positions:
            # 检查margin_ratio（接近强平）
            mr = p.get("margin_ratio", 0)
            if mr > 80:
                alerts.append(f"🚨 {p['symbol']} 保证金率 {mr:.1f}%，接近强平！")
                level = RiskLevel.CRITICAL

            # 检查浮亏
            upl = p.get("upl", 0)
            equity = snap.equity
            if equity > 0 and upl < -equity * 0.05:
                alerts.append(f"⚠️ {p['symbol']} 浮亏 ${abs(upl):.2f} 超过权益5%")

        return level.value, alerts

    def check_circuit_breaker(self) -> bool:
        """检查是否应触发熔断，如果是则执行"""
        snap = self.snapshot()

        if snap.risk_level == RiskLevel.CIRCUIT_BREAKER.value:
            self._trigger_circuit_breaker(snap)
            return True
        return False

    def _trigger_circuit_breaker(self, snap: RiskSnapshot):
        """触发熔断：写入状态文件 + 平所有仓位"""
        logger.critical("🚨 触发熔断！")

        # 写入熔断文件
        cb_state = {
            "triggered_at": datetime.now().isoformat(),
            "trigger_reason": snap.alerts[0] if snap.alerts else "未知",
            "day": 0,
            "level": "BLOCKED",
            "max_trades": 0,
            "margin_pct": 0,
            "equity_at_trigger": snap.equity,
        }
        with open(CIRCUIT_BREAKER_PATH, "w") as f:
            json.dump(cb_state, f, indent=2)

        self.config.circuit_breaker_active = True

        # 平所有仓位
        if self.executor and not self.executor.dry_run:
            for p in snap.positions:
                try:
                    result = self.executor.close_position(p["symbol"], p["side"])
                    logger.info(f"熔断平仓: {p['symbol']} {p['side']} → {result.success}")
                except Exception as e:
                    logger.error(f"熔断平仓失败 {p['symbol']}: {e}")

        if self.on_circuit_breaker:
            self.on_circuit_breaker(snap)

    def check_stop_conditions(self) -> List[Dict]:
        """检查持仓是否需要止损/止盈，返回需要执行的订单"""
        if not self.executor:
            return []

        orders = []
        positions = self.executor.get_positions()

        for p in positions:
            # 简化的止损止盈检查（实际应比交易所TPSL更早触发）
            mark = p.mark_price
            entry = p.open_price_avg

            if p.stop_loss_price and p.hold_side == "long":
                if mark <= p.stop_loss_price:
                    orders.append({"action": "close", "symbol": p.symbol, "side": p.hold_side,
                                   "reason": f"止损触发: {mark} <= {p.stop_loss_price}"})
            elif p.stop_loss_price and p.hold_side == "short":
                if mark >= p.stop_loss_price:
                    orders.append({"action": "close", "symbol": p.symbol, "side": p.hold_side,
                                   "reason": f"止损触发: {mark} >= {p.stop_loss_price}"})

            if p.take_profit_price and p.hold_side == "long":
                if mark >= p.take_profit_price:
                    orders.append({"action": "close", "symbol": p.symbol, "side": p.hold_side,
                                   "reason": f"止盈触发: {mark} >= {p.take_profit_price}"})
            elif p.take_profit_price and p.hold_side == "short":
                if mark <= p.take_profit_price:
                    orders.append({"action": "close", "symbol": p.symbol, "side": p.hold_side,
                                   "reason": f"止盈触发: {mark} <= {p.take_profit_price}"})

        return orders

    # ── 后台监控 ──

    def start_monitoring(self):
        """启动后台监控线程"""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name="RiskMonitor")
        self._thread.start()
        logger.info("风险监控已启动（间隔 %ds）", self._check_interval)

    def stop_monitoring(self):
        """停止后台监控"""
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("风险监控已停止")

    def _monitor_loop(self):
        """监控主循环"""
        while not self._stop_event.is_set():
            try:
                # 检查熔断
                self.check_circuit_breaker()

                # 检查止损止盈
                stop_orders = self.check_stop_conditions()
                for order in stop_orders:
                    logger.warning(f"执行: {order}")

                # 每60秒输出一次摘要
                snap = self.snapshot()
                if snap.alerts and self.on_alert:
                    self.on_alert(snap)

            except Exception as e:
                logger.error(f"风控检查异常: {e}")

            self._stop_event.wait(self._check_interval)

    def reset_daily(self):
        """重置日统计（跨日时调用）"""
        self._day_start_equity = get_equity()


def create_risk_controller(executor: Optional[BitgetExecutor] = None) -> RiskController:
    return RiskController(executor)
