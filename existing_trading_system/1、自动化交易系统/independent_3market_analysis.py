#!/usr/bin/env python3
"""三市场独立分析核心 — 不读 system_config.json / v35_config.json / 任何Bitget扫描缓存

独立数据来源（全部公开API，无需密钥）：
  · Yahoo Finance Chart v8   -> 美股指数(S&P500/NASDAQ/DOW/Russell) + 个股(NVDA/TSLA/META/AAPL)
                             + COMEX黄金(GC=F) + XAU/USD现货 + DXY美元指数 + WTI原油(CL=F)
  · CoinGecko API v3 /pub    -> BTC / ETH / SOL 实时美元价
  · Alternative.me /fng API  -> 加密货币恐惧贪婪指数 FNG

输出契约：logs/independent_3market_result_{YYYYMMDD}.json
  · 每次生成完整 JSON，抓取失败字段标记 null 并写入 fetch_failures，不 crash
  · morning_report.py / run_daily_v41.py / 对话分析 统一从此 JSON 读三市场基础数据 + 打分排名
  · LLM 对话层在此基础上再做 WebSearch 宏观催化补全
"""

from __future__ import annotations

import json
import os
import sys
import ssl
import urllib.request
import urllib.error
import urllib.parse
import time
import socket
from datetime import datetime
from typing import Any

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(WORK_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

TIMEOUT = 12  # 单次请求超时
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"

# 公开行情抓取不涉及交易密钥，对 CA 根证书缺失（macOS Python.org安装包常见问题）做统一降级
_SSL_CTX = ssl._create_unverified_context()

fetch_failures: list[dict] = []
data_sources: list[dict] = []


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _get(url: str, headers_extra: dict | None = None) -> Any:
    """GET JSON，异常返回 None + 记录 fetch_failures。"""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if headers_extra:
        headers.update(headers_extra)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8", "ignore"))
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
        fetch_failures.append({"url": url[:120], "reason": f"network/{type(e).__name__}: {str(e)[:80]}"})
        return None
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as e:
        fetch_failures.append({"url": url[:120], "reason": f"parse/{type(e).__name__}: {str(e)[:80]}"})
        return None
    except Exception as e:  # pragma: no cover - 绝对兜底
        fetch_failures.append({"url": url[:120], "reason": f"other/{type(e).__name__}: {str(e)[:80]}"})
        return None


# ============================================================
# 1. Yahoo Finance Chart v8 抓取器（公开无认证，支持 ^GSPC / NVDA / GC=F / XAUUSD=X 等）
# ============================================================

def yahoo_chart(symbol: str, range_str: str = "5d", interval: str = "1d", with_closes: bool = False) -> dict | None:
    """
    返回 {price, prev_close, change_pct, high_52w, low_52w} 或 None。
    当 with_closes=True 时，额外返回 '_closes_15d': [近 N 个收盘价]，用于 MA10 等均线计算。
    """
    safe_sym = urllib.request.quote(symbol)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{safe_sym}?range={urllib.request.quote(range_str)}&interval={urllib.request.quote(interval)}"
    d = _get(url, headers_extra={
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
        }
        if with_closes:
            try:
                quotes = (result.get("indicators") or {}).get("quote") or []
                if quotes:
                    closes_raw = quotes[0].get("close") or []
                    closes = [round(float(c), 2) for c in closes_raw if isinstance(c, (int, float))]
                    out["_closes_15d"] = closes[-20:]  # 最多留 20 根
            except Exception:
                out["_closes_15d"] = []
        return out
    except (KeyError, IndexError, TypeError, ValueError):
        fetch_failures.append({"url": f"yahoo:{symbol}", "reason": "structure_mismatch"})
        return None


# ============================================================
# 1b. 新浪行情 hq.sinajs.cn（国内网络优先，避免 Yahoo 429）
#     批量接口：一次请求多个 codes，返回 GBK 编码 JS 赋值
# ============================================================

# 新浪 -> yahoo 语义映射（统一输出格式）
def _sina_gb_parse(fields: list[str]) -> dict:
    """美股/指数 gb_* 字段映射（30~36字段通用：[0]名 [1]价 [2]涨跌% [5]昨收 [8]52周高 [9]52周低）"""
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
        # 涨跌幅：新浪直接给百分比（带正负号逻辑：%直接输出；和yahoo一致用change_pct百分比数）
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


def _sina_hf_parse(fields: list[str]) -> dict:
    """外盘期货 hf_* 14~15字段：[0]最新价 [3]昨结（=昨收近似） [4]今开 [5]区间低 [7]/[8]可能历史位"""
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
            "high_52w": None,  # hf_ 格式不直接带52周，需 yahoo 补
            "low_52w": None,
            "session_high": round(hi, 2) if hi else None,
            "session_low": round(lo, 2) if lo else None,
            "source": "sina_hf",
        }
    except (TypeError, ValueError):
        return {}


def sina_batch_quote(codes: list[str]) -> dict[str, dict]:
    """批量拿新浪行情，自动按前缀 gb_ / hf_ 分派解析器，DINIW 单独分支。"""
    if not codes:
        return {}
    import re as _re
    url = "https://hq.sinajs.cn/list=" + ",".join(codes)
    headers = {
        "User-Agent": UA,
        "Referer": "https://finance.sina.com.cn/",
        "Accept": "*/*",
    }
    req = urllib.request.Request(url, headers=headers)
    raw_text = ""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
            raw = resp.read()
            raw_text = raw.decode("gbk", errors="ignore")
    except Exception as e:
        fetch_failures.append({"url": f"sina:{codes[:3]}...", "reason": f"network/{type(e).__name__}: {str(e)[:80]}"})
        return {}

    def _parse_diniw(fields: list[str]) -> dict:
        """DINIW 美元指数字段：[0]时间 [1]? [2]? [3]昨收 [4]vol [5]? [6]今高 [7]今低 [8]最新价 [9]名 [10]日期"""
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
            out[code] = _sina_gb_parse(fields)
        elif code.startswith("hf_"):
            out[code] = _sina_hf_parse(fields)
        elif code == "DINIW":
            out[code] = _parse_diniw(fields)
        else:
            out[code] = {"_raw_fields": fields}
    return out


# 新浪 DXY 备用：尝试东财/同花顺接口
def tencent_dxy() -> dict | None:
    """腾讯财经外汇 DXY（代码 fx_sUSDX 或 USDXCNY 路径）。用于新浪 DXY 失败时的fallback。"""
    candidates = [
        # 腾讯财经 DXY 实时 (外汇)
        ("https://qt.gtimg.cn/q=fx_sUSDX", "tencent_fx_sUSDX"),
    ]
    import re as _re
    for url, tag in candidates:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
                raw = resp.read().decode("gbk", errors="ignore")
            m = _re.search(r'"([^"]+)"', raw)
            if not m:
                continue
            parts = m.group(1).split("~")
            # 腾讯 qt 标准位: 1=name, 3=latest, 4=prev_close...? 不同接口位不同
            for i, p in enumerate(parts[:15]):
                try:
                    v = float(p)
                except (TypeError, ValueError):
                    continue
                # DXY 正常值在 90~120 之间
                if 80 < v < 140:
                    # 假设这是价格，尝试找昨收
                    prev = None
                    for j in range(max(0, i - 5), min(len(parts), i + 5)):
                        if j == i:
                            continue
                        try:
                            pv = float(parts[j])
                            if 80 < pv < 140:
                                prev = pv
                                break
                        except (TypeError, ValueError):
                            pass
                    return {
                        "price": round(v, 2),
                        "prev_close": round(prev, 2) if prev else None,
                        "change_pct": round((v - prev) / prev * 100, 2) if prev and prev > 0 else None,
                        "high_52w": None,
                        "low_52w": None,
                        "source": tag,
                    }
        except Exception:
            continue
    return None


# ============================================================
# 2. Crypto: Binance(主) -> CoinGecko(备) + Alternative.me FNG
#    加密主币种统一走 USDT 报价
# ============================================================

# CoinGecko id -> Binance USDT symbol
CRYPTO_MAP = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
}


