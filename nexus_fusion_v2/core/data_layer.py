"""
Nexus Fusion v2.0 - 多源市场数据层
=====================================

融合 Nexus CCXT 数据层 与 三市场 v4.1 多源数据抓取方案：

  · CCXT 多交易所 (binance / okx / bybit)         -> K线 / 实时行情 / Top100 (主)
  · Yahoo Finance Chart v8                         -> 美股指数 + 个股 + 黄金/原油/DXY (备)
  · CoinGecko /simple/price                        -> BTC/ETH/SOL 美元价 (加密备)
  · Binance /api/v3/ticker/24hr (public)           -> 加密 24h 行情 (国内网络优先)
  · Alternative.me /fng                            -> 加密恐惧贪婪指数 FNG
  · 新浪 hq.sinajs.cn                              -> 国内优先行情 (美股/大宗/DXY)
  · 技术指标 (EMA / ATR / ADX / RSI / 布林带)        -> 从 Nexus 原版移植

所有网络调用均带 graceful fallback 到 mock 数据，确保系统在网络不可用时仍可运行。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

# ─── 网络常量 ────────────────────────────────────────────────────────────
TIMEOUT = 12  # 单次请求超时 (秒)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
# 公开行情抓取不涉及交易密钥，对 CA 根证书缺失做统一降级
_SSL_CTX = ssl._create_unverified_context()

# CoinGecko id -> Binance USDT base symbol
CRYPTO_MAP: dict[str, str] = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
}


# ════════════════════════════════════════════════════════════════════════
# 数据类
# ════════════════════════════════════════════════════════════════════════

@dataclass
class OHLCV:
    """K线数据"""
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Ticker:
    """实时行情"""
    symbol: str
    last: float
    bid: float
    ask: float
    high_24h: float
    low_24h: float
    volume_24h: float
    change_24h: float  # 24h涨跌幅 (小数)
    timestamp: int


@dataclass
class Top100Data:
    """Top100 涨跌幅数据"""
    timestamp: int
    btc_change_24h: float
    top100_up_ratio: float  # 上涨币种占比
    top100_gainers: list[dict] = field(default_factory=list)  # 涨幅前5


@dataclass
class MacroData:
    """
    宏观数据快照 — 持有美股指数 / 黄金 / 大宗商品 / 加密基准 / FNG。
    所有字段在抓取失败时为 None，不阻断下游打分流程。
    """
    timestamp: int
    # 美股指数 {yahoo_symbol: {price, prev_close, change_pct, high_52w, low_52w, source}}
    us_indices: dict = field(default_factory=dict)
    # 美股个股 {symbol: {...}}
    us_stocks: dict = field(default_factory=dict)
    # 黄金现货 / COMEX 期货
    gold_spot: dict = field(default_factory=dict)
    gold_futures: dict = field(default_factory=dict)
    # 原油 / 美元指数
    wti_crude: dict = field(default_factory=dict)
    dxy: dict = field(default_factory=dict)
    # 加密基准 {cg_id: {price_usd, change_24h_pct, high_24h, low_24h, source}}
    crypto: dict = field(default_factory=dict)
    # 恐惧贪婪指数 {value, classification, timestamp_epoch}
    fng: dict = field(default_factory=dict)
    # 数据源可用性标记
    data_sources: list[dict] = field(default_factory=list)
    fetch_failures: list[dict] = field(default_factory=list)
    status: str = "OK"  # OK / PARTIAL / NO_NETWORK / SIMULATION


# ════════════════════════════════════════════════════════════════════════
# 数据层主类
# ════════════════════════════════════════════════════════════════════════

class DataLayer:
    """
    多源市场数据层
    =============

    职责：
      - CCXT 多交易所 K线 / 实时行情 / Top100 涨跌幅接入
      - Yahoo / Sina / CoinGecko / Binance public / Alternative.me 多源宏观数据抓取
      - 技术指标计算 (EMA / ATR / ADX / RSI / 布林带)
      - 网络不可用时自动降级到模拟数据 (simulation mode)

    所有同步网络调用通过线程池执行，避免阻塞事件循环。
    """

    # 支持的 CCXT 交易所
    SUPPORTED_EXCHANGES = ("binance", "okx", "bybit")

    # 默认美股指数 Yahoo 符号
    US_INDEX_SYMBOLS = ["^GSPC", "^IXIC", "^DJI", "^RUT"]
    # 默认大宗商品 Yahoo 符号
    COMMODITY_SYMBOLS = ["GC=F", "CL=F", "XAUUSD=X", "DX-Y.NYB"]
    # 新浪 -> Yahoo 语义映射 (美股指数)
    SINA_INDEX_MAP = {"gb_inx": "^GSPC", "gb_ixic": "^IXIC", "gb_dji": "^DJI", "gb_rut": "^RUT"}
    # 新浪 -> 美股个股
    SINA_STOCK_MAP = {
        "gb_nvda": "NVDA", "gb_tsla": "TSLA", "gb_meta": "META", "gb_aapl": "AAPL",
        "gb_goog": "GOOG", "gb_amzn": "AMZN", "gb_msft": "MSFT", "gb_amd": "AMD",
        "gb_avgo": "AVGO", "gb_mu": "MU", "gb_pltr": "PLTR", "gb_coin": "COIN",
    }
    # 新浪大宗商品代码
    SINA_COMMODITY_CODES = ["hf_GC", "hf_XAU", "hf_CL", "DINIW"]

    def __init__(self, config: dict):
        """
        Args:
            config: 配置字典，支持以下键：
                exchange.name: 交易所名 (binance/okx/bybit，默认 binance)
                exchange.default_type: CCXT defaultType (默认 swap)
                data.timeframes: K线周期列表
                data.max_candles: 最大缓存K线数
                data.yahoo_timeout: Yahoo 请求超时
        """
        self.config = config
        ex_cfg = config.get("exchange", {})
        self.exchange_name = ex_cfg.get("name", "binance")
        self.exchange_default_type = ex_cfg.get("default_type", "swap")
        self.timeframes = config.get("data", {}).get("timeframes", ["1m", "5m", "15m", "1h", "4h", "1d"])
        self.max_candles = config.get("data", {}).get("max_candles", 500)

        # K线缓存: {symbol: {timeframe: [OHLCV]}}
        self._candles: dict[str, dict[str, list[OHLCV]]] = defaultdict(lambda: defaultdict(list))
        # 实时行情: {symbol: Ticker}
        self._tickers: dict[str, Ticker] = {}
        # Top100 数据
        self._top100: Optional[Top100Data] = None
        # 宏观数据缓存
        self._macro: Optional[MacroData] = None
        # 抓取失败记录 (跨调用累积，供 MacroAnalyzer 读取)
        self.fetch_failures: list[dict] = []
        self._data_sources: list[dict] = []

        # 运行状态
        self._running = False
        self._exchange: Any = None  # ccxt.async_support 交易所实例
        self._thread_pool: Optional[ThreadPoolExecutor] = None

        if self.exchange_name not in self.SUPPORTED_EXCHANGES:
            logger.warning(
                f"Exchange '{self.exchange_name}' not in supported list {self.SUPPORTED_EXCHANGES}; "
                "will attempt CCXT dynamic load anyway."
            )

    # ─── 生命周期 ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """启动数据层：初始化 CCXT 交易所连接 + 线程池。"""
        self._running = True
        self._thread_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="datalayer-net")
        logger.info(f"DataLayer starting for exchange: {self.exchange_name}")

        try:
            import ccxt.async_support as ccxt_async  # type: ignore

            exchange_class = getattr(ccxt_async, self.exchange_name)
            self._exchange = exchange_class({
                "enableRateLimit": True,
                "options": {"defaultType": self.exchange_default_type},
            })
            await self._exchange.load_markets()
            logger.info(
                f"Connected to {self.exchange_name}, loaded {len(self._exchange.markets)} markets"
            )
        except Exception as e:
            logger.warning(
                f"CCXT not available or connection failed: {e}. Running in simulation mode."
            )
            self._exchange = None

    async def stop(self) -> None:
        """停止数据层：关闭 CCXT 连接 + 线程池。"""
        self._running = False
        if self._exchange is not None:
            try:
                await self._exchange.close()
            except Exception as e:
                logger.warning(f"Error closing exchange connection: {e}")
            self._exchange = None
        if self._thread_pool is not None:
            self._thread_pool.shutdown(wait=False, cancel_futures=True)
            self._thread_pool = None
        logger.info("DataLayer stopped")

    # ─── 同步网络调用辅助 (线程池执行) ───────────────────────────────────

    async def _run_sync(self, func, *args, **kwargs) -> Any:
        """在线程池中运行同步函数，避免阻塞事件循环。"""
        if self._thread_pool is None:
            # 未启动时回退到默认执行器
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, lambda: func(*args, **kwargs))
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(self._thread_pool, lambda: func(*args, **kwargs))

    def _record_failure(self, url: str, reason: str) -> None:
        """记录抓取失败 (跨调用累积)。"""
        entry = {"url": url[:120], "reason": reason[:120]}
        self.fetch_failures.append(entry)
        if len(self.fetch_failures) > 200:  # 防止无限增长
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
        except Exception as e:  # pragma: no cover - 绝对兜底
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

    # ════════════════════════════════════════════════════════════════════
    # K线数据 (CCXT 主，模拟兜底)
    # ════════════════════════════════════════════════════════════════════

    async def fetch_ohlcv(self, symbol: str, timeframe: str, limit: Optional[int] = None) -> list[OHLCV]:
        """
        获取历史K线数据。

        优先使用 CCXT 交易所；失败或无交易所时生成模拟K线数据。

        Args:
            symbol: 交易对，如 "BTC/USDT"
            timeframe: K线周期，如 "1m"/"5m"/"15m"/"1h"/"4h"/"1d"
            limit: K线数量

        Returns:
            list[OHLCV]
        """
        if limit is None:
            limit = self.max_candles

        if self._exchange is not None:
            try:
                raw = await self._exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
                candles = [
                    OHLCV(timestamp=r[0], open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5])
                    for r in raw
                ]
                self._candles[symbol][timeframe] = candles
                return candles
            except Exception as e:
                logger.error(f"Failed to fetch OHLCV for {symbol} {timeframe}: {e}")

        # 模拟模式：生成随机K线数据
        return self._generate_mock_candles(symbol, timeframe, limit)

    def _generate_mock_candles(self, symbol: str, timeframe: str, limit: int) -> list[OHLCV]:
        """生成模拟K线数据 (用于测试 / 网络不可用)。"""
        tf_minutes = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
        minutes = tf_minutes.get(timeframe, 60)
        now = int(time.time() * 1000)
        base_price = 50000.0 if "BTC" in symbol else (3000.0 if "ETH" in symbol else 100.0)

        candles: list[OHLCV] = []
        np.random.seed(hash(symbol + timeframe) % 2**31)
        price = base_price

        for i in range(limit, 0, -1):
            ts = now - i * minutes * 60 * 1000
            change = np.random.normal(0, price * 0.005)
            open_p = price
            close_p = price + change
            high_p = max(open_p, close_p) * (1 + abs(np.random.normal(0, 0.003)))
            low_p = min(open_p, close_p) * (1 - abs(np.random.normal(0, 0.003)))
            volume = np.random.uniform(100, 1000)
            candles.append(OHLCV(timestamp=ts, open=open_p, high=high_p, low=low_p,
                                 close=close_p, volume=volume))
            price = close_p

        self._candles[symbol][timeframe] = candles
        return candles

    def get_candles(self, symbol: str, timeframe: str) -> list[OHLCV]:
        """获取缓存的K线数据。"""
        return self._candles.get(symbol, {}).get(timeframe, [])

    def update_candle(self, symbol: str, timeframe: str, candle: OHLCV) -> None:
        """更新最新K线 (WebSocket 推送场景)。"""
        candles = self._candles[symbol][timeframe]
        if candles and candles[-1].timestamp == candle.timestamp:
            candles[-1] = candle
        else:
            candles.append(candle)
            if len(candles) > self.max_candles:
                candles.pop(0)

    # ════════════════════════════════════════════════════════════════════
    # 实时行情 (CCXT 主，模拟兜底)
    # ════════════════════════════════════════════════════════════════════

    async def fetch_ticker(self, symbol: str) -> Ticker:
        """
        获取实时行情。优先 CCXT；失败返回模拟行情。

        Args:
            symbol: 交易对，如 "BTC/USDT"

        Returns:
            Ticker
        """
        if self._exchange is not None:
            try:
                raw = await self._exchange.fetch_ticker(symbol)
                ticker = Ticker(
                    symbol=symbol,
                    last=raw["last"],
                    bid=raw.get("bid") or raw["last"],
                    ask=raw.get("ask") or raw["last"],
                    high_24h=raw.get("high") or raw["last"],
                    low_24h=raw.get("low") or raw["last"],
                    volume_24h=raw.get("baseVolume") or raw.get("quoteVolume") or 0.0,
                    change_24h=(raw["percentage"] / 100) if raw.get("percentage") is not None else 0.0,
                    timestamp=raw.get("timestamp") or int(time.time() * 1000),
                )
                self._tickers[symbol] = ticker
                return ticker
            except Exception as e:
                logger.error(f"Failed to fetch ticker for {symbol}: {e}")

        # 模拟数据
        mock = Ticker(
            symbol=symbol, last=50000.0, bid=49999.0, ask=50001.0,
            high_24h=51000.0, low_24h=49000.0, volume_24h=10000.0,
            change_24h=0.02, timestamp=int(time.time() * 1000),
        )
        self._tickers[symbol] = mock
        return mock

    def get_ticker(self, symbol: str) -> Optional[Ticker]:
        """获取缓存的实时行情。"""
        return self._tickers.get(symbol)

    # ════════════════════════════════════════════════════════════════════
    # Top100 涨跌幅 (CCXT 主，模拟兜底)
    # ════════════════════════════════════════════════════════════════════

    async def fetch_top100(self) -> Top100Data:
        """
        获取 Top100 涨跌幅数据。优先 CCXT fetch_tickers；失败返回模拟数据。
        """
        if self._exchange is not None:
            try:
                tickers = await self._exchange.fetch_tickers()
                sorted_tickers = sorted(
                    tickers.items(),
                    key=lambda x: x[1].get("quoteVolume", 0) or 0,
                    reverse=True,
                )[:100]

                up_count = 0
                gainers: list[dict] = []
                for sym, t in sorted_tickers:
                    change = ((t.get("percentage") or 0) / 100)
                    if change > 0:
                        up_count += 1
                    gainers.append({"symbol": sym, "change": change})

                gainers.sort(key=lambda x: x["change"], reverse=True)
                btc_change = next((g["change"] for g in gainers if "BTC" in g["symbol"]), 0.0)

                top100 = Top100Data(
                    timestamp=int(time.time() * 1000),
                    btc_change_24h=btc_change,
                    top100_up_ratio=up_count / 100,
                    top100_gainers=gainers[:5],
                )
                self._top100 = top100
                return top100
            except Exception as e:
                logger.error(f"Failed to fetch Top100: {e}")

        # 模拟数据
        mock = Top100Data(
            timestamp=int(time.time() * 1000),
            btc_change_24h=0.025,
            top100_up_ratio=0.55,
            top100_gainers=[
                {"symbol": "BTC/USDT", "change": 0.025},
                {"symbol": "ETH/USDT", "change": 0.035},
                {"symbol": "SOL/USDT", "change": 0.08},
                {"symbol": "DOGE/USDT", "change": 0.06},
                {"symbol": "AVAX/USDT", "change": 0.05},
            ],
        )
        self._top100 = mock
        return mock

    def get_top100(self) -> Optional[Top100Data]:
        """获取缓存的 Top100 数据。"""
        return self._top100

    # ════════════════════════════════════════════════════════════════════
    # Yahoo Finance Chart v8 (美股指数 + 个股 + 黄金/原油/DXY)
    # ════════════════════════════════════════════════════════════════════

    def _yahoo_chart_sync(self, symbol: str, range_str: str = "5d",
                          interval: str = "1d", with_closes: bool = False) -> Optional[dict]:
        """
        Yahoo Finance Chart v8 同步抓取。

        返回 {price, prev_close, change_pct, high_52w, low_52w} 或 None。
        当 with_closes=True 时，额外返回 '_closes_15d'。
        """
        safe_sym = urllib.parse.quote(symbol)
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{safe_sym}"
            f"?range={urllib.parse.quote(range_str)}&interval={urllib.parse.quote(interval)}"
        )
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

    async def fetch_yahoo_chart(self, symbol: str, range_str: str = "5d",
                                interval: str = "1d", with_closes: bool = False) -> Optional[dict]:
        """异步 Yahoo Finance Chart v8 抓取 (线程池执行)。"""
        return await self._run_sync(
            self._yahoo_chart_sync, symbol, range_str, interval, with_closes
        )

    # ════════════════════════════════════════════════════════════════════
    # 新浪 hq.sinajs.cn (国内优先行情)
    # ════════════════════════════════════════════════════════════════════

    def _sina_gb_parse(self, fields: list[str]) -> dict:
        """美股/指数 gb_* 字段映射。"""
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

    def _sina_hf_parse(self, fields: list[str]) -> dict:
        """外盘期货 hf_* 字段映射。"""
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

    def _sina_diniw_parse(self, fields: list[str]) -> dict:
        """DINIW 美元指数字段映射。"""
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

    def _sina_batch_quote_sync(self, codes: list[str]) -> dict[str, dict]:
        """批量新浪行情同步抓取，自动按前缀分派解析器。"""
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
            m = re.match(r'var hq_str_([^=]+)="(.*)";?\s*$', line)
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

    async def fetch_sina_batch_quote(self, codes: list[str]) -> dict[str, dict]:
        """异步新浪批量行情抓取 (线程池执行)。"""
        return await self._run_sync(self._sina_batch_quote_sync, codes)

    # ════════════════════════════════════════════════════════════════════
    # CoinGecko /simple/price (加密备)
    # ════════════════════════════════════════════════════════════════════

    def _coingecko_price_sync(self, ids: list[str]) -> dict[str, dict]:
        """CoinGecko 简单价格同步抓取。"""
        if not ids:
            return {}
        url = (
            "https://api.coingecko.com/api/v3/simple/price?ids=" + ",".join(ids)
            + "&vs_currencies=usd&include_24hr_change=true"
        )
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

    async def fetch_coingecko_price(self, ids: list[str]) -> dict[str, dict]:
        """异步 CoinGecko 价格抓取 (线程池执行)。"""
        return await self._run_sync(self._coingecko_price_sync, ids)

    # ════════════════════════════════════════════════════════════════════
    # Binance public /api/v3/ticker/24hr (加密国内优先)
    # ════════════════════════════════════════════════════════════════════

    def _binance_24hr_sync(self, cg_ids: list[str]) -> dict[str, dict]:
        """从 Binance 公共 24hr Ticker 拿价格/涨跌幅。"""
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

    async def fetch_binance_24hr(self, cg_ids: list[str]) -> dict[str, dict]:
        """异步 Binance 24hr Ticker 抓取 (线程池执行)。"""
        return await self._run_sync(self._binance_24hr_sync, cg_ids)

    async def fetch_crypto_market_data(self, cg_ids: list[str]) -> dict[str, dict]:
        """
        加密行情：Binance 主，CoinGecko 补漏。

        Returns:
            {cg_id: {price_usd, change_24h_pct, high_24h, low_24h, source}}
        """
        primary = await self.fetch_binance_24hr(cg_ids)
        missing = [c for c in cg_ids if not primary.get(c) or primary[c].get("price_usd") is None]
        if missing:
            backup = await self.fetch_coingecko_price(missing)
            for c in missing:
                if backup.get(c) and backup[c].get("price_usd") is not None:
                    primary[c] = backup[c]
                elif c not in primary:
                    primary[c] = {"price_usd": None, "change_24h_pct": None, "source": "all_failed"}
        return primary

    # ════════════════════════════════════════════════════════════════════
    # Alternative.me FNG (恐惧贪婪指数)
    # ════════════════════════════════════════════════════════════════════

    def _crypto_fng_sync(self) -> dict:
        """Alternative.me FNG 同步抓取。"""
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

    async def fetch_crypto_fng(self) -> dict:
        """异步 Alternative.me FNG 抓取 (线程池执行)。"""
        return await self._run_sync(self._crypto_fng_sync)

    # ════════════════════════════════════════════════════════════════════
    # 宏观数据聚合 (多源合并)
    # ════════════════════════════════════════════════════════════════════

    async def fetch_macro_data(self,
                                us_index_symbols: Optional[list[str]] = None,
                                us_stock_pool: Optional[dict[str, str]] = None,
                                cg_ids: Optional[list[str]] = None) -> MacroData:
        """
        聚合多源宏观数据快照。

        数据流：
          - 美股指数/个股：新浪 (国内优先) -> Yahoo 补漏
          - 黄金/原油/DXY：新浪 hf_* -> Yahoo 补漏
          - 加密：Binance public -> CoinGecko 补漏
          - FNG：Alternative.me

        所有抓取失败均 graceful fallback 到 None 字段，不抛异常。

        Args:
            us_index_symbols: 美股指数 Yahoo 符号 (默认 US_INDEX_SYMBOLS)
            us_stock_pool: 美股个股 {sina_code: symbol} (默认 SINA_STOCK_MAP)
            cg_ids: CoinGecko id 列表 (默认 ["bitcoin","ethereum","solana"])

        Returns:
            MacroData
        """
        us_index_symbols = us_index_symbols or list(self.US_INDEX_SYMBOLS)
        us_stock_pool = us_stock_pool or dict(self.SINA_STOCK_MAP)
        cg_ids = cg_ids or ["bitcoin", "ethereum", "solana"]

        # 重置本次抓取的 failures (保留历史可由调用方决定)
        self.fetch_failures = []
        self._data_sources = []

        timestamp = int(time.time() * 1000)
        us_indices: dict[str, dict] = {}
        us_stocks: dict[str, dict] = {}
        gold_spot: dict = {}
        gold_futures: dict = {}
        wti_crude: dict = {}
        dxy: dict = {}
        crypto: dict[str, dict] = {}
        fng: dict = {}

        # ---- 1. 美股指数 + 个股 (新浪主) ----
        sina_index_map = {k: v for k, v in self.SINA_INDEX_MAP.items() if v in us_index_symbols}
        sina_codes = list(sina_index_map.keys()) + list(us_stock_pool.keys())
        sina_data = await self.fetch_sina_batch_quote(sina_codes)

        for sc, ysym in sina_index_map.items():
            row = sina_data.get(sc) or {}
            if row.get("price") is not None:
                us_indices[ysym] = dict(row)
        for sc, sym in us_stock_pool.items():
            row = sina_data.get(sc) or {}
            if row.get("price") is not None:
                us_stocks[sym] = dict(row)

        # Yahoo fallback：对新浪空值或缺 52 周的补齐
        for ysym in us_index_symbols:
            d = us_indices.get(ysym) or {}
            if d.get("price") is None or d.get("high_52w") is None:
                yd = await self.fetch_yahoo_chart(ysym)
                if yd:
                    if ysym not in us_indices:
                        us_indices[ysym] = {}
                    for k, v in yd.items():
                        if us_indices[ysym].get(k) is None:
                            us_indices[ysym][k] = v
        for sym in list(us_stock_pool.values()):
            d = us_stocks.get(sym) or {}
            if d.get("price") is None or d.get("high_52w") is None:
                yd = await self.fetch_yahoo_chart(sym)
                if yd:
                    if sym not in us_stocks:
                        us_stocks[sym] = {}
                    for k, v in yd.items():
                        if us_stocks[sym].get(k) is None:
                            us_stocks[sym][k] = v

        self._data_sources.append({
            "source": "新浪 hq.sinajs.cn (主) + Yahoo Chart v8 (备)",
            "symbols_fetched": us_index_symbols + list(us_stock_pool.values()),
        })

        # ---- 2. 黄金 + 原油 + DXY (新浪 hf_* + DINIW) ----
        com_data = await self.fetch_sina_batch_quote(self.SINA_COMMODITY_CODES)
        gold_futures = dict(com_data.get("hf_GC") or {})
        gold_spot = dict(com_data.get("hf_XAU") or {})
        wti_crude = dict(com_data.get("hf_CL") or {})
        dxy = dict(com_data.get("DINIW") or {})

        # Yahoo fallback
        if not gold_futures.get("price"):
            gold_futures = (await self.fetch_yahoo_chart("GC=F")) or {"price": None, "change_pct": None}
        if not gold_spot.get("price"):
            gold_spot = (await self.fetch_yahoo_chart("XAUUSD=X")) or {"price": None, "change_pct": None}
        if not wti_crude.get("price"):
            wti_crude = (await self.fetch_yahoo_chart("CL=F")) or {"price": None, "change_pct": None}
        if not dxy.get("price"):
            dxy = (await self.fetch_yahoo_chart("DX-Y.NYB")) or {"price": None, "change_pct": None}

        self._data_sources.append({
            "source": "新浪 hf_GC/hf_XAU/hf_CL/DINIW + Yahoo 补漏",
            "symbols": ["hf_GC", "hf_XAU", "hf_CL", "DINIW"],
        })

        # ---- 3. 加密 (Binance public -> CoinGecko 备) ----
        crypto = await self.fetch_crypto_market_data(cg_ids)
        self._data_sources.append({
            "source": "Binance /api/v3/ticker/24hr (public) + CoinGecko /simple/price 备",
            "coins": cg_ids,
        })

        # ---- 4. FNG (Alternative.me) ----
        fng = await self.fetch_crypto_fng()
        self._data_sources.append({
            "source": "Alternative.me /fng (public)",
            "value": fng.get("value"),
            "classification": fng.get("classification"),
        })

        # ---- 状态判定 ----
        idx_ok = sum(1 for v in us_indices.values() if v.get("price"))
        st_ok = sum(1 for v in us_stocks.values() if v.get("price"))
        ok_count = (idx_ok + st_ok
                    + (1 if gold_spot.get("price") or gold_futures.get("price") else 0)
                    + (1 if wti_crude.get("price") else 0)
                    + (1 if dxy.get("price") else 0)
                    + sum(1 for c in crypto.values() if c.get("price_usd"))
                    + (1 if fng.get("value") else 0))
        total_syms = len(us_index_symbols) + len(us_stock_pool) + 6
        if ok_count >= total_syms * 0.7:
            status = "OK"
        elif ok_count >= total_syms * 0.4:
            status = "PARTIAL"
        elif ok_count > 0:
            status = "NO_NETWORK"
        else:
            status = "SIMULATION"

        macro = MacroData(
            timestamp=timestamp,
            us_indices=us_indices,
            us_stocks=us_stocks,
            gold_spot=gold_spot,
            gold_futures=gold_futures,
            wti_crude=wti_crude,
            dxy=dxy,
            crypto=crypto,
            fng=fng,
            data_sources=self._data_sources,
            fetch_failures=list(self.fetch_failures),
            status=status,
        )
        self._macro = macro
        logger.info(
            f"MacroData fetched: indices={idx_ok}/{len(us_index_symbols)} "
            f"stocks={st_ok}/{len(us_stock_pool)} status={status} "
            f"failures={len(self.fetch_failures)}"
        )
        return macro

    def get_macro_data(self) -> Optional[MacroData]:
        """获取缓存的宏观数据快照。"""
        return self._macro

    # ════════════════════════════════════════════════════════════════════
    # 技术指标计算 (从 Nexus 原版移植)
    # ════════════════════════════════════════════════════════════════════

    @staticmethod
    def calc_ema(data: list[float], period: int) -> np.ndarray:
        """计算 EMA (指数移动平均)。"""
        if len(data) < period:
            return np.full(len(data), np.nan)
        alpha = 2 / (period + 1)
        ema = np.zeros(len(data))
        ema[:period] = np.nan
        ema[period - 1] = np.mean(data[:period])
        for i in range(period, len(data)):
            ema[i] = alpha * data[i] + (1 - alpha) * ema[i - 1]
        return ema

    @staticmethod
    def calc_atr(highs: list[float], lows: list[float],
                 closes: list[float], period: int = 14) -> np.ndarray:
        """计算 ATR (平均真实波幅)。"""
        n = len(highs)
        if n < period + 1:
            return np.full(n, np.nan)
        tr = np.zeros(n)
        for i in range(1, n):
            tr[i] = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        atr = np.full(n, np.nan)
        atr[period] = np.mean(tr[1:period + 1])
        for i in range(period + 1, n):
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
        return atr

    @staticmethod
    def calc_adx(highs: list[float], lows: list[float],
                 closes: list[float], period: int = 14) -> np.ndarray:
        """计算 ADX (平均趋向指数)。"""
        n = len(highs)
        if n < period + 1:
            return np.full(n, np.nan)

        tr = np.zeros(n)
        plus_dm = np.zeros(n)
        minus_dm = np.zeros(n)

        for i in range(1, n):
            tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                        abs(lows[i] - closes[i - 1]))
            up = highs[i] - highs[i - 1]
            down = lows[i - 1] - lows[i]
            plus_dm[i] = up if up > down and up > 0 else 0
            minus_dm[i] = down if down > up and down > 0 else 0

        tr_smooth = np.zeros(n)
        plus_dm_smooth = np.zeros(n)
        minus_dm_smooth = np.zeros(n)

        tr_smooth[period] = np.sum(tr[1:period + 1])
        plus_dm_smooth[period] = np.sum(plus_dm[1:period + 1])
        minus_dm_smooth[period] = np.sum(minus_dm[1:period + 1])

        for i in range(period + 1, n):
            tr_smooth[i] = tr_smooth[i - 1] - tr_smooth[i - 1] / period + tr[i]
            plus_dm_smooth[i] = plus_dm_smooth[i - 1] - plus_dm_smooth[i - 1] / period + plus_dm[i]
            minus_dm_smooth[i] = minus_dm_smooth[i - 1] - minus_dm_smooth[i - 1] / period + minus_dm[i]

        with np.errstate(divide='ignore', invalid='ignore'):
            plus_di = np.where(tr_smooth > 0, 100 * plus_dm_smooth / tr_smooth, 0)
            minus_di = np.where(tr_smooth > 0, 100 * minus_dm_smooth / tr_smooth, 0)
            dx = np.where(
                (plus_di + minus_di) > 0,
                100 * np.abs(plus_di - minus_di) / (plus_di + minus_di),
                0,
            )

        adx = np.full(n, np.nan)
        adx[2 * period - 1] = np.mean(dx[period:2 * period])
        for i in range(2 * period, n):
            adx[i] = (adx[i - 1] * (period - 1) + dx[i]) / period
        return adx

    @staticmethod
    def calc_rsi(closes: list[float], period: int = 14) -> np.ndarray:
        """计算 RSI (相对强弱指数)。"""
        n = len(closes)
        if n < period + 1:
            return np.full(n, np.nan)
        deltas = np.diff(closes)
        gains = np.where(deltas > 0, deltas, 0)
        losses = np.where(deltas < 0, -deltas, 0)

        avg_gain = np.full(n, np.nan)
        avg_loss = np.full(n, np.nan)
        avg_gain[period] = np.mean(gains[:period])
        avg_loss[period] = np.mean(losses[:period])

        for i in range(period + 1, n):
            avg_gain[i] = (avg_gain[i - 1] * (period - 1) + gains[i - 1]) / period
            avg_loss[i] = (avg_loss[i - 1] * (period - 1) + losses[i - 1]) / period

        rs = np.where(avg_loss > 0, avg_gain / avg_loss, 100)
        rsi = 100 - 100 / (1 + rs)
        return rsi

    @staticmethod
    def calc_bollinger_bands(closes: list[float], period: int = 20,
                              std_mult: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """计算布林带 (upper, mid, lower)。"""
        closes_arr = np.array(closes)
        n = len(closes_arr)
        if n < period:
            return (np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan))

        sma = np.full(n, np.nan)
        upper = np.full(n, np.nan)
        lower = np.full(n, np.nan)

        for i in range(period - 1, n):
            window = closes_arr[i - period + 1:i + 1]
            sma[i] = np.mean(window)
            std = np.std(window)
            upper[i] = sma[i] + std_mult * std
            lower[i] = sma[i] - std_mult * std

        return upper, sma, lower

    def get_indicator_data(self, symbol: str, timeframe: str) -> dict:
        """
        获取指定交易对的技术指标数据。

        Returns:
            {closes, highs, lows, volumes, ema21, atr, adx, rsi,
             bb_upper, bb_mid, bb_lower, timestamps}
        """
        candles = self.get_candles(symbol, timeframe)
        if not candles:
            return {}

        closes = np.array([c.close for c in candles])
        highs = [c.high for c in candles]
        lows = [c.low for c in candles]
        volumes = [c.volume for c in candles]

        ema21 = self.calc_ema(closes.tolist(), 21)
        atr = self.calc_atr(highs, lows, closes.tolist(), 14)
        adx = self.calc_adx(highs, lows, closes.tolist(), 14)
        rsi = self.calc_rsi(closes.tolist(), 14)
        bb_upper, bb_mid, bb_lower = self.calc_bollinger_bands(closes.tolist(), 20, 2.0)

        return {
            "closes": closes,
            "highs": np.array(highs),
            "lows": np.array(lows),
            "volumes": np.array(volumes),
            "ema21": ema21,
            "atr": atr,
            "adx": adx,
            "rsi": rsi,
            "bb_upper": bb_upper,
            "bb_mid": bb_mid,
            "bb_lower": bb_lower,
            "timestamps": np.array([c.timestamp for c in candles]),
        }
