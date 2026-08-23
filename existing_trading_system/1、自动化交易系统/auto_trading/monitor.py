#!/usr/bin/env python3
"""实时监控器 — 持仓/P&L/风控状态追踪

为 Web 面板和命令行提供统一的数据查询接口。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .config import get_config, get_equity
from .executor import BitgetExecutor, PositionInfo
from .rule_engine import get_rule_engine

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ============================================================
# 数据类型
# ============================================================

@dataclass
class DashboardData:
    """监控面板全量数据"""
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())

    # 账户
    equity: float = 0.0
    available: float = 0.0
    start_equity: float = 1650.0
    target_capital: float = 15000.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    progress_pct: float = 0.0

    # 持仓
    positions: List[Dict] = field(default_factory=list)
    position_count: int = 0
    total_margin: float = 0.0
    unrealized_pl: float = 0.0

    # 规则引擎
    daily_trades: int = 0
    max_daily_trades: int = 3
    in_cooldown: bool = False
    circuit_breaker_active: bool = False
    blacklist_count: int = 0

    # 风控
    daily_risk_limit: float = 0.0
    weekly_risk_limit: float = 0.0
    margin_usage_pct: float = 0.0
    risk_level: str = "OK"
    alerts: List[str] = field(default_factory=list)

    # 策略
    market_regime: str = "UNKNOWN"
    fng_value: int = 50
    progress_stage: str = "unknown"
    remaining_days: int = 0
    required_daily_pct: float = 0.0

    # ★ 三市场独立分析（跨市场行情事实源：independent_3market_analysis.py）
    #   —— 禁止从 system_config.json / v35_config.json 的扫描字段读取美股/黄金行情 ——
    independent_3market_available: bool = False
    independent_3market_source_file: str = ""
    us_stocks_score: Optional[float] = None
    us_stocks_regime: str = ""
    gold_score: Optional[float] = None
    gold_regime: str = ""
    crypto_score: Optional[float] = None
    crypto_regime: str = ""
    independent_top_recommendations: List[Dict] = field(default_factory=list)
    independent_data_sources: Dict[str, Any] = field(default_factory=dict)

    # 最近交易
    recent_trades: List[Dict] = field(default_factory=list)


# ============================================================
# 监控器
# ============================================================

class Monitor:
    """实时状态监控器"""

    def __init__(self, executor: Optional[BitgetExecutor] = None):
        self.executor = executor
        self.config = get_config()
        self.engine = get_rule_engine()
        self._trade_history: List[Dict] = []

    def get_full_state(self) -> DashboardData:
        """获取完整的监控面板数据"""
        data = DashboardData()
        cfg = self.config

        # 账户 — 优先从 API 实时拉，fallback 静态文件
        if self.executor:
            try:
                data.equity = self.executor.get_equity()
                data.available = self.executor.get_available()
            except Exception:
                data.equity = get_equity()
        else:
            data.equity = get_equity()
        if data.equity <= 0:
            data.equity = get_equity()
        data.start_equity = cfg.capital.start_equity
        data.target_capital = cfg.capital.target_capital
        data.total_pnl = round(data.equity - data.start_equity, 2)
        if data.start_equity > 0:
            data.total_pnl_pct = round(data.total_pnl / data.start_equity * 100, 2)
            data.progress_pct = round(
                (data.equity - data.start_equity) / (data.target_capital - data.start_equity) * 100, 2
            )

        # 持仓 — 优先 API，兜底账本
        if self.executor:
            try:
                positions = self.executor.get_positions()
                if positions:
                    data.position_count = len(positions)
                    for p in positions:
                        data.total_margin += p.margin_size
                        data.unrealized_pl += p.unrealized_pl
                        data.positions.append({
                            "symbol": p.symbol,
                            "side": p.hold_side,
                            "entry": round(p.open_price_avg, 6),
                            "mark": round(p.mark_price, 6),
                            "size": p.total,
                            "margin": round(p.margin_size, 2),
                            "leverage": p.leverage,
                            "upl": round(p.unrealized_pl, 2),
                            "upl_pct": round(
                                (p.mark_price - p.open_price_avg) / p.open_price_avg * 100 * p.leverage, 2
                            ) if p.open_price_avg > 0 and p.hold_side == "long" else round(
                                (p.open_price_avg - p.mark_price) / p.open_price_avg * 100 * p.leverage, 2
                            ) if p.open_price_avg > 0 else 0,
                            "margin_ratio": round(float(p.margin_ratio) * 100, 2),
                            "sl": p.stop_loss_price,
                            "tp": p.take_profit_price,
                        })
                else:
                    # API 持仓为空 → 兜底账本
                    self._fill_from_ledger(data)
            except Exception:
                self._fill_from_ledger(data)
        else:
            self._fill_from_ledger(data)

        # 风控
        data.daily_risk_limit = round(data.equity * cfg.risk.daily_risk_cap_pct, 2)
        data.weekly_risk_limit = round(data.equity * cfg.risk.weekly_risk_cap_pct, 2)
        data.margin_usage_pct = round(data.total_margin / data.equity * 100, 2) if data.equity > 0 else 0

        # 规则引擎
        summary = self.engine.get_daily_summary()
        data.daily_trades = summary["trades_today"]
        data.max_daily_trades = summary["max_daily"]
        data.in_cooldown = summary["in_cooldown"]
        data.circuit_breaker_active = summary["circuit_breaker"]
        data.blacklist_count = summary["blacklist_count"]

        # 风险等级判定
        data.risk_level, data.alerts = self._assess_level(data)

        # AI 优化器数据
        try:
            from .ai_optimizer import get_optimizer
            opt = get_optimizer()
            analysis = opt.analyze()
            data.market_regime = analysis.get("market_regime", "UNKNOWN")
            data.fng_value = analysis.get("fng", 50)
            data.progress_stage = analysis.get("progress_stage", "unknown")
            data.remaining_days = analysis.get("remaining_days", 0)
            data.required_daily_pct = analysis.get("required_daily_return_pct", 0)
        except Exception:
            pass

        # ★ 三市场独立分析注入（直接读 logs/independent_3market_result_*.json，不读 system_config/v35_config 扫描结果）
        self._inject_independent_3market(data)

        # 最近交易
        data.recent_trades = self._trade_history[-10:]

        return data

    def _inject_independent_3market(self, data: DashboardData):
        """从最新的 independent_3market_result_{YYYYMMDD}.json 注入三市场行情事实。

        设计原则（硬约束）：
        - 行情事实源只来自 independent_3market_analysis.py 的 Web 抓取输出；
        - 禁止从 system_config.json / v35_config.json 的 scan / recommendation 字段获取美股或黄金价格；
        - 读取失败不抛出异常（面板其他字段仍可用）。
        """
        import glob as _g
        log_dir = os.path.join(PROJECT_ROOT, "logs")
        forced = os.environ.get("INDEPENDENT_3MARKET_JSON")
        paths: list = []
        if forced and os.path.exists(forced):
            paths = [forced]
        else:
            paths = sorted(_g.glob(os.path.join(log_dir, "independent_3market_result_*.json")), reverse=True)
        for p in paths[:3]:
            try:
                age = (time.time() - os.path.getmtime(p)) / 3600
                if age > 18:
                    continue
                with open(p) as f:
                    d = json.load(f)
                if not isinstance(d, dict) or str(d.get("status") or "").lower() != "ok":
                    continue
                markets = d.get("markets") or {}
                def _mk(k):
                    m = markets.get(k) or {}
                    return (
                        float(m.get("score_10")) if isinstance(m.get("score_10"), (int, float)) else None,
                        str(m.get("regime") or "")
                    )
                data.independent_3market_available = True
                data.independent_3market_source_file = os.path.basename(p)
                data.us_stocks_score, data.us_stocks_regime = _mk("us_stocks")
                data.gold_score, data.gold_regime = _mk("gold")
                data.crypto_score, data.crypto_regime = _mk("crypto")
                data.independent_top_recommendations = (d.get("top_recommendations_ranked") or [])[:5]
                data.independent_data_sources = (d.get("fetch_sources") or {}) if isinstance(d.get("fetch_sources"), dict) else {}
                if isinstance(data.independent_top_recommendations, list):
                    # 精简字段，避免面板 JSON 过大 — ★ 必须带确定点位数值字段
                    data.independent_top_recommendations = [
                        {
                            "rank": r.get("rank"),
                            "symbol": r.get("symbol"),
                            "market": r.get("market"),
                            "direction": r.get("direction"),
                            "display": r.get("display"),
                            "score": r.get("score"),
                            "rr": r.get("rr"),
                            "regime": r.get("regime"),
                            # —— ★ 确定点位数值（面板直接显示）——
                            "current_price": r.get("current_price"),
                            "entry_price_low": r.get("entry_price_low"),
                            "entry_price_high": r.get("entry_price_high"),
                            "sl_price": r.get("sl_price"),
                            "tp1_price": r.get("tp1_price"),
                            "tp2_price": r.get("tp2_price"),
                            "tp3_price": r.get("tp3_price"),
                            "entry_range_display": r.get("entry_range_display"),
                            "sl_display": r.get("sl_display"),
                            "tp1_display": r.get("tp1_display"),
                            "tp2_display": r.get("tp2_display"),
                            "tp3_display": r.get("tp3_display"),
                            # —— 文字说明（兜底）——
                            "entry_notes": r.get("entry_notes") or r.get("entry_zone"),
                            "sl_notes": r.get("sl_notes"),
                            "tp_notes": r.get("tp_notes"),
                            "reason": (r.get("reason") or "")[:80],
                        }
                        for r in data.independent_top_recommendations if isinstance(r, dict)
                    ]
                return
            except Exception:
                continue
        # 失败保持默认（独立分析不可用）
        data.independent_3market_available = False

    def _assess_level(self, data: DashboardData) -> tuple:
        alerts = []
        level = "OK"

        if data.circuit_breaker_active:
            alerts.append("🚨 熔断生效中")
            level = "CIRCUIT_BREAKER"

        if data.total_pnl < -data.daily_risk_limit:
            alerts.append(f"日亏损超限")
            level = "CRITICAL"

        if data.margin_usage_pct > 12:
            alerts.append(f"保证金占比 {data.margin_usage_pct:.1f}% > 12%")
            if level == "OK":
                level = "WARN"

        for p in data.positions:
            mr = p.get("margin_ratio", 0)
            if mr > 80:
                alerts.append(f"{p['symbol']} 保证金率 {mr:.1f}% 危险")
                level = "CRITICAL"

        return level, alerts

    def _fill_from_ledger(self, data: DashboardData):
        """从本地账本兜底填充持仓数据（当 API 持仓端点不可用时）"""
        try:
            import json, os, time, requests, hmac, hashlib, base64
            from .ledger import get_ledger
            ledger = get_ledger()
            open_positions = ledger.get_open_positions()

            PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]

            data.position_count = len(open_positions)
            for p in open_positions:
                # 获取实时价格
                symbol = p["symbol"]
                price = 0.0
                try:
                    ts = str(int(time.time() * 1000))
                    path = f"/api/v2/mix/market/ticker?symbol={symbol}&productType=USDT-FUTURES"
                    sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
                    h = {"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}
                    r = requests.get("https://api.bitget.com" + path, headers=h, timeout=5).json()
                    if r.get("code") == "00000" and r.get("data"):
                        d = r["data"][0] if isinstance(r["data"], list) else r["data"]
                        price = float(d.get("lastPr", d.get("last", 0)))
                except Exception:
                    pass

                entry = p["entry_price"]
                margin = p["margin"]
                direction = p["direction"]
                if price > 0 and entry > 0:
                    if direction == "long":
                        upl = (price - entry) / entry * margin * 20
                        upl_pct = (price - entry) / entry * 100 * 20
                    else:
                        upl = (entry - price) / entry * margin * 20
                        upl_pct = (entry - price) / entry * 100 * 20
                else:
                    upl, upl_pct = 0, 0

                data.total_margin += margin
                data.unrealized_pl += upl
                data.positions.append({
                    "symbol": symbol,
                    "side": direction,
                    "entry": round(entry, 4),
                    "mark": round(price, 4),
                    "size": p["contracts"],
                    "margin": round(margin, 2),
                    "leverage": 20,
                    "upl": round(upl, 2),
                    "upl_pct": round(upl_pct, 2),
                    "margin_ratio": 0,
                    "sl": None,
                    "tp": None,
                })

            data.total_margin = round(data.total_margin, 2)
            data.unrealized_pl = round(data.unrealized_pl, 2)
        except Exception:
            pass

    def record_trade(self, trade_info: dict):
        """记录一笔交易"""
        trade_info["timestamp"] = datetime.now().isoformat()
        self._trade_history.append(trade_info)

    def get_trade_history(self) -> List[dict]:
        return self._trade_history

    def get_json_state(self) -> str:
        """返回 JSON 格式的状态数据"""
        data = self.get_full_state()
        return json.dumps(data.__dict__, default=str, ensure_ascii=False)


def create_monitor(executor: Optional[BitgetExecutor] = None) -> Monitor:
    return Monitor(executor)