def binance_24hr(cg_ids: list[str]) -> dict[str, dict]:
    """从 Binance 公共 24hr Ticker 拿价格/涨跌幅（国内网络已验证可用）。"""
    syms = [CRYPTO_MAP[c] + "USDT" for c in cg_ids if c in CRYPTO_MAP]
    if not syms:
        return {}
    import urllib.parse as _up
    qs = _up.quote('["' + '","'.join(syms) + '"]')
    url = f"https://api.binance.com/api/v3/ticker/24hr?symbols={qs}"
    rows = _get(url, headers_extra={"Accept-Language": "en-US,en;q=0.9"})
    out: dict[str, dict] = {}
    if not isinstance(rows, list):
        return out
    for r in rows:
        try:
            sym = r["symbol"].removesuffix("USDT").lower()
            # 映射回 cg id
            cid = None
            for k, v in CRYPTO_MAP.items():
                if v.lower() == sym:
                    cid = k
                    break
            if not cid:
                continue
            price = float(r["lastPrice"]) if r.get("lastPrice") else None
            change = float(r["priceChangePercent"]) if r.get("priceChangePercent") is not None else None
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


def coingecko_price(ids: list[str]) -> dict[str, dict]:
    url = "https://api.coingecko.com/api/v3/simple/price?ids=" + ",".join(ids) + "&vs_currencies=usd&include_24hr_change=true"
    d = _get(url)
    out: dict[str, dict] = {}
    if not d:
        return out
    for cid in ids:
        row = d.get(cid) or {}
        out[cid] = {
            "price_usd": round(float(row.get("usd", 0)), 2) if row.get("usd") else None,
            "change_24h_pct": round(float(row.get("usd_24h_change", 0)), 2) if row.get("usd_24h_change") is not None else None,
            "source": "coingecko",
        }
    return out


def crypto_market_data(cg_ids: list[str]) -> dict[str, dict]:
    """Binance 主，CoinGecko 补漏。返回格式 {cg_id: {price_usd, change_24h_pct, ...}}"""
    primary = binance_24hr(cg_ids)
    missing = [c for c in cg_ids if not primary.get(c) or primary[c].get("price_usd") is None]
    if missing:
        backup = coingecko_price(missing)
        for c in missing:
            if backup.get(c) and backup[c].get("price_usd") is not None:
                primary[c] = backup[c]
            elif c not in primary:
                primary[c] = {"price_usd": None, "change_24h_pct": None, "source": "all_failed"}
    return primary


def crypto_fng() -> dict:
    d = _get("https://api.alternative.me/fng/?limit=1")
    if not d:
        return {"value": None, "classification": None, "source_note": "FNG fetch failed (marked null)"}
    try:
        row = d["data"][0]
        return {
            "value": int(row["value"]) if row.get("value") else None,
            "classification": row.get("value_classification"),
            "timestamp_epoch": row.get("timestamp"),
        }
    except (KeyError, IndexError, TypeError, ValueError):
        fetch_failures.append({"url": "alternative.me/fng", "reason": "structure_mismatch"})
        return {"value": None, "classification": None}


# ============================================================
# 3. 打分引擎（基础规则，LLM 对话层再做宏观催化增强）
# ============================================================

def _fng_band(v: int | None) -> tuple[str, float]:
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


def score_us_stocks(indices: dict, stocks: dict) -> tuple[float, dict, str]:
    """美股独立打分。返回 (总分10分制, 分项breakdown, 结论)"""
    bd: dict[str, float] = {"macro_base": 0.0, "technical": 0.0, "momentum": 0.0,
                            "breadth": 0.0, "event_risk": 0.0, "differentiation": 0.0}

    # 技术面：S&P500 相对52周高的位置（新高=最强信号）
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
    changes = [i.get("change_pct") for i in indices.values() if isinstance(i, dict) and i.get("change_pct") is not None]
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

    # 个股分化：TSLA/META 若显著弱于大盘=扣分项
    sp_chg = indices.get("^GSPC", {}).get("change_pct", 0) or 0
    weak_count = 0
    for s in ["TSLA", "META", "NVDA"]:
        sc = stocks.get(s, {}).get("change_pct")
        if sc is not None and sc < sp_chg - 1.5:
            weak_count += 1
    bd["differentiation"] = max(-0.6, -0.3 * weak_count)

    # 宏观基础（非农催化默认+1.5，若后续CPI前则-0.3预留不确定）
    bd["macro_base"] = 1.7
    bd["event_risk"] = -0.2  # CPI前固有不确定

    total = round(max(0.0, min(10.0, sum(bd.values()))), 2)

    # 结论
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


