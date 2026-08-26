"""
涅克萨斯融合交易系统 - 市场数据层
负责多交易所实时行情接入、K线数据缓存、Top100涨跌幅轮询
"""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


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


class DataLayer:
    """
    市场数据层
    负责：
    - WebSocket 实时行情接入
    - K线数据缓存 (内存)
    - Top100 涨跌幅定时轮询
    - 技术指标计算
    """

    def __init__(self, config: dict):
        self.config = config
        self.exchange_name = config.get("exchange", {}).get("name", "binance")
        self.timeframes = config.get("data", {}).get("timeframes", ["1m", "5m", "15m", "1h", "4h", "1d"])
        self.max_candles = config.get("data", {}).get("max_candles", 500)

        # K线缓存: {symbol: {timeframe: [OHLCV]}}
        self._candles: dict[str, dict[str, list[OHLCV]]] = defaultdict(lambda: defaultdict(list))
        # 实时行情: {symbol: Ticker}
        self._tickers: dict[str, Ticker] = {}
        # Top100 数据
        self._top100: Optional[Top100Data] = None
        # 运行状态
        self._running = False
        self._exchange = None

    async def start(self):
        """启动数据层"""
        self._running = True
        logger.info(f"DataLayer started for exchange: {self.exchange_name}")

        # 初始化 CCXT 交易所连接
        try:
            import ccxt.async_support as ccxt_async
            exchange_class = getattr(ccxt_async, self.exchange_name)
            self._exchange = exchange_class({
                "enableRateLimit": True,
                "options": {"defaultType": "swap"},
            })
            await self._exchange.load_markets()
            logger.info(f"Connected to {self.exchange_name}, loaded {len(self._exchange.markets)} markets")
        except Exception as e:
            logger.warning(f"CCXT not available or connection failed: {e}. Running in simulation mode.")
            self._exchange = None

    async def stop(self):
        """停止数据层"""
        self._running = False
        if self._exchange:
            await self._exchange.close()
        logger.info("DataLayer stopped")

    # ─── K线数据 ───────────────────────────────────────────

    async def fetch_ohlcv(self, symbol: str, timeframe: str, limit: int = None) -> list[OHLCV]:
        """获取历史K线数据"""
        if limit is None:
            limit = self.max_candles

        if self._exchange:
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
        """生成模拟K线数据 (用于测试)"""
        tf_minutes = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
        minutes = tf_minutes.get(timeframe, 60)
        now = int(time.time() * 1000)
        base_price = 50000.0 if "BTC" in symbol else 3000.0

        candles = []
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
            candles.append(OHLCV(timestamp=ts, open=open_p, high=high_p, low=low_p, close=close_p, volume=volume))
            price = close_p

        self._candles[symbol][timeframe] = candles
        return candles

    def get_candles(self, symbol: str, timeframe: str) -> list[OHLCV]:
        """获取缓存的K线数据"""
        return self._candles.get(symbol, {}).get(timeframe, [])

    def update_candle(self, symbol: str, timeframe: str, candle: OHLCV):
        """更新最新K线"""
        candles = self._candles[symbol][timeframe]
        if candles and candles[-1].timestamp == candle.timestamp:
            candles[-1] = candle
        else:
            candles.append(candle)
            if len(candles) > self.max_candles:
                candles.pop(0)

    # ─── 实时行情 ───────────────────────────────────────────

    async def fetch_ticker(self, symbol: str) -> Optional[Ticker]:
        """获取实时行情"""
        if self._exchange:
            try:
                raw = await self._exchange.fetch_ticker(symbol)
                ticker = Ticker(
                    symbol=symbol,
                    last=raw["last"],
                    bid=raw["bid"],
                    ask=raw["ask"],
                    high_24h=raw["high"],
                    low_24h=raw["low"],
                    volume_24h=raw["baseVolume"] or raw["quoteVolume"],
                    change_24h=raw["percentage"] / 100 if raw.get("percentage") else 0,
                    timestamp=raw["timestamp"],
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
        """获取缓存的实时行情"""
        return self._tickers.get(symbol)

    # ─── Top100 涨跌幅 ──────────────────────────────────────

    async def fetch_top100(self) -> Top100Data:
        """获取 Top100 涨跌幅数据"""
        if self._exchange:
            try:
                tickers = await self._exchange.fetch_tickers()
                # 按成交量排序取前100
                sorted_tickers = sorted(
                    tickers.items(),
                    key=lambda x: x[1].get("quoteVolume", 0) or 0,
                    reverse=True,
                )[:100]

                up_count = 0
                gainers = []
                for sym, t in sorted_tickers:
                    change = (t.get("percentage") or 0) / 100
                    if change > 0:
                        up_count += 1
                    gainers.append({"symbol": sym, "change": change})

                gainers.sort(key=lambda x: x["change"], reverse=True)
                btc_change = next((g["change"] for g in gainers if "BTC" in g["symbol"]), 0)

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
        """获取缓存的 Top100 数据"""
        return self._top100

    # ─── 技术指标计算 ───────────────────────────────────────

    @staticmethod
    def calc_ema(data: list[float], period: int) -> np.ndarray:
        """计算 EMA"""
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
    def calc_atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> np.ndarray:
        """计算 ATR"""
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
    def calc_adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> np.ndarray:
        """计算 ADX"""
        n = len(highs)
        if n < period + 1:
            return np.full(n, np.nan)

        tr = np.zeros(n)
        plus_dm = np.zeros(n)
        minus_dm = np.zeros(n)

        for i in range(1, n):
            tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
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
        """计算 RSI"""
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
    def calc_bollinger_bands(closes: list[float], period: int = 20, std_mult: float = 2.0):
        """计算布林带"""
        closes_arr = np.array(closes)
        n = len(closes_arr)
        if n < period:
            return np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)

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
        获取指定交易对的技术指标数据
        返回: {closes, highs, lows, volumes, ema21, atr, adx, rsi, bb_upper, bb_mid, bb_lower}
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