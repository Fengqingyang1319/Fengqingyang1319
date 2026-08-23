"""
Nexus Fusion v2.0 - 三市场宏观分析模块
=========================================

从三市场 v4.1 (independent_3market_analysis.py) 移植的三市场打分体系：

  · 美股独立打分 (score_us_stocks)  -> S&P500 新高/纳指领涨/个股分化
  · 黄金独立打分 (score_gold)        -> 日涨幅/原油共振/估值/美元反向
  · 加密独立打分 (score_crypto)      -> BTC 回撤/FNG 情绪/稳定币流入

数据来源 (公开 API，无密钥)：
  · 新浪 hq.sinajs.cn (国内优先)     -> 美股指数/个股/大宗商品/DXY
  · Yahoo Finance Chart v8 (备)      -> 新浪空值补漏
  · Binance /api/v3/ticker/24hr      -> BTC/ETH/SOL 24h 行情
  · CoinGecko /simple/price (备)     -> Binance 失败补漏
  · Alternative.me /fng              -> 加密恐惧贪婪指数

当 DataLayer 可用时，加密数据走 DataLayer；否则回退到直接 urllib 调用。
所有抓取失败均 graceful 记录到 fetch_failures，不 crash。

打分契约：每个市场返回 (score_10, breakdown_dict, regime, conclusion)。
run_analysis() 返回完整 dict，含三市场分数 / regime / Top3 推荐 / 宏观综合分。
macro_to_signal_score() 将 10 分制映射到 Nexus 信号系统 [-2, +2]。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ─── 网络常量 (直接 fallback 调用时使用) ──────────────────────────────────
TIMEOUT = 12
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
_SSL_CTX = ssl._create_unverified_context()

# CoinGecko id -> Binance USDT base symbol
CRYPTO_MAP: dict[str, str] = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
}

# 美股指数名称
US_INDEX_NAMES = {
    "^GSPC": "S&P 500",
    "^IXIC": "NASDAQ",
    "^DJI": "DOW",
    "^RUT": "Russell 2000",
}

# 美股个股板块
US_STOCK_SECTORS = {
    "NVDA": "AI芯片", "TSLA": "EV/机器人", "META": "社交/AI", "AAPL": "消费电子",
    "GOOG": "搜索/AI", "AMZN": "电商/云", "MSFT": "软件/云", "AMD": "半导体",
    "AVGO": "半导体", "MU": "存储", "PLTR": "数据/AI", "COIN": "加密经纪",
}

# 默认扩展美股扫描池 (新浪 -> Yahoo 符号)
DEFAULT_EXTENDED_POOL: dict[str, str] = {
    "gb_goog": "GOOG", "gb_amzn": "AMZN", "gb_msft": "MSFT", "gb_nflx": "NFLX",
    "gb_avgo": "AVGO", "gb_amd": "AMD", "gb_mu": "MU", "gb_qcom": "QCOM",
    "gb_pltr": "PLTR", "gb_soxx": "SOXX", "gb_smci": "SMCI", "gb_baba": "BABA",
    "gb_jpm": "JPM", "gb_v": "V", "gb_ma": "MA", "gb_bac": "BAC",
    "gb_dis": "DIS", "gb_nke": "NKE", "gb_cost": "COST", "gb_wmt": "WMT",
    "gb_xom": "XOM", "gb_cvx": "CVX", "gb_unh": "UNH", "gb_lly": "LLY",
    "gb_abnb": "ABNB", "gb_coin": "COIN", "gb_hood": "HOOD", "gb_sofo": "SOFI",
    "gb_nvd": "NVD", "gb_tsm": "TSM", "gb_asml": "ASML", "gb_fngu": "FNGU",
}

# 新浪 -> 美股指数
SINA_INDEX_MAP = {"gb_inx": "^GSPC", "gb_ixic": "^IXIC", "gb_dji": "^DJI", "gb_rut": "^RUT"}
# 新浪 -> 美股个股 (核心4只)
SINA_STOCK_MAP = {"gb_nvda": "NVDA", "gb_tsla": "TSLA", "gb_meta": "META", "gb_aapl": "AAPL"}
# 新浪大宗商品
SINA_COMMODITY_CODES = ["hf_GC", "hf_XAU", "hf_CL", "DINIW"]


# ════════════════════════════════════════════════════════════════════════
# MacroAnalyzer 主类
# ════════════════════════════════════════════════════════════════════════

class MacroAnalyzer:
    """
    三市场宏观分析器
    ================

    从三市场 v4.1 移植的独立打分体系，融合 Nexus 信号系统映射。

    用法：
        analyzer = MacroAnalyzer(data_layer=dl)  # data_layer 可选
        result = analyzer.run_analysis()
        signal_score = analyzer.macro_to_signal_score(result["summary"]["score_crypto_10"])
    """

    # ─── macro_to_signal 分段锚点 (10分制 → -2~+2) ─────────────────────
    # 对齐 macro_config.yaml: bull 7.0 / bull_lean 5.5 / sideways 3.5
    # 锚点 (macro_score_10, signal_score)：
    _SIGNAL_ANCHORS = [
        (0.0, -2.0),   # 极空
        (2.0, -1.5),
        (3.5, -1.0),   # bear-lean 下界
        (4.5, -0.5),
        (5.0, 0.0),    # 中性
        (5.5, 0.5),    # bull-lean 下界
        (7.0, 1.0),    # bull 下界
        (8.5, 1.5),
        (10.0, 2.0),   # 极多
    ]

    def __init__(self, data_layer: Optional[Any] = None, config: Optional[dict] = None):
        """
        Args:
            data_layer: 可选的 DataLayer 实例。提供时加密数据走 DataLayer；
                        否则回退到直接 urllib 调用。
            config: 可选配置字典 (覆盖默认符号/扫描池)。
        """
        self.data_layer = data_layer
        self.config = config or {}
        self.fetch_failures: list[dict] = []
        self._data_sources: list[dict] = []

        # 可配置的扩展扫描池
        self.extended_pool: dict[str, str] = self.config.get("extended_pool", DEFAULT_EXTENDED_POOL)
        # BTC ATH 估值 (用于回撤计算)
        self.btc_ath_estimate: float = self.config.get("btc_ath_estimate", 126000.0)

    # ════════════════════════════════════════════════════════════════════
    # FNG 分层 (从原版移植)
    # ════════════════════════════════════════════════════════════════════

    @staticmethod
    def _fng_band(v: Optional[int]) -> tuple[str, float]:
        """
        FNG 恐惧贪婪指数分层。

        分值映射：
          extreme fear (<=25)    -> 1.5  (极度恐惧=反向做多机会)
          fear (26-45)           -> 1.2
          neutral (46-55)        -> 0.8
          greed (56-75)          -> 0.4
          extreme greed (76-100) -> -0.2 (极度贪婪=减仓信号)
        """
        if v is None:
            return "Unknown", 0.0
        if v <= 25:
            return "Extreme Fear", 1.5
        if v <= 45:
            return "Fear", 1.2
        if v <= 55:
            return "Neutral", 0.8
        if v <= 75:
            return "Greed", 0.4
        return "Extreme Greed", -0.2

    # ════════════════════════════════════════════════════════════════════
    # 三市场打分引擎 (从原版忠实移植)
    # ════════════════════════════════════════════════════════════════════

    def score_us_stocks(self, indices: dict, stocks: dict) -> tuple[float, dict, str, str]:
        """
        美股独立打分。

        Args:
            indices: {yahoo_symbol: {price, change_pct, high_52w, low_52w, ...}}
            stocks: {symbol: {price, change_pct, high_52w, low_52w, ...}}

        Returns:
            (score_10, breakdown_dict, regime, conclusion)
        """
        bd: dict[str, float] = {
            "macro_base": 0.0, "technical": 0.0, "momentum": 0.0,
            "breadth": 0.0, "event_risk": 0.0, "differentiation": 0.0,
        }

        # 技术面：S&P500 相对52周高的位置 (新高=最强信号)
        sp = indices.get("^GSPC", {})
        if sp.get("price") and sp.get("high_52w"):
            ratio = sp["price"] / sp["high_52w"]
            if ratio >= 0.995:
                bd["technical"] = 2.0  # 历史新高
            elif ratio >= 0.97:
                bd["technical"] = 1.6
            elif ratio >= 0.92:
                bd["technical"] = 1.2
            elif ratio >= 0.85:
                bd["technical"] = 0.7
            else:
                bd["technical"] = 0.2

        # 动量：四大指数涨跌扩散
        changes = [i.get("change_pct") for i in indices.values()
                   if isinstance(i, dict) and i.get("change_pct") is not None]
        if changes:
            pos = sum(1 for c in changes if c > 0)
            avg = sum(changes) / len(changes)
            if pos == len(changes) and avg >= 0.3:
                bd["momentum"] = 1.5
            elif pos >= len(changes) * 0.6 and avg >= 0.1:
                bd["momentum"] = 1.1
            elif pos >= 1:
                bd["momentum"] = 0.6
            else:
                bd["momentum"] = -0.3

        # 广度：NASDAQ领涨优于DOW = 成长风格=降息利好
        nq = indices.get("^IXIC", {}).get("change_pct")
        dow = indices.get("^DJI", {}).get("change_pct")
        if nq is not None and dow is not None:
            if nq - dow >= 0.6:
                bd["breadth"] = 1.3
            elif nq - dow >= 0.2:
                bd["breadth"] = 0.9
            elif nq >= 0 and dow >= 0:
                bd["breadth"] = 0.5
            else:
                bd["breadth"] = -0.2

        # 个股分化：TSLA/META/NVDA 若显著弱于大盘=扣分项
        sp_chg = indices.get("^GSPC", {}).get("change_pct", 0) or 0
        weak_count = 0
        for s in ["TSLA", "META", "NVDA"]:
            sc = stocks.get(s, {}).get("change_pct")
            if sc is not None and sc < sp_chg - 1.5:
                weak_count += 1
        bd["differentiation"] = max(-0.6, -0.3 * weak_count)

        # 宏观基础 (降息催化默认 +1.5，CPI前 -0.3 预留不确定)
        bd["macro_base"] = 1.7
        bd["event_risk"] = -0.2

        total = round(max(0.0, min(10.0, sum(bd.values()))), 2)

        # 结论 / regime
        if total >= 7.5:
            regime = "BULL"
            conclusion = "结构性牛市 · 降息催化 · 新高确认 = 胜率最高"
        elif total >= 5.5:
            regime = "BULL-LEAN"
            conclusion = "偏多震荡 · 轻仓顺势"
        elif total >= 3.5:
            regime = "SIDEWAYS"
            conclusion = "中性震荡 · 等方向"
        else:
            regime = "BEAR-LEAN"
            conclusion = "偏弱防御 · 观望"

        return total, bd, regime, conclusion

    def score_gold(self, xau: dict, wti: dict, dxy: dict) -> tuple[float, dict, str, str]:
        """
        黄金独立打分。

        Args:
            xau: {price, change_pct, ...} 黄金现货或期货
            wti: {price, change_pct, ...} WTI 原油
            dxy: {price, change_pct, ...} 美元指数

        Returns:
            (score_10, breakdown_dict, regime, conclusion)
        """
        bd: dict[str, float] = {
            "macro": 0.0, "technical": 0.0, "momentum": 0.0,
            "valuation": 0.0, "event_risk": 0.0, "cb_support": 0.0,
        }
        # 技术面：日涨跌幅
        xc = xau.get("change_pct")
        if xc is not None:
            if xc >= 1.5:
                bd["technical"] = 1.5
            elif xc >= 0.5:
                bd["technical"] = 1.1
            elif xc >= -0.5:
                bd["technical"] = 0.7
            elif xc >= -1.5:
                bd["technical"] = 0.2
            else:
                bd["technical"] = -0.4
        # 动量：原油+黄金同涨=通胀预期上升=黄金继续
        wc = wti.get("change_pct") if wti else None
        if xc is not None and wc is not None:
            if xc > 0 and wc > 0:
                bd["momentum"] = 1.2
            elif xc > 0 or wc > 0:
                bd["momentum"] = 0.6
            else:
                bd["momentum"] = -0.3
        # 估值：黄金已涨太多 → 高位扣分
        xp = xau.get("price")
        if xp:
            if xp >= 4300:
                bd["valuation"] = -1.0
            elif xp >= 3800:
                bd["valuation"] = -0.5
            elif xp >= 3200:
                bd["valuation"] = 0.0
            else:
                bd["valuation"] = 0.3
        # 美元反向：DXY 跌 = 黄金涨
        dc = dxy.get("change_pct") if dxy else None
        if dc is not None and dc < -0.2:
            bd["macro"] += 0.3
        # 宏观降息 + 地缘未解决
        bd["macro"] += 1.7
        bd["event_risk"] = 1.0
        # 央行购金长期支撑
        bd["cb_support"] = 0.5

        total = round(max(0.0, min(10.0, sum(bd.values()))), 2)

        if total >= 7.0:
            regime = "BULL"
            conclusion = "趋势多头 · 降息+美元弱双引擎（需回踩确认入场，避免追高）"
        elif total >= 5.0:
            regime = "BULL-LEAN"
            conclusion = "偏多震荡 · 小仓位波段"
        elif total >= 3.0:
            regime = "SIDEWAYS"
            conclusion = "中性 · 等信号"
        else:
            regime = "BEAR-LEAN"
            conclusion = "偏弱 · 观望"
        return total, bd, regime, conclusion

    def score_crypto(self, coins: dict, fng: dict,
                     stable_mcap: Optional[float],
                     stable_pct: Optional[float]) -> tuple[float, dict, str, str]:
        """
        加密独立打分。

        Args:
            coins: {BTC/ETH/SOL: {price, change_24h_pct, drawdown_from_ath_pct, ...}}
            fng: {value, classification, ...}
            stable_mcap: 稳定币总市值 (None 表示未抓取)
            stable_pct: 稳定币市值变化百分比

        Returns:
            (score_10, breakdown_dict, regime, conclusion)
        """
        bd: dict[str, float] = {
            "macro": 0.0, "technical": 0.0, "sentiment": 0.0,
            "funds_etf": 0.0, "event": 0.0, "volatility": 0.0, "drawdown_risk": 0.0,
        }

        btc = coins.get("BTC", {})
        # 技术面：BTC 从高点回撤深度
        dd = btc.get("drawdown_from_ath_pct")
        if dd is not None:
            if dd <= -40:
                bd["technical"] = -0.3
            elif dd <= -30:
                bd["technical"] = -0.5  # 深熊
            elif dd <= -20:
                bd["technical"] = 0.7
            elif dd <= -10:
                bd["technical"] = 1.1
            else:
                bd["technical"] = 1.3
        # 情绪 (FNG)
        fv = fng.get("value")
        _, sent = self._fng_band(fv)
        bd["sentiment"] = sent
        # 稳定币 (资金入场前置信号)
        if stable_pct is not None and stable_mcap is not None:
            if stable_pct >= 0.05:
                bd["funds_etf"] = 0.9
            elif stable_pct >= 0.01:
                bd["funds_etf"] = 0.6
            elif stable_pct > -0.01:
                bd["funds_etf"] = 0.3
            else:
                bd["funds_etf"] = -0.2
        else:
            bd["funds_etf"] = 0.5  # ETF 持续流入作为中性偏多
        # SOL 弹性代表局部热点
        sol = coins.get("SOL", {}).get("change_24h_pct")
        if sol is not None and sol >= 2:
            bd["volatility"] = 0.3
        elif sol is not None and sol <= -3:
            bd["volatility"] = -0.3
        # 宏观 (降息利好但力度弱于股/金)
        bd["macro"] = 1.5
        bd["event"] = -0.5
        # 回撤风险
        if dd is not None and dd <= -45:
            bd["drawdown_risk"] = -1.3
        elif dd is not None and dd <= -30:
            bd["drawdown_risk"] = -0.6
        else:
            bd["drawdown_risk"] = 0.0

        total = round(max(0.0, min(10.0, sum(bd.values()))), 2)

        if total >= 6.5:
            regime = "BULL-LEAN"
            conclusion = "情绪修复 · 右侧可跟随"
        elif total >= 4.5:
            regime = "SIDEWAYS-BUILDING"
            conclusion = "震荡筑底 · 左侧分批建仓"
        elif total >= 3.0:
            regime = "SIDEWAYS"
            conclusion = "中性震荡 · 观望为主"
        else:
            regime = "BEAR"
            conclusion = "弱势 · 继续减仓观望"
        return total, bd, regime, conclusion

    # ════════════════════════════════════════════════════════════════════
    # Top3 推荐生成 (entry/SL/TP 点位计算)
    # ════════════════════════════════════════════════════════════════════

    def _calc_us_stock_levels(self, stocks: dict, symbol: str = "NVDA") -> dict:
        """
        美股确定点位：基于实时价 + 1h 周期K线 (20根≈1交易日) 算 MA20；
        取不到则按百分比推算。
        """
        out = {"current_price": None, "entry_low": None, "entry_high": None,
               "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
        cur = (stocks.get(symbol) or {}).get("price") if isinstance(stocks, dict) else None
        out["current_price"] = cur
        ma10 = None
        closes_10: list[float] = []
        try:
            yd = self._yahoo_chart_sync(symbol, range_str="5d", interval="1h", with_closes=True)
            if yd and isinstance(yd.get("_closes_15d"), list):
                closes_10 = [c for c in yd["_closes_15d"][-20:] if isinstance(c, (int, float))]
            if len(closes_10) >= 10:
                ma10 = sum(closes_10) / len(closes_10)
        except Exception:
            ma10 = None
        if cur and cur > 0:
            if ma10 and ma10 > 0:
                low = round(ma10 * 0.99, 2)
                high = round(min(ma10 * 1.02, cur * 0.995), 2)
                if high >= cur * 0.99:
                    low = round(cur * 0.94, 2)
                    high = round(cur * 0.97, 2)
            else:
                low = round(cur * 0.94, 2)
                high = round(cur * 0.97, 2)
            out["entry_low"] = low
            out["entry_high"] = high
            # 止损：近 5 日低点 (若有) or entry_low 再下 3%
            low12 = None
            try:
                if len(closes_10) >= 12:
                    low12 = min(closes_10[-12:])
            except Exception:
                low12 = None
            if low12 and low12 > 0:
                out["sl_price"] = round(low12 * 0.995, 2)
            else:
                out["sl_price"] = round(low * 0.97, 2)
            # 三档止盈：基于入场中位价按 RR=3/5/7
            mid = (low + high) / 2
            stop_loss = mid - out["sl_price"]
            if stop_loss > 0:
                out["tp1"] = round(mid + stop_loss * 3.0, 2)
                out["tp2"] = round(mid + stop_loss * 5.0, 2)
                out["tp3"] = round(mid + stop_loss * 7.0, 2)
            else:
                out["tp1"] = round(mid * 1.12, 2)
                out["tp2"] = round(mid * 1.22, 2)
                out["tp3"] = round(mid * 1.35, 2)
        return out

    def _scan_best_us_stock(self, all_stocks: dict) -> tuple[str, float, dict]:
        """从股票池中扫描最佳做多标的。返回 (symbol, score, levels_dict)。"""
        best_sym = "NVDA"
        best_score = -1.0
        for sym, info in all_stocks.items():
            if not isinstance(info, dict):
                continue
            cur = info.get("price")
            if not cur or cur <= 0:
                continue
            score = 0.0
            try:
                yd = self._yahoo_chart_sync(sym, range_str="2d", interval="1h", with_closes=True)
                if yd and isinstance(yd.get("_closes_15d"), list):
                    closes = [c for c in yd["_closes_15d"][-24:] if isinstance(c, (int, float))]
                    if len(closes) >= 6:
                        mom5 = (closes[-1] - closes[-5]) / closes[-5] * 100 if closes[-5] > 0 else 0
                        if mom5 > 2.0:
                            score += 3.0
                        elif mom5 > 1.0:
                            score += 2.0
                        elif mom5 > 0.3:
                            score += 1.0
                        elif mom5 < -1.0:
                            score -= 1.0
                        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else cur
                        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else cur
                        if ma5 > ma20:
                            score += 2.0
                        if len(closes) >= 24:
                            recent_low = min(closes[-12:])
                            prev_low = min(closes[-24:-12])
                            if recent_low > prev_low:
                                score += 1.5
                        if ma20 > 0:
                            dev = abs(cur - ma20) / ma20 * 100
                            if dev <= 2.0:
                                score += 1.5
            except Exception:
                score += 0.5
            chg = info.get("change_pct")
            if chg and chg > 1.0:
                score += 1.0
            elif chg and chg > 0:
                score += 0.5
            if score > best_score:
                best_score = score
                best_sym = sym
        best_levels = self._calc_us_stock_levels({best_sym: all_stocks.get(best_sym, {})}, best_sym)
        return best_sym, best_score, best_levels

    def _calc_xau_levels(self, xau: dict) -> dict:
        """黄金确定点位：基于 XAU 现货/期货价格。"""
        out = {"current_price": None, "entry_low": None, "entry_high": None,
               "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
        spot = (xau.get("xauusd_spot") or {}).get("price") if isinstance(xau, dict) else None
        fut = (xau.get("comex_gc_futures") or {}).get("price") if isinstance(xau, dict) else None
        cur = spot or fut
        out["current_price"] = cur
        if cur and cur > 0:
            out["entry_low"] = round(cur * 0.978, 2)
            out["entry_high"] = round(cur * 0.990, 2)
            out["sl_price"] = round(out["entry_low"] * 0.965, 2)
            mid = (out["entry_low"] + out["entry_high"]) / 2
            stop_loss = mid - out["sl_price"]
            if stop_loss > 0:
                out["tp1"] = round(mid + stop_loss * 3.0, 2)
                out["tp2"] = round(mid + stop_loss * 5.0, 2)
                out["tp3"] = round(mid + stop_loss * 7.0, 2)
            else:
                out["tp1"] = round(mid * 1.07, 2)
                out["tp2"] = round(mid * 1.12, 2)
                out["tp3"] = round(mid * 1.18, 2)
        return out

    def _calc_btc_levels(self, coins: dict) -> dict:
        """BTC 确定点位：基于 Binance/CoinGecko 实时价。"""
        out = {"current_price": None, "entry_low": None, "entry_high": None,
               "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
        btc = (coins.get("BTC") or {}) if isinstance(coins, dict) else {}
        cur = btc.get("price") or btc.get("price_usd")
        out["current_price"] = cur
        if cur and cur > 0:
            out["entry_low"] = round(cur * 0.953, 2)
            out["entry_high"] = round(cur * 0.984, 2)
            out["sl_price"] = round(out["entry_low"] * 0.960, 2)
            mid = (out["entry_low"] + out["entry_high"]) / 2
            stop_loss = mid - out["sl_price"]
            if stop_loss > 0:
                out["tp1"] = round(mid + stop_loss * 3.0, 2)
                out["tp2"] = round(mid + stop_loss * 5.0, 2)
                out["tp3"] = round(mid + stop_loss * 7.0, 2)
            else:
                out["tp1"] = round(mid * 1.12, 2)
                out["tp2"] = round(mid * 1.22, 2)
                out["tp3"] = round(mid * 1.35, 2)
        return out

    @staticmethod
    def _fmt_price(v: Any, decimals: int = 2) -> str:
        """价格格式化：空 = --。"""
        try:
            if v is None:
                return "--"
            f = float(v)
            return f"${f:,.{decimals}f}"
        except (TypeError, ValueError):
            return "--"

    @staticmethod
    def _fmt_range(lo: Any, hi: Any, decimals: int = 2) -> str:
        """区间格式化：$低~$高；若相等则单值。"""
        try:
            if lo is None or hi is None:
                return "--"
            l = float(lo)
            h = float(hi)
            if abs(l - h) < 0.01 * 10 ** (0 - decimals):
                return f"${l:,.{decimals}f}"
            return f"${l:,.{decimals}f} ~ ${h:,.{decimals}f}"
        except (TypeError, ValueError):
            return "--"

    def build_top3(self, us_score: float, us_bd: dict, us_regime: str,
                   gold_score: float, gold_bd: dict, gold_regime: str,
                   crypto_score: float, crypto_bd: dict, crypto_regime: str,
                   indices: dict, stocks: dict, xau: dict, coins: dict) -> list[dict]:
        """生成 Top3 推荐 (含 entry/SL/TP 确定点位)。"""
        # 扫描最佳美股做多标的
        best_us_sym, best_us_score, best_us_lv = self._scan_best_us_stock(stocks)
        nvda_lv = best_us_lv if best_us_lv else self._calc_us_stock_levels(stocks)
        xau_lv = self._calc_xau_levels(xau if isinstance(xau, dict) else {
            "xauusd_spot": xau, "comex_gc_futures": xau,
        })
        btc_lv = self._calc_btc_levels(coins)

        def _lv_map(mkt: str) -> dict:
            if mkt == "us_stocks":
                return nvda_lv
            if mkt == "gold":
                return xau_lv
            return btc_lv

        def _build_row(mkt: str, sym: str, display: str, direction: str, rr: float,
                       weight: float, risk: str, reason_text: str, entry_txt: str,
                       sl_txt: str, tp_txt: str, score: float, regime: str) -> dict:
            lv = _lv_map(mkt)
            return {
                "market": mkt, "symbol": sym, "display": display, "direction": direction,
                "score": score, "regime": regime,
                # 确定点位数值字段
                "current_price": lv.get("current_price"),
                "entry_price_low": lv.get("entry_low"),
                "entry_price_high": lv.get("entry_high"),
                "sl_price": lv.get("sl_price"),
                "tp1_price": lv.get("tp1"),
                "tp2_price": lv.get("tp2"),
                "tp3_price": lv.get("tp3"),
                # 格式化字符串
                "entry_range_display": self._fmt_range(lv.get("entry_low"), lv.get("entry_high")),
                "sl_display": self._fmt_price(lv.get("sl_price")),
                "tp1_display": self._fmt_price(lv.get("tp1")),
                "tp2_display": self._fmt_price(lv.get("tp2")),
                "tp3_display": self._fmt_price(lv.get("tp3")),
                # 文字说明
                "entry_notes": f"{entry_txt} → 区间:{self._fmt_range(lv.get('entry_low'), lv.get('entry_high'))}",
                "sl_notes": f"{sl_txt} → 止损价:{self._fmt_price(lv.get('sl_price'))}",
                "tp_notes": (f"{tp_txt} → 止盈1:{self._fmt_price(lv.get('tp1'))}  "
                             f"止盈2:{self._fmt_price(lv.get('tp2'))}  "
                             f"止盈3:{self._fmt_price(lv.get('tp3'))}"),
                "rr": rr, "weight": weight, "risk": risk,
                "reason": reason_text,
            }

        rows = [
            _build_row(
                mkt="us_stocks", sym=best_us_sym, display=f"{best_us_sym}(扫描最优)", direction="LONG",
                rr=4.0, weight=0.50, risk="中低",
                reason_text="AI芯片+降息久期双利好，纳指领涨+S&P历史新高=强β环境",
                entry_txt="回踩10日均线 / S&P500新高后回踩确认；不回踩直接上破则追1/3仓",
                sl_txt="跌破近5日低点",
                tp_txt="前高+5% 起 / 金字塔分批止盈 3:1 → 5:1 → 7:1",
                score=us_score, regime=us_regime,
            ),
            _build_row(
                mkt="gold", sym="XAU/USD", display="XAUUSD现货", direction="LONG",
                rr=3.5, weight=0.30, risk="中",
                reason_text="降息+美元弱双引擎，地缘未完全解决保留避险溢价",
                entry_txt="回踩5日EMA区间再进，不追实时价",
                sl_txt="跌破 +2.33% 大阳线实体底",
                tp_txt="前高密集区（分 3/5/7 RR 三档止盈）",
                score=gold_score, regime=gold_regime,
            ),
            _build_row(
                mkt="crypto", sym="BTC", display="BTC/USDT", direction="LONG",
                rr=3.0, weight=0.20, risk="中高",
                reason_text="腰斩-48%+FNG恐惧+ETF持续流入 = 3-6个月左侧高胜率",
                entry_txt="分3批左侧定投式建仓，不要一把梭",
                sl_txt="跌破近期支撑位",
                tp_txt="腰斩修复第一目标（分 3/5/7 RR 三档止盈）",
                score=crypto_score, regime=crypto_regime,
            ),
        ]
        rows.sort(key=lambda r: r["score"], reverse=True)
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        keys_order = ["rank", "market", "symbol", "display", "direction", "score", "regime",
                      "current_price", "entry_price_low", "entry_price_high",
                      "sl_price", "tp1_price", "tp2_price", "tp3_price",
                      "entry_range_display", "sl_display", "tp1_display", "tp2_display", "tp3_display",
                      "entry_notes", "sl_notes", "tp_notes",
                      "rr", "weight", "risk", "reason"]
        return [{k: r[k] for k in keys_order} for r in rows]

    # ════════════════════════════════════════════════════════════════════
    # macro_to_signal_score: 10分制 → Nexus 信号 [-2, +2]
    # ════════════════════════════════════════════════════════════════════

    def macro_to_signal_score(self, macro_score_10: float) -> float:
        """
        将三市场 10 分制宏观分数映射到 Nexus 信号评分系统 [-2, +2]。

        对齐 macro_config.yaml 阈值：
          >=7.0  (BULL)      → +2 区间
          >=5.5  (BULL-LEAN) → +1 区间
          >=3.5  (SIDEWAYS)  → 0 区间
          <3.5   (BEAR-LEAN) → -1 ~ -2 区间

        使用分段线性插值，确保连续平滑：
          (0, -2), (2, -1.5), (3.5, -1), (4.5, -0.5),
          (5, 0), (5.5, 0.5), (7, 1), (8.5, 1.5), (10, 2)

        与 Nexus SentimentResult.score (-2/1/2) 语义一致：
          +2 = 情绪好 (允许山寨+突破)
          +1 = 情绪中性 (谨慎交易)
           0 = 中性
          -1 = 偏弱
          -2 = 情绪差 (禁止突破/山寨)

        Args:
            macro_score_10: 0~10 三市场宏观分数

        Returns:
            -2.0 ~ +2.0 信号分
        """
        try:
            x = float(macro_score_10)
        except (TypeError, ValueError):
            return 0.0

        # 限幅
        if x <= self._SIGNAL_ANCHORS[0][0]:
            return self._SIGNAL_ANCHORS[0][1]
        if x >= self._SIGNAL_ANCHORS[-1][0]:
            return self._SIGNAL_ANCHORS[-1][1]

        # 分段线性插值
        for i in range(len(self._SIGNAL_ANCHORS) - 1):
            x0, y0 = self._SIGNAL_ANCHORS[i]
            x1, y1 = self._SIGNAL_ANCHORS[i + 1]
            if x0 <= x <= x1:
                if x1 == x0:
                    return y0
                t = (x - x0) / (x1 - x0)
                return round(y0 + t * (y1 - y0), 3)
        return 0.0

    # ════════════════════════════════════════════════════════════════════
    # 直接 urllib 数据抓取 (无 DataLayer 时的 fallback)
    # ════════════════════════════════════════════════════════════════════

    def _record_failure(self, url: str, reason: str) -> None:
        entry = {"url": url[:120], "reason": reason[:120]}
        self.fetch_failures.append(entry)
        if len(self.fetch_failures) > 200:
            self.fetch_failures = self.fetch_failures[-200:]

    def _http_get_json(self, url: str, headers_extra: Optional[dict] = None) -> Any:
        """同步 GET JSON，异常返回 None 并记录 failure。"""
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers_extra:
            headers.update(headers_extra)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8", "ignore"))
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            self._record_failure(url, f"network/{type(e).__name__}: {str(e)[:80]}")
            return None
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as e:
            self._record_failure(url, f"parse/{type(e).__name__}: {str(e)[:80]}")
            return None
        except Exception as e:  # pragma: no cover
            self._record_failure(url, f"other/{type(e).__name__}: {str(e)[:80]}")
            return None

    def _http_get_text(self, url: str, headers_extra: Optional[dict] = None,
                       encoding: str = "utf-8") -> Optional[str]:
        """同步 GET 原始文本，异常返回 None 并记录 failure。"""
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if headers_extra:
            headers.update(headers_extra)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
                raw = resp.read()
                return raw.decode(encoding, errors="ignore")
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            self._record_failure(url, f"network/{type(e).__name__}: {str(e)[:80]}")
            return None
        except Exception as e:  # pragma: no cover
            self._record_failure(url, f"other/{type(e).__name__}: {str(e)[:80]}")
            return None

    def _yahoo_chart_sync(self, symbol: str, range_str: str = "5d",
                          interval: str = "1d", with_closes: bool = False) -> Optional[dict]:
        """Yahoo Finance Chart v8 同步抓取 (fallback)。"""
        safe_sym = urllib.parse.quote(symbol)
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{safe_sym}"
               f"?range={urllib.parse.quote(range_str)}&interval={urllib.parse.quote(interval)}")
        d = self._http_get_json(url, headers_extra={
            "Referer": "https://finance.yahoo.com/",
            "Accept-Language": "en-US,en;q=0.9",
        })
        if not d:
            return None
        try:
            result = d["chart"]["result"][0]
            meta = result["meta"]
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            high52 = meta.get("fiftyTwoWeekHigh")
            low52 = meta.get("fiftyTwoWeekLow")
            if price is None:
                return None
            change_pct = None
            if prev and prev > 0:
                change_pct = round((price - prev) / prev * 100, 2)
            out = {
                "price": round(float(price), 2),
                "prev_close": round(float(prev), 2) if prev else None,
                "change_pct": change_pct,
                "high_52w": round(float(high52), 2) if high52 else None,
                "low_52w": round(float(low52), 2) if low52 else None,
                "source": "yahoo",
            }
            if with_closes:
                try:
                    quotes = (result.get("indicators") or {}).get("quote") or []
                    if quotes:
                        closes_raw = quotes[0].get("close") or []
                        closes = [round(float(c), 2) for c in closes_raw
                                  if isinstance(c, (int, float))]
                        out["_closes_15d"] = closes[-20:]
                except Exception:
                    out["_closes_15d"] = []
            return out
        except (KeyError, IndexError, TypeError, ValueError):
            self._record_failure(f"yahoo:{symbol}", "structure_mismatch")
            return None

    def _sina_batch_quote_sync(self, codes: list[str]) -> dict[str, dict]:
        """批量新浪行情同步抓取 (fallback)。"""
        import re as _re
        if not codes:
            return {}
        url = "https://hq.sinajs.cn/list=" + ",".join(codes)
        raw_text = self._http_get_text(url, headers_extra={
            "Referer": "https://finance.sina.com.cn/",
        }, encoding="gbk")
        if not raw_text:
            return {}

        out: dict[str, dict] = {}
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            m = _re.match(r'var hq_str_([^=]+)="(.*)";?\s*$', line)
            if not m:
                continue
            code, payload = m.group(1), m.group(2)
            if not payload:
                out[code] = {}
                continue
            fields = payload.split(",")
            if code.startswith("gb_"):
                out[code] = self._sina_gb_parse(fields)
            elif code.startswith("hf_"):
                out[code] = self._sina_hf_parse(fields)
            elif code == "DINIW":
                out[code] = self._sina_diniw_parse(fields)
            else:
                out[code] = {"_raw_fields": fields}
        return out

    @staticmethod
    def _sina_gb_parse(fields: list[str]) -> dict:
        if not fields or len(fields) < 10:
            return {}
        try:
            price = float(fields[1]) if fields[1] else None
            chg_pct = float(fields[2]) if fields[2] else None
            prev = float(fields[5]) if len(fields) > 5 and fields[5] else None
            high52 = float(fields[8]) if len(fields) > 8 and fields[8] else None
            low52 = float(fields[9]) if len(fields) > 9 and fields[9] else None
            if price is None:
                return {}
            if chg_pct is None and prev and prev > 0:
                chg_pct = round((price - prev) / prev * 100, 2)
            return {
                "price": round(price, 2),
                "prev_close": round(prev, 2) if prev else None,
                "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
                "high_52w": round(high52, 2) if high52 else None,
                "low_52w": round(low52, 2) if low52 else None,
                "source": "sina_gb",
            }
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _sina_hf_parse(fields: list[str]) -> dict:
        if not fields or len(fields) < 6:
            return {}
        try:
            price = float(fields[0]) if fields[0] else None
            prev = float(fields[3]) if len(fields) > 3 and fields[3] else None
            lo = float(fields[5]) if len(fields) > 5 and fields[5] else None
            hi = float(fields[7]) if len(fields) > 7 and fields[7] else None
            if price is None:
                return {}
            change_pct = None
            if prev and prev > 0:
                change_pct = round((price - prev) / prev * 100, 2)
            return {
                "price": round(price, 2),
                "prev_close": round(prev, 2) if prev else None,
                "change_pct": change_pct,
                "high_52w": None,
                "low_52w": None,
                "session_high": round(hi, 2) if hi else None,
                "session_low": round(lo, 2) if lo else None,
                "source": "sina_hf",
            }
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _sina_diniw_parse(fields: list[str]) -> dict:
        if len(fields) < 9:
            return {}
        try:
            price = float(fields[8]) if fields[8] else None
            prev = float(fields[3]) if fields[3] else None
            hi = float(fields[6]) if len(fields) > 6 and fields[6] else None
            lo = float(fields[7]) if len(fields) > 7 and fields[7] else None
            change_pct = round((price - prev) / prev * 100, 2) if price and prev and prev > 0 else None
            return {
                "price": round(price, 4) if price is not None else None,
                "prev_close": round(prev, 4) if prev else None,
                "change_pct": change_pct,
                "high_52w": None,
                "low_52w": None,
                "session_high": round(hi, 4) if hi else None,
                "session_low": round(lo, 4) if lo else None,
                "source": "sina_DINIW",
            }
        except (TypeError, ValueError):
            return {}

    def _coingecko_price_sync(self, ids: list[str]) -> dict[str, dict]:
        """CoinGecko 简单价格同步抓取 (fallback)。"""
        if not ids:
            return {}
        url = ("https://api.coingecko.com/api/v3/simple/price?ids=" + ",".join(ids)
               + "&vs_currencies=usd&include_24hr_change=true")
        d = self._http_get_json(url)
        out: dict[str, dict] = {}
        if not d:
            return out
        for cid in ids:
            row = d.get(cid) or {}
            out[cid] = {
                "price_usd": round(float(row.get("usd", 0)), 2) if row.get("usd") else None,
                "change_24h_pct": (round(float(row.get("usd_24h_change", 0)), 2)
                                   if row.get("usd_24h_change") is not None else None),
                "source": "coingecko",
            }
        return out

    def _binance_24hr_sync(self, cg_ids: list[str]) -> dict[str, dict]:
        """Binance 公共 24hr Ticker 同步抓取 (fallback)。"""
        syms = [CRYPTO_MAP[c] + "USDT" for c in cg_ids if c in CRYPTO_MAP]
        if not syms:
            return {}
        qs = urllib.parse.quote('["' + '","'.join(syms) + '"]')
        url = f"https://api.binance.com/api/v3/ticker/24hr?symbols={qs}"
        rows = self._http_get_json(url, headers_extra={"Accept-Language": "en-US,en;q=0.9"})
        out: dict[str, dict] = {}
        if not isinstance(rows, list):
            return out
        for r in rows:
            try:
                sym = r["symbol"].removesuffix("USDT").lower()
                cid = None
                for k, v in CRYPTO_MAP.items():
                    if v.lower() == sym:
                        cid = k
                        break
                if not cid:
                    continue
                price = float(r["lastPrice"]) if r.get("lastPrice") else None
                change = (float(r["priceChangePercent"])
                          if r.get("priceChangePercent") is not None else None)
                high = float(r["highPrice"]) if r.get("highPrice") else None
                low = float(r["lowPrice"]) if r.get("lowPrice") else None
                out[cid] = {
                    "price_usd": round(price, 2) if price is not None else None,
                    "change_24h_pct": round(change, 2) if change is not None else None,
                    "high_24h": round(high, 2) if high is not None else None,
                    "low_24h": round(low, 2) if low is not None else None,
                    "source": "binance",
                }
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _crypto_market_data_sync(self, cg_ids: list[str]) -> dict[str, dict]:
        """加密行情：Binance 主，CoinGecko 补漏 (fallback 同步)。"""
        primary = self._binance_24hr_sync(cg_ids)
        missing = [c for c in cg_ids if not primary.get(c) or primary[c].get("price_usd") is None]
        if missing:
            backup = self._coingecko_price_sync(missing)
            for c in missing:
                if backup.get(c) and backup[c].get("price_usd") is not None:
                    primary[c] = backup[c]
                elif c not in primary:
                    primary[c] = {"price_usd": None, "change_24h_pct": None, "source": "all_failed"}
        return primary

    def _crypto_fng_sync(self) -> dict:
        """Alternative.me FNG 同步抓取 (fallback)。"""
        d = self._http_get_json("https://api.alternative.me/fng/?limit=1")
        if not d:
            return {"value": None, "classification": None,
                    "source_note": "FNG fetch failed (marked null)"}
        try:
            row = d["data"][0]
            return {
                "value": int(row["value"]) if row.get("value") else None,
                "classification": row.get("value_classification"),
                "timestamp_epoch": row.get("timestamp"),
                "source": "alternative.me",
            }
        except (KeyError, IndexError, TypeError, ValueError):
            self._record_failure("alternative.me/fng", "structure_mismatch")
            return {"value": None, "classification": None}

    # ════════════════════════════════════════════════════════════════════
    # 主分析流程
    # ════════════════════════════════════════════════════════════════════

    def run_analysis(self) -> dict:
        """
        执行三市场宏观分析主流程。

        流程：
          1. 抓取美股指数 + 个股 (新浪主 + Yahoo 备)
          2. 抓取黄金/原油/DXY (新浪 + Yahoo 备)
          3. 抓取加密 (DataLayer 或 Binance/CoinGecko + FNG)
          4. 三市场独立打分
          5. Top3 推荐生成 (entry/SL/TP)
          6. 宏观综合分 (归一 [-1, +1])

        Returns:
            完整分析结果 dict，含 markets / summary / top_recommendations_ranked /
            macro / fetch_failures / data_sources_used。
        """
        self.fetch_failures = []
        self._data_sources = []
        logger.info("═══ 三市场宏观分析启动 ═══")

        # ── 1. 美股 ──
        indices, stocks = self._fetch_us_stocks()
        idx_ok = sum(1 for v in indices.values() if v.get("price"))
        st_ok = sum(1 for v in stocks.values() if v.get("price"))
        self._data_sources.append({
            "source": "新浪 hq.sinajs.cn (主) + Yahoo Chart v8 (备)",
            "symbols_fetched": list(US_INDEX_NAMES.keys()) + list(stocks.keys()),
        })
        logger.info(f"   指数抓到 {idx_ok}/{len(US_INDEX_NAMES)} · 个股抓到 {st_ok}/{len(stocks)}")

        # ── 2. 黄金 + 原油 + DXY ──
        gold_primary, xau, xau_spot, wti, dxy = self._fetch_commodities()
        self._data_sources.append({
            "source": "新浪 hf_GC/hf_XAU/hf_CL/DINIW + Yahoo 补漏",
            "symbols": ["hf_GC", "hf_XAU", "hf_CL", "DINIW"],
        })
        logger.info(
            f"   黄金={'OK' if gold_primary.get('price') else 'FAIL'} · "
            f"WTI={'OK' if wti.get('price') else 'FAIL'} · "
            f"DXY={'OK' if dxy.get('price') else 'FAIL'}"
        )

        # ── 3. 加密 ──
        coins, fng = self._fetch_crypto()
        self._data_sources.append({
            "source": "Binance /api/v3/ticker/24hr + CoinGecko 备 + Alternative.me FNG",
            "coins": list(coins.keys()),
            "fng_value": fng.get("value"),
        })
        logger.info(
            f"   BTC={coins.get('BTC', {}).get('price')} "
            f"FNG={fng.get('value')}({fng.get('classification')})"
        )

        # ── 4. 打分 ──
        logger.info("▶ 三市场独立打分")
        us_score, us_bd, us_regime, us_concl = self.score_us_stocks(indices, stocks)
        gold_score, gold_bd, gold_regime, gold_concl = self.score_gold(gold_primary, wti, dxy)
        stable_mcap: Optional[float] = None
        stable_pct: Optional[float] = None
        crypto_score, crypto_bd, crypto_regime, crypto_concl = self.score_crypto(
            coins, fng, stable_mcap, stable_pct
        )
        logger.info(
            f"   美股 {us_score}/10 ({us_regime}) · "
            f"黄金 {gold_score}/10 ({gold_regime}) · "
            f"加密 {crypto_score}/10 ({crypto_regime})"
        )

        # ── 5. Top3 ──
        _xau_pack = {
            "xauusd_spot": ({"price": xau_spot.get("price"), "change_pct": xau_spot.get("change_pct")}
                            if xau_spot else {"price": None, "change_pct": None}),
            "comex_gc_futures": ({"price": xau.get("price"), "change_pct": xau.get("change_pct")}
                                 if xau else {"price": None, "change_pct": None}),
        }
        top3 = self.build_top3(
            us_score, us_bd, us_regime,
            gold_score, gold_bd, gold_regime,
            crypto_score, crypto_bd, crypto_regime,
            indices, stocks, _xau_pack, coins,
        )

        # ── 6. 状态判定 + 宏观综合分 ──
        total_syms = len(US_INDEX_NAMES) + len(stocks) + 6 + 1
        ok_count = (idx_ok + st_ok
                    + (1 if gold_primary.get("price") else 0)
                    + (1 if wti.get("price") else 0)
                    + (1 if dxy.get("price") else 0)
                    + sum(1 for c in coins.values() if c.get("price"))
                    + (1 if fng.get("value") else 0))
        if ok_count >= total_syms * 0.7:
            status = "OK"
        elif ok_count >= total_syms * 0.4:
            status = "PARTIAL"
        elif ok_count > 0:
            status = "NO_NETWORK"
        else:
            status = "SIMULATION"

        # 宏观综合分归一 [-1, +1]
        macro_composite_10_avg: float = 5.0
        try:
            _scores_10 = [
                float(us_score or 5),
                float(gold_score or 5),
                float(crypto_score or 5),
            ]
            macro_composite_10_avg = sum(_scores_10) / len(_scores_10)
            macro_composite_normalized = round((macro_composite_10_avg - 5) / 5, 3)
        except Exception:
            macro_composite_normalized = 0.0

        # 宏观叙事 (基础模板，LLM 对话层可补催化细节)
        macro_factors = [
            {"name": "美联储利率", "value": "降息通道中", "direction": "bullish"},
            {"name": "非农NFP", "value": "劳动力市场降温", "direction": "bullish"},
            {"name": "CPI", "value": "通胀趋缓预期", "direction": "binary_event"},
            {"name": "地缘风险", "value": "避险溢价保留", "direction": "neutral_bullish_gold"},
            {"name": "BTC/ETH/SOL ETF", "value": "现货ETF持续净流入", "direction": "bullish_crypto"},
        ]
        macro_score = 0.35  # 偏多 (独立加权)
        macro_narrative = (
            "宏观结论：降息预期升温 → 美元贬值 → 黄金涨 / 加密美元计价优势 / "
            "美股成长股贴现率下降估值抬升。关键风险：CPI 意外反弹会推翻降息逻辑。"
        )
        final_macro_composite = round(
            (macro_composite_normalized * 0.6) + (float(macro_score or 0) * 0.4), 3
        )

        # ── 组装结果 ──
        us_bench = indices.get("^GSPC") or indices.get("^DJI") or indices.get("^IXIC") or {}
        gold_bench_src = xau_spot if (xau_spot and xau_spot.get("price")) else xau
        crypto_bench_src = coins.get("BTC") or {}

        result = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "market_date": datetime.now().strftime("%Y-%m-%d"),
            "status": status,
            "fetched_symbol_count": ok_count,
            "fetch_failures": list(self.fetch_failures),
            "data_sources_used": list(self._data_sources),
            "summary": {
                "macro_composite_score": final_macro_composite,
                "macro_note": "三市场10分制平均归一[-1,1] 60% + 独立宏观打分 40% 平滑",
                "regime_us_stocks": us_regime,
                "regime_gold": gold_regime,
                "regime_crypto": crypto_regime,
                "score_us_stocks_10": us_score,
                "score_gold_10": gold_score,
                "score_crypto_10": crypto_score,
                # Nexus 信号分映射 (-2 ~ +2)
                "signal_score_us": self.macro_to_signal_score(us_score),
                "signal_score_gold": self.macro_to_signal_score(gold_score),
                "signal_score_crypto": self.macro_to_signal_score(crypto_score),
                "signal_score_composite": self.macro_to_signal_score(macro_composite_10_avg),
            },
            "macro": {
                "score": macro_score,
                "score_range_note": "-1(极空) to +1(极多)",
                "factors": macro_factors,
                "narrative": macro_narrative,
            },
            "markets": {
                "us_stocks": {
                    "status": "OK" if idx_ok >= 3 and st_ok >= 2 else "PARTIAL",
                    "indices": indices,
                    "stocks": stocks,
                    "regime": us_regime,
                    "score_10": us_score,
                    "score_breakdown": us_bd,
                    "conclusion": us_concl,
                    "price_snapshot": {
                        "benchmark": {
                            "symbol": "SPX",
                            "display": "标普500",
                            "price": us_bench.get("price"),
                            "change_pct": us_bench.get("change_pct"),
                            "source": us_bench.get("source"),
                        },
                    },
                },
                "gold": {
                    "status": "OK" if gold_primary.get("price") else "PARTIAL",
                    "xauusd_spot": ({"price": xau_spot.get("price"),
                                     "change_pct": xau_spot.get("change_pct")}
                                    if xau_spot else {"price": None, "change_pct": None}),
                    "comex_gc_futures": ({"price": xau.get("price"),
                                          "change_pct": xau.get("change_pct")}
                                         if xau else {"price": None, "change_pct": None}),
                    "wti_crude": ({"price": wti.get("price"), "change_pct": wti.get("change_pct")}
                                  if wti else {"price": None, "change_pct": None}),
                    "dxy_usd_index": ({"price": dxy.get("price"),
                                       "change_pct": dxy.get("change_pct")}
                                      if dxy else {"price": None, "change_pct": None}),
                    "regime": gold_regime,
                    "score_10": gold_score,
                    "score_breakdown": gold_bd,
                    "conclusion": gold_concl,
                    "price_snapshot": {
                        "benchmark": {
                            "symbol": "XAU/USD",
                            "display": "XAU/USD现货",
                            "price": gold_bench_src.get("price") if isinstance(gold_bench_src, dict) else None,
                            "change_pct": gold_bench_src.get("change_pct") if isinstance(gold_bench_src, dict) else None,
                            "source": (gold_bench_src or {}).get("source") if isinstance(gold_bench_src, dict) else None,
                        },
                    },
                },
                "crypto": {
                    "status": "OK" if coins.get("BTC", {}).get("price") and fng.get("value") else "PARTIAL",
                    "coins": coins,
                    "fng_value": fng.get("value"),
                    "fng_classification": fng.get("classification"),
                    "fng_band_note": "0-25极恐 26-45恐惧 46-55中性 56-75贪婪 76-100极贪",
                    "stablecoin_mcap_usd": stable_mcap,
                    "stablecoin_mcap_change_pct": stable_pct,
                    "note_stablecoin_data": "稳定币实时市值未通过公开API直接抓取，标记null",
                    "regime": crypto_regime,
                    "score_10": crypto_score,
                    "score_breakdown": crypto_bd,
                    "conclusion": crypto_concl,
                    "price_snapshot": {
                        "benchmark": {
                            "symbol": "BTCUSDT",
                            "display": "BTC/USDT",
                            "price": crypto_bench_src.get("price_usd") or crypto_bench_src.get("price"),
                            "change_pct": crypto_bench_src.get("change_24h_pct") or crypto_bench_src.get("change_pct"),
                            "source": crypto_bench_src.get("source"),
                        },
                    },
                },
            },
            "top_recommendations_ranked": top3,
        }

        logger.info(
            f"✅ 分析完成: status={status} ok={ok_count} failures={len(self.fetch_failures)} "
            f"composite={final_macro_composite}"
        )
        return result

    # ════════════════════════════════════════════════════════════════════
    # 数据抓取子流程
    # ════════════════════════════════════════════════════════════════════

    def _fetch_us_stocks(self) -> tuple[dict, dict]:
        """抓取美股指数 + 个股 (新浪主 + Yahoo 备)。"""
        idx_syms = US_INDEX_NAMES
        stock_syms = {"NVDA": "AI芯片", "TSLA": "EV/机器人", "META": "社交/AI", "AAPL": "消费电子"}
        indices: dict = {k: {"name": v, "price": None, "change_pct": None,
                             "high_52w": None, "low_52w": None}
                         for k, v in idx_syms.items()}
        stocks: dict = {k: {"sector": v, "price": None, "change_pct": None,
                            "high_52w": None, "low_52w": None}
                        for k, v in stock_syms.items()}

        sina_codes = list(SINA_INDEX_MAP.keys()) + list((SINA_STOCK_MAP | self.extended_pool).keys())
        sina_data = self._sina_batch_quote_sync(sina_codes)
        for sc, ysym in SINA_INDEX_MAP.items():
            row = sina_data.get(sc) or {}
            if row.get("price") is not None:
                indices[ysym].update({k: row[k] for k in
                                      ["price", "prev_close", "change_pct", "high_52w", "low_52w", "source"]
                                      if k in row})
        for sc, ysym in (SINA_STOCK_MAP | self.extended_pool).items():
            row = sina_data.get(sc) or {}
            if row.get("price") is not None:
                if ysym not in stocks:
                    stocks[ysym] = {"sector": US_STOCK_SECTORS.get(ysym, "扫描池"),
                                    "price": None, "change_pct": None,
                                    "high_52w": None, "low_52w": None}
                stocks[ysym].update({k: row[k] for k in
                                     ["price", "prev_close", "change_pct", "high_52w", "low_52w", "source"]
                                     if k in row})

        # Yahoo fallback
        try:
            for ysym, d in indices.items():
                if d.get("price") is None or d.get("high_52w") is None:
                    time.sleep(0.8)
                    yd = self._yahoo_chart_sync(ysym)
                    if yd:
                        for k, v in yd.items():
                            if d.get(k) is None:
                                d[k] = v
            for ysym, d in stocks.items():
                if d.get("price") is None or d.get("high_52w") is None:
                    time.sleep(0.8)
                    yd = self._yahoo_chart_sync(ysym)
                    if yd:
                        for k, v in yd.items():
                            if d.get(k) is None:
                                d[k] = v
        except Exception:
            pass  # 不阻断整体流程

        # 补 symbol + display
        for k, v in indices.items():
            v.setdefault("symbol", k.replace("^", ""))
            v.setdefault("display", v.get("name") or k.replace("^", ""))
        for k, v in stocks.items():
            v.setdefault("symbol", k)
            sector = v.get("sector", "")
            v.setdefault("display", f"{k}({sector})" if sector else k)
        return indices, stocks

    def _fetch_commodities(self) -> tuple[dict, dict, dict, dict, dict]:
        """抓取黄金/原油/DXY。返回 (gold_primary, xau_futures, xau_spot, wti, dxy)。"""
        com_data = self._sina_batch_quote_sync(SINA_COMMODITY_CODES)
        xau = dict(com_data.get("hf_GC") or {})       # COMEX 黄金期货
        xau_spot = dict(com_data.get("hf_XAU") or {})  # 现货金
        wti = dict(com_data.get("hf_CL") or {})
        dxy = dict(com_data.get("DINIW") or {})

        if not xau.get("price"):
            time.sleep(0.9)
            xau = self._yahoo_chart_sync("GC=F") or {"price": None, "change_pct": None}
        if not xau_spot.get("price"):
            time.sleep(0.9)
            xau_spot = self._yahoo_chart_sync("XAUUSD=X") or {"price": None, "change_pct": None}
        if not wti.get("price"):
            time.sleep(0.9)
            wti = self._yahoo_chart_sync("CL=F") or {"price": None, "change_pct": None}
        if not dxy.get("price"):
            time.sleep(0.9)
            dxy = self._yahoo_chart_sync("DX-Y.NYB") or {"price": None, "change_pct": None}

        # 现货金优先 (若有)，否则用期金
        gold_primary = xau_spot if xau_spot.get("price") else xau
        return gold_primary, xau, xau_spot, wti, dxy

    def _fetch_crypto(self) -> tuple[dict, dict]:
        """
        抓取加密数据。

        优先使用 DataLayer (若提供)；否则回退到直接 urllib 调用。
        返回 (coins, fng)。
        """
        cg_ids = ["bitcoin", "ethereum", "solana"]

        # 加密行情：DataLayer 优先
        if self.data_layer is not None:
            try:
                cg = self.data_layer.fetch_crypto_market_data_sync(cg_ids) \
                    if hasattr(self.data_layer, "fetch_crypto_market_data_sync") \
                    else self._crypto_market_data_sync(cg_ids)
            except Exception:
                cg = self._crypto_market_data_sync(cg_ids)
        else:
            cg = self._crypto_market_data_sync(cg_ids)

        btc_p = (cg.get("bitcoin") or {}).get("price_usd")
        eth_p = (cg.get("ethereum") or {}).get("price_usd")
        sol_p = (cg.get("solana") or {}).get("price_usd")
        btc_dd = round((btc_p - self.btc_ath_estimate) / self.btc_ath_estimate * 100, 1) if btc_p else None
        coins = {
            "BTC": {
                "price": btc_p, "price_usd": btc_p,
                "change_24h_pct": (cg.get("bitcoin") or {}).get("change_24h_pct"),
                "ath_estimate_usd": self.btc_ath_estimate,
                "drawdown_from_ath_pct": btc_dd,
                "source": (cg.get("bitcoin") or {}).get("source", "unknown"),
                "symbol": "BTCUSDT", "display": "BTC/USDT",
            },
            "ETH": {
                "price": eth_p, "price_usd": eth_p,
                "change_24h_pct": (cg.get("ethereum") or {}).get("change_24h_pct"),
                "source": (cg.get("ethereum") or {}).get("source", "unknown"),
                "symbol": "ETHUSDT", "display": "ETH/USDT",
            },
            "SOL": {
                "price": sol_p, "price_usd": sol_p,
                "change_24h_pct": (cg.get("solana") or {}).get("change_24h_pct"),
                "source": (cg.get("solana") or {}).get("source", "unknown"),
                "symbol": "SOLUSDT", "display": "SOL/USDT",
            },
        }

        # FNG：DataLayer 优先
        if self.data_layer is not None and hasattr(self.data_layer, "_crypto_fng_sync"):
            try:
                fng = self.data_layer._crypto_fng_sync()
            except Exception:
                fng = self._crypto_fng_sync()
        else:
            fng = self._crypto_fng_sync()

        return coins, fng


# ════════════════════════════════════════════════════════════════════════
# CLI 入口
# ════════════════════════════════════════════════════════════════════════

def main() -> int:
    """命令行入口：执行三市场分析并打印 JSON 摘要。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    analyzer = MacroAnalyzer()
    try:
        result = analyzer.run_analysis()
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as e:
        logger.error(f"❌ 分析异常：{type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