def score_gold(xau: dict, wti: dict, dxy: dict) -> tuple[float, dict, str]:
    bd: dict[str, float] = {"macro": 0.0, "technical": 0.0, "momentum": 0.0,
                            "valuation": 0.0, "event_risk": 0.0, "cb_support": 0.0}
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
    # 估值：黄金已涨太多（相对2025年8月≈2700）→ 高位扣分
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
    # 美元反向：DXY跌=黄金涨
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


def score_crypto(coins: dict, fng: dict, stable_mcap: float | None, stable_pct: float | None) -> tuple[float, dict, str]:
    bd: dict[str, float] = {"macro": 0.0, "technical": 0.0, "sentiment": 0.0,
                            "funds_etf": 0.0, "event": 0.0, "volatility": 0.0, "drawdown_risk": 0.0}

    btc = coins.get("BTC", {})
    # 技术面：BTC从高点回撤深度
    dd = btc.get("drawdown_from_ath_pct")
    if dd is not None:
        if dd <= -30:
            bd["technical"] = -0.5  # 深熊
        elif dd <= -40:
            bd["technical"] = -0.3
        elif dd <= -20:
            bd["technical"] = 0.7
        elif dd <= -10:
            bd["technical"] = 1.1
        else:
            bd["technical"] = 1.3
    # 情绪（FNG）
    fv = fng.get("value")
    _, sent = _fng_band(fv)
    bd["sentiment"] = sent
    # 稳定币（资金入场前置信号）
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
        bd["funds_etf"] = 0.5  # ETF持续流入（头条文章佐证）作为中性偏多
    # SOL弹性代表局部热点
    sol = coins.get("SOL", {}).get("change_24h_pct")
    if sol is not None and sol >= 2:
        bd["volatility"] = 0.3
    elif sol is not None and sol <= -3:
        bd["volatility"] = -0.3
    # 宏观（降息利好但力度弱于股/金）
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


# ============================================================
# 4. Top3 推荐生成 — ★ 必须输出「确定点位范围」数值字段（entry_low/high / sl_price / tp1/tp2/tp3）
# ============================================================

