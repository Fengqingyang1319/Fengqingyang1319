#!/usr/bin/env python3
"""自动交易系统配置管理 — 统一读取 v35_config.json + bitget_api_config.json"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

import requests
import hmac
import hashlib
import base64

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V35_CONFIG_PATH = os.path.join(PROJECT_ROOT, "v35_config.json")
API_CONFIG_PATH = os.path.join(PROJECT_ROOT, "bitget_api_config.json")
SYSTEM_CONFIG_PATH = os.path.join(PROJECT_ROOT, "system_config.json")


# ============================================================
# 数据类定义
# ============================================================

@dataclass
class CapitalConfig:
    start_equity: float = 1650.0           # v4.1: 初始资金
    start_date: str = "2026-08-04"
    end_date: str = "2026-08-31"
    target_capital: float = 15000.0


@dataclass
class RiskConfig:
    single_position_margin_cap_pct: float = 0.05   # v4.1: 单笔≤5%
    total_margin_cap_pct: float = 0.10              # v4.1: 总保证金≤10%
    max_positions: int = 2                          # v4.1: 最多2个交易对
    leverage_fixed: int = 20
    daily_risk_cap_pct: float = 0.06
    weekly_risk_cap_pct: float = 0.10
    fee_rate_total_pct: float = 0.0008
    net_rr_min: float = 2.9                          # 多/空市场最低净盈亏比
    net_rr_sideways: float = 0.5                     # v4.1: 震荡市最低盈亏比
    max_daily_trades: int = 3                         # 每日最大交易笔数
    cooldown_minutes: int = 30                        # 开仓最小间隔（分钟）
    circuit_breaker_loss_pct: float = 0.06            # 熔断触发亏损比例
    guardian_margin_ratio_alert: float = 0.50         # v4.1: 保证金率报警线
    guardian_drawdown_alert: float = 0.06             # v4.1: 权益回撤报警线
    sideways_position_scale: float = 0.50             # v4.1: 震荡市仓位缩放


@dataclass
class StableConfig:
    weight: float = 0.30                                  # v4.1: 稳仓30%
    risk_usd_formula: str = "equity * 0.06 * 0.30"
    score_threshold: float = 6.5                          # v4.1: 统一6.5
    gate_required: List[str] = field(default_factory=lambda: ["ma_breakthrough", "volume_amplified"])
    gate_or_reference: List[str] = field(default_factory=lambda: ["rr_ratio_3to1", "three_timeframe_resonance", "kline_shape"])
    volume_threshold_ratio: float = 1.3
    sl_pct_range: tuple = (1.5, 2.5)
    tp_ratio: float = 3.0
    win_rate_assumption: float = 0.60


@dataclass
class BreakoutConfig:
    weight: float = 0.70                                  # v4.1: 爆发仓70%
    risk_usd_formula: str = "equity * 0.06 * 0.70"
    score_threshold: float = 6.5                          # v4.1: 统一6.5
    sl_pct_range: tuple = (3.0, 8.0)
    tp_ratio: float = 3.0
    win_rate_assumption: float = 0.50


@dataclass
class ShortConfig:
    weight: float = 1.0  # 做空使用爆发仓预算
    score_threshold: float = 6.5                          # v4.1: 统一6.5
    sl_pct_range: tuple = (3.0, 8.0)
    tp_ratio: float = 3.0
    win_rate_assumption: float = 0.60


@dataclass
class TradingConfig:
    capital: CapitalConfig = field(default_factory=CapitalConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    stable: StableConfig = field(default_factory=StableConfig)
    breakout: BreakoutConfig = field(default_factory=BreakoutConfig)
    short: ShortConfig = field(default_factory=ShortConfig)
    api_key: str = ""
    api_secret: str = ""
    passphrase: str = ""

    # 运行时动态数据
    current_equity: float = 2000.0
    circuit_breaker_active: bool = False
    cooldown_until: Optional[datetime] = None
    daily_trade_count: int = 0
    blacklist: Set[str] = field(default_factory=set)

    # v4.1 自动运行配置
    dry_run: bool = True                    # 默认DRY-RUN，8/11切LIVE
    live_start_date: str = "2026-08-11"     # 实盘切换日期
    position_switch_threshold: float = 2000.0  # 权益>$2000切回5%单仓
    day1_target_priority: List[str] = field(default_factory=lambda: ["XAUUSDT", "ETHUSDT", "BEUSDT"])


# ============================================================
# 配置加载器
# ============================================================

_config_instance: Optional[TradingConfig] = None


def _load_json(path: str) -> dict:
    """安全加载JSON文件"""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _read_equity_raw() -> float:
    """直接从snapshot读权益，不依赖get_config（避免循环依赖）"""
    # 1. 尝试API实时
    api_cfg = _load_json(API_CONFIG_PATH)
    if api_cfg:
        try:
            ak, sk, pp = api_cfg["api_key"], api_cfg["api_secret"], api_cfg["passphrase"]
            ts = str(int(time.time() * 1000))
            path = "/api/v3/account/assets"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
            h = {"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}
            r = requests.get("https://api.bitget.com" + path, headers=h, timeout=5).json()
            if r.get("code") == "00000":
                eq = float(r.get("data", {}).get("accountEquity", 0))
                if eq > 0:
                    return eq
        except Exception:
            pass
    # 2. fallback snapshot
    snapshot_path = os.path.join(PROJECT_ROOT, "bitget_account_snapshot.json")
    try:
        with open(snapshot_path) as f:
            data = json.load(f)
        balances = data.get("balance", [])
        if balances:
            return float(balances[0].get("accountEquity", balances[0].get("equity", 0)))
    except Exception:
        pass
    # 3. fallback start_equity
    return 1650.0


def is_live_mode() -> bool:
    """检查当前是否为实盘模式（日期 ≥ live_start_date）"""
    sys_cfg = _load_json(SYSTEM_CONFIG_PATH)
    live_date = sys_cfg.get("trading_mode", {}).get("live_start_date", "2026-08-11")
    return datetime.now().strftime("%Y-%m-%d") >= live_date


def load_config() -> TradingConfig:
    """加载并合并所有配置源，返回统一 TradingConfig"""
    global _config_instance
    if _config_instance is not None:
        return _config_instance

    config = TradingConfig()

    # 1. 读取 v35_config.json
    v35 = _load_json(V35_CONFIG_PATH)
    if v35:
        # 资金配置
        cap = v35.get("capital", {})
        if cap:
            config.capital.start_equity = cap.get("start_equity_usd", 1650)
            config.capital.start_date = cap.get("start_date", "2026-08-04")
            config.capital.end_date = cap.get("end_date", "2026-08-31")
            config.capital.target_capital = cap.get("target_capital", 15000)

        # 硬约束
        hc = v35.get("hard_constraints", {})
        if hc:
            config.risk.single_position_margin_cap_pct = hc.get("single_position_margin_cap_pct", 0.05)
            config.risk.total_margin_cap_pct = hc.get("total_margin_cap_pct", 0.10)
            config.risk.max_positions = hc.get("max_positions", 2)
            config.risk.leverage_fixed = hc.get("leverage_fixed", 20)
            config.risk.daily_risk_cap_pct = hc.get("daily_risk_cap_pct", 0.06)
            config.risk.weekly_risk_cap_pct = hc.get("weekly_risk_cap_pct", 0.10)

        # 手续费
        fees = v35.get("fees", {})
        if fees:
            config.risk.fee_rate_total_pct = fees.get("fee_rate_total_pct", 0.0008)

        # 稳仓配置
        sg = v35.get("stable_gate", {})
        if sg:
            config.stable.volume_threshold_ratio = sg.get("volume_amplified", {}).get("threshold_ratio", 1.3)

        sl_tp = v35.get("stoploss_takeprofit", {})
        if sl_tp:
            si = sl_tp.get("stable_intraday", {})
            if si:
                config.stable.sl_pct_range = (si.get("sl_pct_min", 1.5), si.get("sl_pct_max", 2.5))
                config.stable.tp_ratio = si.get("tp1_ratio", 3.0)

            bo = sl_tp.get("breakout", {})
            if bo:
                config.breakout.sl_pct_range = (bo.get("sl_pct_min", 3.0), bo.get("sl_pct_max", 8.0))
                config.breakout.tp_ratio = bo.get("tp1_ratio", 3.0)

            sh = sl_tp.get("short", {})
            if sh:
                config.short.sl_pct_range = (sh.get("sl_pct_min", 3.0), sh.get("sl_pct_max", 8.0))
                config.short.tp_ratio = sh.get("tp1_ratio", 3.0)

        # 爆发仓评分阈值
        bs = v35.get("breakout_score", {})
        if bs:
            config.breakout.score_threshold = bs.get("score_threshold", 6.5)

        # 做空评分阈值
        ss = v35.get("short_score", {})
        if ss:
            config.short.score_threshold = ss.get("score_threshold", 6.5)

        # 胜率假设
        ev = v35.get("expected_value", {})
        if ev:
            wa = ev.get("win_rate_assumptions", {})
            config.stable.win_rate_assumption = wa.get("stable", 0.60)
            config.breakout.win_rate_assumption = wa.get("breakout", 0.50)
            config.short.win_rate_assumption = wa.get("short", 0.60)

    # 2. 读取 API 配置
    api_cfg = _load_json(API_CONFIG_PATH)
    if api_cfg:
        config.api_key = api_cfg.get("api_key", "")
        config.api_secret = api_cfg.get("api_secret", "")
        config.passphrase = api_cfg.get("passphrase", "")

    # ── v4.1 强制覆盖（v35_config.json 中的旧值不得覆盖以下参数）──
    config.capital.start_equity = 1650.0
    config.risk.single_position_margin_cap_pct = 0.05
    config.risk.total_margin_cap_pct = 0.10
    config.risk.max_positions = 2
    config.stable.weight = 0.30
    config.breakout.weight = 0.70
    config.stable.score_threshold = 6.5
    config.breakout.score_threshold = 6.5
    config.short.score_threshold = 6.5

    # 3. 读取 system_config.json（用户确认的运行配置）
    sys_cfg = _load_json(SYSTEM_CONFIG_PATH)
    if sys_cfg:
        # DRY-RUN / LIVE 模式
        tm = sys_cfg.get("trading_mode", {})
        live_date = tm.get("live_start_date", "2026-08-11")
        config.live_start_date = live_date
        today_str = datetime.now().strftime("%Y-%m-%d")
        config.dry_run = today_str < live_date

        # $2000阈值动态仓位
        pt = sys_cfg.get("position_threshold", {})
        config.position_switch_threshold = pt.get("switch_equity_threshold", 2000.0)

        # Day1标的优先级
        d1 = sys_cfg.get("day1_target_priority", {})
        if d1.get("priority_order"):
            config.day1_target_priority = d1["priority_order"]

    # 4. 动态调整单仓保证金上限：权益≤$2000 → 8%（回撤保护）；>$2000 → 5%
    # 直接读snapshot避免循环依赖（get_equity会调用get_config）
    _equity = _read_equity_raw()
    if _equity <= config.position_switch_threshold:
        config.risk.single_position_margin_cap_pct = 0.08  # 回撤保护8%
    else:
        config.risk.single_position_margin_cap_pct = 0.05  # 正常5%

    _config_instance = config
    return config


def get_config() -> TradingConfig:
    """获取配置单例"""
    return load_config()


def reload_config() -> TradingConfig:
    """强制重新加载配置"""
    global _config_instance
    _config_instance = None
    return load_config()


def get_live_equity() -> float:
    """从 Bitget API 实时获取权益（v4.1: 优先数据源）"""
    api_cfg = _load_json(API_CONFIG_PATH)
    if not api_cfg:
        return get_config().capital.start_equity
    try:
        ak, sk, pp = api_cfg["api_key"], api_cfg["api_secret"], api_cfg["passphrase"]
        ts = str(int(time.time() * 1000))
        path = "/api/v3/account/assets"
        sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
        h = {"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}
        r = requests.get("https://api.bitget.com" + path, headers=h, timeout=10).json()
        if r.get("code") == "00000":
            return float(r.get("data", {}).get("accountEquity", 0))
    except Exception:
        pass
    return get_config().capital.start_equity


def get_equity() -> float:
    """获取当前权益: API实时 > snapshot > start_equity"""
    live = get_live_equity()
    if live > 0 and live != get_config().capital.start_equity:
        return live
    snapshot_path = os.path.join(PROJECT_ROOT, "bitget_account_snapshot.json")
    try:
        with open(snapshot_path) as f:
            data = json.load(f)
        balances = data.get("balance", [])
        if balances:
            b = balances[0]
            equity = float(b.get("accountEquity", b.get("equity", 0)))
            return equity
    except Exception:
        pass
    return get_config().capital.start_equity
