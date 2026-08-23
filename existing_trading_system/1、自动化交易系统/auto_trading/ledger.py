#!/usr/bin/env python3
"""本地持仓账本 v1.0 — 权威持仓数据源

Bitget UTA 的持仓查询 API 不可用(v3全404, v2全40085)。
因此系统自己维护持仓账本 —— 每笔开仓/平仓自动记录到本地 JSON 文件。

特性:
  - 持久化: 重启不丢失
  - 原子写入: 先写临时文件再 rename，防止损坏
  - 精确追踪: 开仓价、数量、价值全部记录
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER_PATH = os.path.join(PROJECT_ROOT, "position_ledger.json")

logger = logging.getLogger("auto_trading.ledger")


# ============================================================
# 数据类型
# ============================================================

@dataclass
class Position:
    """单笔持仓"""
    symbol: str
    direction: str                     # "long" / "short"
    entry_price: float
    contracts: float
    position_value: float              # 开仓时价值(USDT)
    margin: float
    opened_at: str                     # ISO时间
    order_id: str = ""
    status: str = "open"               # "open" / "closed"
    closed_at: str = ""
    close_price: float = 0.0
    close_pnl: float = 0.0
    tags: List[str] = field(default_factory=list)


@dataclass
class LedgerData:
    """账本文件格式"""
    version: str = "1.0"
    updated_at: str = ""
    positions: List[dict] = field(default_factory=list)
    summary: dict = field(default_factory=lambda: {
        "total_open_value": 0.0,       # 所有未平仓总价值
        "total_open_count": 0,         # 未平仓数量
        "total_margin": 0.0,           # 总保证金
        "total_closed_pnl": 0.0,       # 已平仓总盈亏
    })


# ============================================================
# 账本管理器
# ============================================================

class PositionLedger:
    """持仓账本 — 线程安全，持久化"""

    def __init__(self):
        self._lock = threading.Lock()
        self._data: Optional[LedgerData] = None
        self._load()

    # ── 持久化 ──

    def _load(self):
        """从文件加载账本"""
        if os.path.exists(LEDGER_PATH):
            try:
                with open(LEDGER_PATH, "r") as f:
                    raw = json.load(f)
                self._data = LedgerData(
                    version=raw.get("version", "1.0"),
                    updated_at=raw.get("updated_at", ""),
                    positions=[dict(p) for p in raw.get("positions", [])],
                    summary=dict(raw.get("summary", {})),
                )
                self._recalc_summary()
                logger.info(f"账本加载: {len(self._data.positions)}条记录, {self._data.summary['total_open_count']}个未平仓")
            except Exception as e:
                logger.warning(f"账本加载失败: {e}")
                self._data = LedgerData(updated_at=datetime.now().isoformat())
        else:
            self._data = LedgerData(updated_at=datetime.now().isoformat())
            self._save()

    def _save(self):
        """保存到文件(原子写入)"""
        try:
            fd, tmp = tempfile.mkstemp(suffix=".json", dir=PROJECT_ROOT)
            with os.fdopen(fd, "w") as f:
                json.dump({
                    "version": self._data.version,
                    "updated_at": datetime.now().isoformat(),
                    "positions": self._data.positions,
                    "summary": self._data.summary,
                }, f, indent=2, ensure_ascii=False)
            os.replace(tmp, LEDGER_PATH)
        except Exception as e:
            logger.error(f"账本保存失败: {e}")

    def _recalc_summary(self):
        """重新计算汇总数据"""
        total_value = 0.0
        total_margin = 0.0
        total_count = 0
        total_pnl = 0.0
        for p in self._data.positions:
            if p.get("status") == "open":
                total_value += p.get("position_value", 0)
                total_margin += p.get("margin", 0)
                total_count += 1
            else:
                total_pnl += p.get("close_pnl", 0)
        self._data.summary = {
            "total_open_value": round(total_value, 2),
            "total_open_count": total_count,
            "total_margin": round(total_margin, 2),
            "total_closed_pnl": round(total_pnl, 2),
        }

    # ── 操作 ──

    def record_open(self, symbol: str, direction: str, entry_price: float,
                    contracts: float, margin: float, order_id: str = "",
                    tags: List[str] = None) -> Position:
        """记录开仓
        
        position_value 计算: margin × leverage_fixed(20x)
        不能用 contracts × price，因为 Bitget USDT-M 合约有独立面值(sizeMultiplier)
        """
        with self._lock:
            position_value = round(margin * 20, 2)  # margin × 固定杠杆 = 仓位价值
            pos = Position(
                symbol=symbol, direction=direction,
                entry_price=entry_price, contracts=contracts,
                position_value=position_value, margin=round(margin, 2),
                opened_at=datetime.now().isoformat(),
                order_id=order_id, tags=tags or [],
            )
            self._data.positions.append(asdict(pos))
            self._recalc_summary()
            self._save()
            logger.info(f"📝 开仓记账: {symbol} {direction} {contracts}张 @${entry_price} = ${position_value}")
            return pos

    def record_close(self, symbol: str, direction: str, close_price: float,
                     pnl: float = 0.0, reason: str = "") -> bool:
        """记录平仓 — 匹配最早的未平仓同向单"""
        with self._lock:
            for p in self._data.positions:
                if (p.get("symbol") == symbol and p.get("direction") == direction
                        and p.get("status") == "open"):
                    p["status"] = "closed"
                    p["closed_at"] = datetime.now().isoformat()
                    p["close_price"] = close_price
                    p["close_pnl"] = round(pnl, 2)
                    p["close_reason"] = reason
                    self._recalc_summary()
                    self._save()
                    logger.info(f"📝 平仓记账: {symbol} {direction} @${close_price} PnL=${pnl:.2f}")
                    return True
            logger.warning(f"未找到可平仓的 {symbol} {direction}")
            return False

    def get_open_positions(self) -> List[dict]:
        """获取所有未平仓持仓"""
        if not self._data:
            return []
        return [p for p in self._data.positions if p.get("status") == "open"]

    def get_total_exposure(self) -> float:
        """获取未平仓总价值(USDT)"""
        if not self._data:
            return 0.0
        return self._data.summary.get("total_open_value", 0.0)

    def get_total_margin(self) -> float:
        """获取总保证金"""
        if not self._data:
            return 0.0
        return self._data.summary.get("total_margin", 0.0)

    def get_total_closed_pnl(self) -> float:
        """获取已平仓总盈亏"""
        if not self._data:
            return 0.0
        return self._data.summary.get("total_closed_pnl", 0.0)

    def get_summary(self) -> dict:
        """获取完整汇总"""
        return dict(self._data.summary) if self._data else {}

    def get_all_positions(self) -> List[dict]:
        """获取所有持仓(含已平仓)"""
        return list(self._data.positions) if self._data else []

    def sync_entry_from_ticker(self, symbol: str) -> bool:
        """
        用实时 ticker 价格更新持仓入场价（当持仓详情API不可用时）。
        仅在 entry_price 为 0 或有 estimated_entry 标签时更新。
        
        Returns: True if updated
        """
        try:
            import requests, hmac, hashlib, base64, time
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]
            ts = str(int(time.time() * 1000))
            path = f"/api/v2/mix/market/ticker?symbol={symbol}&productType=USDT-FUTURES"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
            h = {"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}
            r = requests.get("https://api.bitget.com" + path, headers=h, timeout=10).json()
            if r.get("code") != "00000" or not r.get("data"):
                return False
            d = r["data"][0] if isinstance(r["data"], list) else r["data"]
            price = float(d.get("lastPr", d.get("last", 0)))
            if price <= 0:
                return False

            with self._lock:
                for p in self._data.positions:
                    if p["symbol"] == symbol and p["status"] == "open":
                        if p["entry_price"] == 0 or "estimated_entry" in p.get("tags", []):
                            p["entry_price"] = round(price, 4)
                            p["position_value"] = round(p["margin"] * 20, 2)
                            if "estimated_entry" not in p.get("tags", []):
                                p.setdefault("tags", []).append("estimated_entry")
                            self._recalc_summary()
                            self._save()
                            logger.info(f"账本入场价同步 {symbol}: → ${price}")
                            return True
            return False
        except Exception as e:
            logger.warning(f"入场价同步失败: {e}")
            return False

    def validate_position_values(self) -> dict:
        """
        防错校验: 验证每笔持仓的 position_value = margin × leverage (20x)
        允许 ±5% 的浮点误差
        
        Returns: {"valid": bool, "issues": [str]}
        """
        issues = []
        for i, p in enumerate(self._data.positions):
            if p.get("status") != "open":
                continue
            expected = round(p.get("margin", 0) * 20, 2)
            actual = p.get("position_value", 0)
            if expected == 0 and actual == 0:
                continue
            if expected > 0 and abs(actual - expected) / expected > 0.05:
                issues.append(
                    f"持仓#{i} {p.get('symbol')}: position_value=${actual} ≠ "
                    f"margin×20=${expected} (偏差{abs(actual-expected)/expected*100:.1f}%)"
                )
        return {"valid": len(issues) == 0, "issues": issues}

    def check_data_integrity(self) -> dict:
        """数据完整性校验: 对比 API 估算值"""
        try:
            import requests, hmac, hashlib, base64, time
            with open(os.path.join(PROJECT_ROOT, "bitget_api_config.json")) as f:
                cfg = json.load(f)
            ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]
            ts = str(int(time.time() * 1000))
            p = "/api/v3/account/assets"
            sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + p).encode(), hashlib.sha256).digest()).decode()
            r = requests.get("https://api.bitget.com" + p, headers={"ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp}, timeout=10).json()
            if r.get("code") == "00000":
                d = r.get("data", {})
                api_equity = float(d.get("accountEquity", 0))
                assets = d.get("assets", [])
                sum_eq = sum(float(a.get("equity", 0)) for a in assets)
                api_estimated = max(0, api_equity - sum_eq)
                ledger_value = self.get_total_exposure()
                return {
                    "api_estimated_exposure": round(api_estimated, 2),
                    "ledger_exposure": round(ledger_value, 2),
                    "diff": round(api_estimated - ledger_value, 2),
                    "diff_pct": round(abs(api_estimated - ledger_value) / max(api_equity, 1) * 100, 2),
                    "match": abs(api_estimated - ledger_value) < max(api_equity * 0.02, 5),
                }
        except Exception as e:
            return {"error": str(e)}


# ============================================================
# 手动同步工具
# ============================================================

def sync_manual_position(symbol: str, direction: str, entry_price: float,
                         contracts: float, margin: float = None):
    """
    手动注册一笔账本中没有但交易所上存在的持仓。
    适用于：系统重启后账本丢失，但交易所上仍有持仓。
    
    Usage:
        python3 -c "from auto_trading.ledger import sync_manual_position; \
            sync_manual_position('SKHYNIXUSDT', 'short', 1011.39, 0.35, 4.56)"
    """
    if margin is None:
        margin = contracts * entry_price / 20  # 粗略估算
    ledger = get_ledger()
    ledger.record_open(symbol, direction, entry_price, contracts, margin,
                       order_id="manual_sync", tags=["synced"])
    print(f"✅ 已注册: {symbol} {direction} {contracts}张 @${entry_price} "
          f"仓位${margin*20:.1f} 保证金${margin}")

def sync_from_api():
    """检查 API 与账本保证金是否一致，给出操作建议"""
    from .executor import create_executor
    ex = create_executor(dry_run=False)
    if not ex:
        print("❌ 无法连接 API")
        return

    api_pv = ex.get_account_position_value()
    equity = ex.get_account_equity()
    ledger_pv = get_ledger().get_total_exposure()

    print(f"API 保证金: ${api_pv:,.2f}  (accountEquity - effEquity)")
    print(f"账本持仓: ${ledger_pv:,.2f}")
    print(f"权益: ${equity:,.2f}")

    if api_pv > 0 and ledger_pv == 0:
        print(f"\n⚠️ API 显示保证金 ${api_pv:,.2f}，但账本为空！")
        print("   守护引擎无法监控这些持仓。")
        print("   请手动注册持仓：")
        print(f"   python3 -c \"from auto_trading.ledger import sync_manual_position; "
              f"sync_manual_position('SYMBOL', 'long/short', ENTRY_PRICE, CONTRACTS, MARGIN)\"")
    elif abs(api_pv - ledger_pv) > max(api_pv, ledger_pv) * 0.1:
        print(f"\n⚠️ 偏差 {abs(api_pv-ledger_pv):.0f} > 10%，建议核对")
    else:
        print("✅ API 与账本一致")


# ============================================================
# 全局单例
# ============================================================

_ledger: Optional[PositionLedger] = None


def get_ledger() -> PositionLedger:
    global _ledger
    if _ledger is None:
        _ledger = PositionLedger()
    return _ledger