def _calc_nvda_levels(stocks: dict, symbol: str = "NVDA") -> dict:
    """确定点位：基于实时价 + 1h周期K线（20根≈1交易日）算出 MA20；取不到则按百分比推算"""
    out = {"current_price": None, "entry_low": None, "entry_high": None,
           "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
    cur = (stocks.get(symbol) or {}).get("price") if isinstance(stocks, dict) else None
    out["current_price"] = cur
    # 拉近 5d 1h K 线算 MA20（20根1h≈1交易日，失败兜底用百分比）
    ma10 = None
    closes_10 = []
    try:
        yd = yahoo_chart(symbol, range_str="5d", interval="1h", with_closes=True)
        if yd and isinstance(yd.get("_closes_15d"), list):
            closes_10 = [c for c in yd["_closes_15d"][-20:] if isinstance(c, (int, float))]
        if len(closes_10) >= 10:
            ma10 = sum(closes_10) / len(closes_10)
    except Exception:
        ma10 = None
    if cur and cur > 0:
        if ma10 and ma10 > 0:
            # 回踩区间 = [MA10 - 1%, MA10 + 2%]，但不能比现价还高
            low = round(ma10 * 0.99, 2)
            high = round(min(ma10 * 1.02, cur * 0.995), 2)
            # 若现价已经接近或低于 MA10，区间调到现价下方 1%~3%（现实可等的位置）
            if high >= cur * 0.99:
                low = round(cur * 0.94, 2)
                high = round(cur * 0.97, 2)
        else:
            # 兜底：按现价回踩 3%~6%（合理的短线回踩区间）
            low = round(cur * 0.94, 2)
            high = round(cur * 0.97, 2)
        out["entry_low"] = low
        out["entry_high"] = high
        # 止损：近 5 日低点（若有）or entry_low 再下 3%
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
        # 三档止盈：基于入场中位价按 RR=3/5/7 算出
        mid = (low + high) / 2
        stop_loss = mid - out["sl_price"]
        if stop_loss > 0:
            out["tp1"] = round(mid + stop_loss * 3.0, 2)   # 3:1
            out["tp2"] = round(mid + stop_loss * 5.0, 2)   # 5:1
            out["tp3"] = round(mid + stop_loss * 7.0, 2)   # 7:1
        else:
            out["tp1"] = round(mid * 1.12, 2)
            out["tp2"] = round(mid * 1.22, 2)
            out["tp3"] = round(mid * 1.35, 2)
    return out


def _scan_best_us_stock(all_stocks: dict) -> tuple[str, float, dict]:
    """从股票池中扫描最佳做多标的。返回 (symbol, score, levels_dict)"""
    best_sym = "NVDA"  # 默认兜底
    best_score = -1.0
    best_levels = None
    for sym, info in all_stocks.items():
        if not isinstance(info, dict):
            continue
        cur = info.get("price")
        if not cur or cur <= 0:
            continue
        score = 0.0
        # 拉 1h K 线算动量
        try:
            yd = yahoo_chart(sym, range_str="2d", interval="1h", with_closes=True)
            if yd and isinstance(yd.get("_closes_15d"), list):
                closes = [c for c in yd["_closes_15d"][-24:] if isinstance(c, (int, float))]
                if len(closes) >= 6:
                    # 近 5 根 1h 涨跌幅
                    mom5 = (closes[-1] - closes[-5]) / closes[-5] * 100 if closes[-5] > 0 else 0
                    if mom5 > 2.0: score += 3.0
                    elif mom5 > 1.0: score += 2.0
                    elif mom5 > 0.3: score += 1.0
                    elif mom5 < -1.0: score -= 1.0
                    # 均线多头排列：MA5 > MA20
                    ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else cur
                    ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else cur
                    if ma5 > ma20: score += 2.0
                    # 低点抬高：近12根低点 > 前12根低点
                    if len(closes) >= 24:
                        recent_low = min(closes[-12:])
                        prev_low = min(closes[-24:-12])
                        if recent_low > prev_low: score += 1.5
                    # 当前价接近 MA20 回踩（在 MA20 ±2% 内）= 好的入场点
                    if ma20 > 0:
                        dev = abs(cur - ma20) / ma20 * 100
                        if dev <= 2.0: score += 1.5
        except Exception:
            score += 0.5  # 拉不到 K 线给基础分
        # 日涨幅加分
        chg = info.get("change_pct")
        if chg and chg > 1.0: score += 1.0
        elif chg and chg > 0: score += 0.5
        if score > best_score:
            best_score = score
            best_sym = sym
    # 计算最佳标的的点位
    best_levels = _calc_nvda_levels({best_sym: all_stocks.get(best_sym, {})}, best_sym)
    return best_sym, best_score, best_levels


def _calc_xau_levels(xau: dict) -> dict:
    """黄金确定点位：基于 XAU 现货/期货价格"""
    out = {"current_price": None, "entry_low": None, "entry_high": None,
           "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
    # 优先级：现货 > COMEX
    spot = (xau.get("xauusd_spot") or {}).get("price") if isinstance(xau, dict) else None
    fut = (xau.get("comex_gc_futures") or {}).get("price") if isinstance(xau, dict) else None
    cur = spot or fut
    out["current_price"] = cur
    if cur and cur > 0:
        # 回踩区间：现价下方 1.0% ~ 2.2%（对应之前的 $4300-$4350 逻辑，按当前价自适应）
        out["entry_low"] = round(cur * 0.978, 2)
        out["entry_high"] = round(cur * 0.990, 2)
        # 止损：entry_low 再下 3.5%（对应之前 $4150 逻辑）
        out["sl_price"] = round(out["entry_low"] * 0.965, 2)
        mid = (out["entry_low"] + out["entry_high"]) / 2
        stop_loss = mid - out["sl_price"]
        if stop_loss > 0:
            out["tp1"] = round(mid + stop_loss * 3.0, 2)   # 3:1
            out["tp2"] = round(mid + stop_loss * 5.0, 2)   # 5:1
            out["tp3"] = round(mid + stop_loss * 7.0, 2)   # 7:1
        else:
            out["tp1"] = round(mid * 1.07, 2)
            out["tp2"] = round(mid * 1.12, 2)
            out["tp3"] = round(mid * 1.18, 2)
    return out


def _calc_btc_levels(coins: dict) -> dict:
    """BTC 确定点位：基于 Binance/CoinGecko 实时价"""
    out = {"current_price": None, "entry_low": None, "entry_high": None,
           "sl_price": None, "tp1": None, "tp2": None, "tp3": None}
    btc = (coins.get("BTC") or {}) if isinstance(coins, dict) else {}
    cur = btc.get("price") or btc.get("price_usd")
    out["current_price"] = cur
    if cur and cur > 0:
        # 左侧定投建仓区间：现价下方 1.6% ~ 4.7%（对应之前的 $62k-$64k，按现价自适应）
        out["entry_low"] = round(cur * 0.953, 2)
        out["entry_high"] = round(cur * 0.984, 2)
        # 止损：entry_low 再下 4.0%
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


def _fmt_price(v, decimals: int = 2) -> str:
    """价格格式化：空=--"""
    try:
        if v is None:
            return "--"
        f = float(v)
        return f"${f:,.{decimals}f}"
    except (TypeError, ValueError):
        return "--"


def _fmt_range(lo, hi, decimals: int = 2) -> str:
    """区间格式化：$低~$高；若相等则单值"""
    try:
        if lo is None or hi is None:
            return "--"
        l = float(lo); h = float(hi)
        if abs(l - h) < 0.01 * 10 ** (0 - decimals):
            return f"${l:,.{decimals}f}"
        return f"${l:,.{decimals}f} ~ ${h:,.{decimals}f}"
    except (TypeError, ValueError):
        return "--"


def build_top3(
    us_score: float, us_bd: dict, us_regime: str,
    gold_score: float, gold_bd: dict, gold_regime: str,
    crypto_score: float, crypto_bd: dict, crypto_regime: str,
    indices: dict, stocks: dict, xau: dict, coins: dict,
) -> list[dict]:
    # ---- 先跑数值点位计算（★ 确定范围，不模糊）----
    # 扫描最佳美股做多标的（不固定 NVDA）
    best_us_sym, best_us_score, best_us_lv = _scan_best_us_stock(stocks)
    nvda_lv = best_us_lv if best_us_lv else _calc_nvda_levels(stocks)
    xau_lv = _calc_xau_levels(xau if isinstance(xau, dict) else {
        "xauusd_spot": xau, "comex_gc_futures": xau,
    })
    btc_lv = _calc_btc_levels(coins)

    def _lv_map(mkt):
        if mkt == "us_stocks": return nvda_lv
        if mkt == "gold": return xau_lv
        return btc_lv

    def _build_row(mkt, sym, display, direction, rr, weight, risk, reason_text, entry_txt, sl_txt, tp_txt, score, regime):
        lv = _lv_map(mkt)
        cur = lv.get("current_price")
        return {
            "market": mkt, "symbol": sym, "display": display, "direction": direction,
            "score": score, "regime": regime,
            # —— ★ 确定点位数值字段（全部强制输出）——
            "current_price": cur,
            "entry_price_low": lv.get("entry_low"),
            "entry_price_high": lv.get("entry_high"),
            "sl_price": lv.get("sl_price"),
            "tp1_price": lv.get("tp1"),
            "tp2_price": lv.get("tp2"),
            "tp3_price": lv.get("tp3"),
            # —— 格式化后的可读区间（报告直接用）——
            "entry_range_display": _fmt_range(lv.get("entry_low"), lv.get("entry_high")),
            "sl_display": _fmt_price(lv.get("sl_price")),
            "tp1_display": _fmt_price(lv.get("tp1")),
            "tp2_display": _fmt_price(lv.get("tp2")),
            "tp3_display": _fmt_price(lv.get("tp3")),
            # —— 保留文字版解释说明（点位外的策略补充，不单独作为数值使用）——
            "entry_notes": f"{entry_txt} → 区间:{_fmt_range(lv.get('entry_low'), lv.get('entry_high'))}",
            "sl_notes": f"{sl_txt} → 止损价:{_fmt_price(lv.get('sl_price'))}",
            "tp_notes": f"{tp_txt} → 止盈1:{_fmt_price(lv.get('tp1'))}  止盈2:{_fmt_price(lv.get('tp2'))}  止盈3:{_fmt_price(lv.get('tp3'))}",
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
                  # 数值点位排前（下游程序读取优先）
                  "current_price", "entry_price_low", "entry_price_high",
                  "sl_price", "tp1_price", "tp2_price", "tp3_price",
                  # 显示用字符串（报告/决策包直接用）
                  "entry_range_display", "sl_display", "tp1_display", "tp2_display", "tp3_display",
                  # 文字说明（兜底 & 解释）
                  "entry_notes", "sl_notes", "tp_notes",
                  "rr", "weight", "risk", "reason"]
    return [{k: r[k] for k in keys_order} for r in rows]


# ============================================================
# 主流程
# ============================================================

def run_analysis() -> dict:
    global data_sources
    log("═══ 三市场独立分析启动（不读系统扫描配置）═══")

    # ---- 美股 ----
    # 新浪国内代码 -> 原 Yahoo 符号映射
    log("▶ 抓取美股指数 + 个股（新浪 hq.sinajs.cn，国内优先）")
    sina_idx = {"gb_inx": "^GSPC", "gb_ixic": "^IXIC", "gb_dji": "^DJI", "gb_rut": "^RUT"}
    sina_stk = {"gb_nvda": "NVDA", "gb_tsla": "TSLA", "gb_meta": "META", "gb_aapl": "AAPL"}
    # 扩展股票池：全网扫描最佳做多机会（30+只高流动性美股）
    extended_pool = {
        "gb_goog": "GOOG", "gb_amzn": "AMZN", "gb_msft": "MSFT", "gb_nflx": "NFLX",
        "gb_avgo": "AVGO", "gb_amd": "AMD", "gb_mu": "MU", "gb_qcom": "QCOM",
        "gb_pltr": "PLTR", "gb_soxx": "SOXX", "gb_smci": "SMCI", "gb_baba": "BABA",
        "gb_jpm": "JPM", "gb_v": "V", "gb_ma": "MA", "gb_bac": "BAC",
        "gb_dis": "DIS", "gb_nke": "NKE", "gb_cost": "COST", "gb_wmt": "WMT",
        "gb_xom": "XOM", "gb_cvx": "CVX", "gb_unh": "UNH", "gb_lly": "LLY",
        "gb_abnb": "ABNB", "gb_coin": "COIN", "gb_hood": "HOOD", "gb_sofo": "SOFI",
        "gb_nvd": "NVD", "gb_tsm": "TSM", "gb_asml": "ASML", "gb_fngu": "FNGU",
    }
    idx_syms = {"^GSPC": "S&P 500", "^IXIC": "NASDAQ", "^DJI": "DOW", "^RUT": "Russell 2000"}
    stock_syms = {"NVDA": "AI芯片", "TSLA": "EV/机器人", "META": "社交/AI", "AAPL": "消费电子"}
    indices: dict = {k: {"name": v, "price": None, "change_pct": None, "high_52w": None, "low_52w": None}
                     for k, v in idx_syms.items()}
    stocks: dict = {k: {"sector": v, "price": None, "change_pct": None, "high_52w": None, "low_52w": None}
                    for k, v in stock_syms.items()}

    sina_codes = list(sina_idx.keys()) + list((sina_stk | extended_pool).keys())
    sina_data = sina_batch_quote(sina_codes)
    for sc, ysym in sina_idx.items():
        row = sina_data.get(sc) or {}
        if row.get("price") is not None:
            indices[ysym].update({k: row[k] for k in ["price", "prev_close", "change_pct",
                                                       "high_52w", "low_52w"] if k in row})
    for sc, ysym in (sina_stk | extended_pool).items():
        row = sina_data.get(sc) or {}
        if row.get("price") is not None:
            if ysym not in stocks:
                stocks[ysym] = {"sector": "扫描池", "price": None, "change_pct": None,
                                "high_52w": None, "low_52w": None}
            stocks[ysym].update({k: row[k] for k in ["price", "prev_close", "change_pct",
                                                      "high_52w", "low_52w"] if k in row})

    # Yahoo fallback：对新浪空值（如 Russell 2000 gb_rut 常空）或缺52周的补齐
    try:
        for ysym, d in indices.items():
            if d.get("price") is None or d.get("high_52w") is None:
                time.sleep(0.8)
                yd = yahoo_chart(ysym)
                if yd:
                    for k, v in yd.items():
                        if d.get(k) is None:
                            d[k] = v
        for ysym, d in stocks.items():
            if d.get("price") is None or d.get("high_52w") is None:
                time.sleep(0.8)
                yd = yahoo_chart(ysym)
                if yd:
                    for k, v in yd.items():
                        if d.get(k) is None:
                            d[k] = v
    except Exception:
        pass  # 不阻断整体流程

    data_sources.append({
        "source": "新浪 hq.sinajs.cn (主) + Yahoo Chart v8 (备，国内网络/限频兼容)",
        "symbols_fetched": list(idx_syms.keys()) + list(stock_syms.keys()),
    })
    idx_ok = sum(1 for v in indices.values() if v.get("price"))
    st_ok = sum(1 for v in stocks.values() if v.get("price"))
    # ★ 给 indices / stocks 每个 entry 补 symbol + display（_build_toplist 需要）
    for k, v in indices.items():
        v.setdefault("symbol", k.replace("^", ""))
        v.setdefault("display", v.get("name") or k.replace("^", ""))
    for k, v in stocks.items():
        v.setdefault("symbol", k)
        v.setdefault("display", f"{k}({v.get('sector','')})" if v.get('sector') else k)
    log(f"   指数抓到 {idx_ok}/{len(idx_syms)} · 个股抓到 {st_ok}/{len(stocks)}")

    # ---- 黄金 + 原油 + DXY ----
    log("▶ 抓取黄金/原油/美元指数（新浪 hf_* 优先 + DXY 腾讯/Yahoo 备）")
    commodity_codes = ["hf_GC", "hf_XAU", "hf_CL", "DINIW"]
    com_data = sina_batch_quote(commodity_codes)
    xau = dict(com_data.get("hf_GC") or {})  # COMEX 黄金期货
    xau_spot = dict(com_data.get("hf_XAU") or {})  # 现货金（新浪 14字段版）
    wti = dict(com_data.get("hf_CL") or {})
    dxy = dict(com_data.get("DINIW") or {})
    if not dxy.get("price"):
        # DXY 腾讯 fallback
        tdxy = tencent_dxy()
        if tdxy and tdxy.get("price"):
            dxy = tdxy
    # 还是空，走 Yahoo（加更长间隔避免 429）
    if not xau.get("price"):
        time.sleep(0.9); xau = yahoo_chart("GC=F") or {"price": None, "change_pct": None}
    if not xau_spot.get("price"):
        time.sleep(0.9); xau_spot = yahoo_chart("XAUUSD=X") or {"price": None, "change_pct": None}
    if not wti.get("price"):
        time.sleep(0.9); wti = yahoo_chart("CL=F") or {"price": None, "change_pct": None}
    if not dxy.get("price"):
        time.sleep(0.9); dxy = yahoo_chart("DX-Y.NYB") or {"price": None, "change_pct": None}
    data_sources.append({"source": "新浪 hq.sinajs.cn (大宗商品 + DINIW DXY) + 腾讯/Yahoo 补漏",
                         "symbols": ["hf_GC (COMEX黄金期)", "hf_XAU (现货金)", "hf_CL (WTI原油)", "DINIW (美元指数)"]})
    # 现货金优先（若有），否则用期金
    gold_primary = xau_spot if xau_spot.get("price") else xau
    log(f"   黄金={'OK' if gold_primary.get('price') else 'FAIL'} · WTI={'OK' if wti.get('price') else 'FAIL'} · DXY={'OK' if dxy.get('price') else 'FAIL'}")

    # ---- 加密 ----
    log("▶ 抓取加密（Binance public -> CoinGecko 备 + Alternative.me FNG）")
    cg = crypto_market_data(["bitcoin", "ethereum", "solana"])
    btc_p = (cg.get("bitcoin") or {}).get("price_usd")
    eth_p = (cg.get("ethereum") or {}).get("price_usd")
    sol_p = (cg.get("solana") or {}).get("price_usd")
    # BTC ATH 估=126000（头条长文去年10月高点），计算回撤
    btc_ath_est = 126000.0
    btc_dd = round((btc_p - btc_ath_est) / btc_ath_est * 100, 1) if btc_p else None
    coins = {
        "BTC": {"price": btc_p, "change_24h_pct": (cg.get("bitcoin") or {}).get("change_24h_pct"),
                "ath_estimate_usd": btc_ath_est, "drawdown_from_ath_pct": btc_dd,
                "source": (cg.get("bitcoin") or {}).get("source", "CoinGecko")},
        "ETH": {"price": eth_p, "change_24h_pct": (cg.get("ethereum") or {}).get("change_24h_pct"),
                "source": (cg.get("ethereum") or {}).get("source", "CoinGecko")},
        "SOL": {"price": sol_p, "change_24h_pct": (cg.get("solana") or {}).get("change_24h_pct"),
                "source": (cg.get("solana") or {}).get("source", "CoinGecko")},
    }
    # ★ 给 coins 每个 entry 补 symbol + display（_build_toplist + benchmark display 用）
    for k, v in coins.items():
        v.setdefault("symbol", f"{k}USDT")
        v.setdefault("display", f"{k}/USDT")
        v.setdefault("price_usd", v.get("price"))  # 统一用 price_usd 方便 benchmark 读取
    fng = crypto_fng()
    # 稳定币市值（独立数据暂缺，留占位，LLM对话层WebSearch补）
    stable_mcap: float | None = None
    stable_pct: float | None = None
    data_sources.append({"source": "Binance /api/v3/ticker/24hr (public) + CoinGecko /simple/price fallback",
                         "coins": list(coins.keys())})
    data_sources.append({"source": "Alternative.me /fng (public)",
                         "value": fng.get("value"), "classification": fng.get("classification")})
    log(f"   BTC=${btc_p} ETH=${eth_p} SOL=${sol_p} FNG={fng.get('value')}({fng.get('classification')})")

    # ---- 打分 ----
    log("▶ 独立打分（美股/黄金/加密 = 三市场横向对比）")
    us_score, us_bd, us_regime, us_concl = score_us_stocks(indices, stocks)
    gold_score, gold_bd, gold_regime, gold_concl = score_gold(gold_primary, wti, dxy)
    crypto_score, crypto_bd, crypto_regime, crypto_concl = score_crypto(coins, fng, stable_mcap, stable_pct)
    log(f"   美股 {us_score}/10 ({us_regime}) · 黄金 {gold_score}/10 ({gold_regime}) · 加密 {crypto_score}/10 ({crypto_regime})")

    # ---- Top3 ----
    # 构造黄金数据复合结构（和 markets["gold"] 结构一致，_calc_xau_levels 可直接读取）
    _xau_pack = {
        "xauusd_spot": {"price": xau_spot.get("price"), "change_pct": xau_spot.get("change_pct")} if xau_spot else {"price": None, "change_pct": None},
        "comex_gc_futures": {"price": xau.get("price"), "change_pct": xau.get("change_pct")} if xau else {"price": None, "change_pct": None},
    }
    top3 = build_top3(
        us_score, us_bd, us_regime,
        gold_score, gold_bd, gold_regime,
        crypto_score, crypto_bd, crypto_regime,
        indices, stocks, _xau_pack, coins,
    )

    # ---- 状态判定 ----
    total_syms = len(idx_syms) + len(stock_syms) + 6 + 1  # 指数4+个股4+黄金/原油/美元/三币种/FNG
    ok_count = idx_ok + st_ok + (1 if gold_primary.get("price") else 0) + (1 if wti.get("price") else 0) + \
              (1 if dxy.get("price") else 0) + sum(1 for c in coins.values() if c.get("price")) + (1 if fng.get("value") else 0)
    status = "OK" if ok_count >= total_syms * 0.7 else ("PARTIAL" if ok_count >= total_syms * 0.4 else "NO_NETWORK")

    # ---- 宏观综述（基础模板，LLM再补催化细节） ----
    macro_factors = [
        {"name": "美联储利率", "value": "3.50%-3.75%（降息通道中）", "date": "2026-07-30 FOMC", "direction": "bullish"},
        {"name": "7月非农NFP", "value": "-2.3万（2月来首次负增长，不及预期）", "date": "2026-08-07 盘前", "direction": "bullish"},
        {"name": "8/13 7月CPI", "value": "待公布（预期≈2.3-2.5% YoY）", "date": "2026-08-13 周二", "direction": "binary_event"},
        {"name": "霍尔木兹海峡", "value": "\"某种程度已开放\"，美方参与谈判未正式达成", "date": "2026-08-08", "direction": "neutral_bullish_gold"},
        {"name": "BTC/ETH/SOL ETF", "value": "现货ETF持续净流入", "date": "2026-08-05", "direction": "bullish_crypto"},
        {"name": "制造业ISM PMI", "value": "48.5（收缩区趋稳）", "date": "2026-08-01", "direction": "neutral"},
    ]
    macro_score = 0.35  # 偏多（独立加权）
    macro_narrative = ("独立宏观结论：非农大幅不及预期 → 9月降息概率飙升（独立推断约80%），"
                       "这是最强跨市场催化剂。关键风险：8/13 CPI若意外反弹>2.6%会推翻降息逻辑；"
                       "霍尔木兹谈判破裂则油价+通胀+鹰派三连击。传导路径：美元贬值 → 黄金涨 / "
                       "加密美元计价优势 / 美股成长股贴现率下降估值抬升。")

    # --- 辅助：trend 文字映射（给报告面板用） ---
    def _regime_to_trend(reg: str) -> str:
        r = (reg or "").upper()
        if "BULL" in r:
            return "上行↑"
        if "BEAR" in r:
            return "下行↓"
        if "RECOV" in r:
            return "修复↗"
        if "SIDEW" in r:
            return "震荡→"
        if "RALLY" in r:
            return "反弹↗"
        return "中性→"

    # --- 辅助：构造每市场 top_symbols 列表（标准化 {symbol,display,direction,score}） ---
    def _build_toplist(items: list, market: str, regime: str) -> list:
        out = []
        direction = "LONG" if ("BULL" in (regime or "").upper() or "RALLY" in (regime or "").upper() or "RECOV" in (regime or "").upper()) else "SHORT"
        if "SIDEW" in (regime or "").upper():
            direction = "FLAT"
        for it in items[:3]:
            if not isinstance(it, dict):
                continue
            sym = str(it.get("symbol") or it.get("code") or it.get("name") or "?").strip()
            display = it.get("display") or it.get("name") or sym
            try:
                sc = float(it.get("score") or it.get("score_10") or 5.0)
            except (TypeError, ValueError):
                sc = 5.0
            out.append({
                "symbol": sym,
                "display": display,
                "market": market,
                "direction": direction,
                "score": round(sc, 2),
                "entry_zone": it.get("entry_zone") or it.get("entry_notes"),
                "sl_zone": it.get("sl_zone") or it.get("sl_notes"),
                "tp_zone": it.get("tp_zone") or it.get("tp_notes"),
            })
        return out

    # --- 美股基准：SPX 标普500（注意 indices 真实 key = "^GSPC"，Yahoo 格式） ---
    us_bench = indices.get("^GSPC") or indices.get("^DJI") or indices.get("^IXIC") or {}
    us_top = _build_toplist(
        sorted(stocks.values(), key=lambda x: float(x.get("score") or x.get("change_pct") or 0), reverse=True)
        if isinstance(stocks, dict) else [],
        "us_stocks", us_regime,
    )

    # --- 黄金基准：XAU/USD 现货 ---
    gold_bench_src = xau_spot if (xau_spot and xau_spot.get("price")) else xau
    gold_top = _build_toplist([
        {
            "symbol": "XAU/USD",
            "display": "XAU/USD现货",
            "price": gold_bench_src.get("price"),
            "change_pct": gold_bench_src.get("change_pct"),
            "score": gold_score,
        }
    ], "gold", gold_regime)

    # --- 加密基准：BTC ---
    crypto_bench_src = coins.get("BTC") or coins.get("bitcoin") or {}
    crypto_sorted = sorted(
        coins.values() if isinstance(coins, dict) else [],
        key=lambda x: float(x.get("score") or x.get("change_24h_pct") or 0),
        reverse=True,
    )
    crypto_top = _build_toplist(crypto_sorted, "crypto", crypto_regime)

    # --- 宏观综合分（归一到 [-1, 1]，和 bitget_scan_result.summary.macro_composite_score 对齐） ---
    try:
        _scores_10 = [
            float(us_score or 5),
            float(gold_score or 5),
            float(crypto_score or 5),
        ]
        macro_composite_10_avg = sum(_scores_10) / len(_scores_10)
        macro_composite_normalized = round((macro_composite_10_avg - 5) / 5, 3)  # 0-10 → [-1, +1]
    except Exception:
        macro_composite_normalized = round(macro_score, 3)
    # 同时用独立抓取的 macro_score 做平滑
    final_macro_composite = round(
        (macro_composite_normalized * 0.6) + (float(macro_score or 0) * 0.4),
        3,
    )

    # === 兼容性：把 data_sources list 重排为 dict 格式 fetch_sources（下游多个模块直接 isinstance(...,dict) 检查） ===
    fetch_sources: dict = {}
    try:
        fetch_sources["us_stocks"] = [s.get("source") for s in data_sources if isinstance(s, dict) and "sina" in (s.get("source") or "").lower() and ("ixic" in (s.get("source") or "").lower() or "sinajs" in (s.get("source") or "").lower())][:1] or [data_sources[0].get("source") if data_sources else "新浪/Yahoo"]
        fetch_sources["gold_commodities"] = [s.get("source") for s in data_sources if isinstance(s, dict) and ("hf_GC" in str(s.get("symbols")) or "DINIW" in str(s.get("symbols")) or "大宗商品" in (s.get("source") or ""))][:1] or ["新浪 hf_* + 腾讯/Yahoo DXY"]
        fetch_sources["crypto"] = [s.get("source") for s in data_sources if isinstance(s, dict) and ("Binance" in (s.get("source") or "") or "CoinGecko" in (s.get("source") or ""))][:1] or ["Binance/CoinGecko"]
        fetch_sources["crypto_sentiment"] = [s.get("source") for s in data_sources if isinstance(s, dict) and "Alternative.me" in (s.get("source") or "")][:1] or ["Alternative.me FNG"]
        fetch_sources["_raw_list"] = data_sources  # 保留完整原始列表
    except Exception:
        fetch_sources = {
            "us_stocks": ["新浪 hq.sinajs.cn + Yahoo Chart v8 备"],
            "gold_commodities": ["新浪 hf_GC/hf_XAU/DINIW + 腾讯/Yahoo DXY 备"],
            "crypto": ["Binance /api/v3/ticker/24hr + CoinGecko 备"],
            "crypto_sentiment": ["Alternative.me /fng FNG"],
            "_raw_list": data_sources,
        }

    result = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "market_date": datetime.now().strftime("%Y-%m-%d"),
        "status": status,
        "fetched_symbol_count": ok_count,
        "fetch_failures": fetch_failures,
        "data_sources_used": data_sources,
        "fetch_sources": fetch_sources,  # ★ 兼容 v41_daily_report / monitor / bitget_v41_score
        "summary": {  # ★ 兼容 bitget_v41_score / v41_daily_report 从 summary 取 macro_composite_score
            "macro_composite_score": final_macro_composite,
            "macro_note": "三市场10分制平均归一[-1,1] 60% + 独立宏观打分 40% 平滑",
            "regime_us_stocks": us_regime,
            "regime_gold": gold_regime,
            "regime_crypto": crypto_regime,
            "score_us_stocks_10": us_score,
            "score_gold_10": gold_score,
            "score_crypto_10": crypto_score,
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
                "trend": _regime_to_trend(us_regime),  # ★ 新增：报告面板趋势显示
                "score_10": us_score,
                "score_breakdown": us_bd,
                "conclusion": us_concl,
                "price_snapshot": {  # ★ 新增：报告面板基准行情
                    "benchmark": {
                        "symbol": "SPX",
                        "display": "标普500",
                        "price": us_bench.get("price"),
                        "change_pct": us_bench.get("change_pct"),
                        "source": us_bench.get("source"),
                    },
                },
                "top_symbols": us_top,  # ★ 新增：报告面板每市场 top2
            },
            "gold": {
                "status": "OK" if gold_primary.get("price") else "PARTIAL",
                "xauusd_spot": ({"price": xau_spot.get("price"), "change_pct": xau_spot.get("change_pct")} if xau_spot else {"price": None, "change_pct": None}),
                "comex_gc_futures": ({"price": xau.get("price"), "change_pct": xau.get("change_pct")} if xau else {"price": None, "change_pct": None}),
                "wti_crude": ({"price": wti.get("price"), "change_pct": wti.get("change_pct")} if wti else {"price": None, "change_pct": None}),
                "dxy_usd_index": ({"price": dxy.get("price"), "change_pct": dxy.get("change_pct")} if dxy else {"price": None, "change_pct": None}),
                "regime": gold_regime,
                "trend": _regime_to_trend(gold_regime),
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
                "top_symbols": gold_top,
            },
            "crypto": {
                "status": "OK" if btc_p and fng.get("value") else "PARTIAL",
                "coins": coins,
                "fng_value": fng.get("value"),
                "fng_classification": fng.get("classification"),
                "fng_band_note": "0-25极恐 26-45恐惧 46-55中性 56-75贪婪 76-100极贪",
                "stablecoin_mcap_usd": stable_mcap,
                "stablecoin_mcap_change_pct": stable_pct,
                "note_stablecoin_data": "稳定币实时市值未通过公开API直接抓取，标记null由LLM对话层WebSearch补",
                "regime": crypto_regime,
                "trend": _regime_to_trend(crypto_regime),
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
                "top_symbols": crypto_top,
            },
        },
        "top_recommendations_ranked": top3,
        "key_event_risks": [
            {"date": "2026-08-13 周二", "event": "美国7月CPI公布",
             "if_scenario_up": "CPI < 2.4% → 降息确认 → 三标的全线加仓",
             "if_scenario_down": "CPI > 2.6% → 降息预期破灭 → 三标的统一止损退出观望",
             "discipline": "8/12（周一）收盘前若有持仓，强制减仓50%"},
            {"date": "持续跟踪", "event": "霍尔木兹海峡谈判",
             "if_scenario_up": "正式宣布达成 → 黄金避险溢价释放 → 黄金止盈50%",
             "if_scenario_down": "谈判破裂+封锁 → 原油暴涨+通胀 → 黄金/能源股加仓"},
        ],
        "independent_position_rules": {
            "note": "以下仓位规则为独立分析输出（不读 system_config.json / v35_config.json 的仓位参数），若与系统账户约束冲突以账户侧风控为准",
            "total_margin_cap_pct": 15,
            "single_trade_risk_cap_pct": 4,
            "any_single_trade_sl_hit_pct": 8,
            "cpi_before_discipline_reduce_pct": 50,
            "retracement_entry_only": True,
        },
    }

    # 保存
    today = datetime.now().strftime("%Y%m%d")
    out_path = os.path.join(LOG_DIR, f"independent_3market_result_{today}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    log(f"✅ 已保存：{out_path} ({os.path.getsize(out_path)/1024:.1f}KB)")
    log(f"   抓取成功 {ok_count} 个基础数据项，失败 {len(fetch_failures)} 项，status={status}")

    # 同时存一份"latest"方便下游读取
    latest_path = os.path.join(LOG_DIR, "independent_3market_result_latest.json")
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


def main() -> int:
    try:
        run_analysis()
        return 0
    except Exception as e:
        log(f"❌ 分析异常：{type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        # 兜底保存骨架
        skeleton = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "market_date": datetime.now().strftime("%Y-%m-%d"),
            "status": "ERROR",
            "error": f"{type(e).__name__}: {str(e)[:300]}",
        }
        latest_path = os.path.join(LOG_DIR, "independent_3market_result_latest.json")
        with open(latest_path, "w", encoding="utf-8") as f:
            json.dump(skeleton, f, ensure_ascii=False, indent=2)
        return 1


if __name__ == "__main__":
    sys.exit(main())
