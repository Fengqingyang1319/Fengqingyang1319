#!/usr/bin/env python3
"""v4.1 P2-1 盯盘监控脚本（FNG预警/持仓止损止盈预警/目标达成分层告警，可后台运行）

后台运行方式（daemon）：
    mkdir -p /Users/elonemusk/Desktop/自动化交易系统/logs
    nohup python3 /Users/elonemusk/Desktop/自动化交易系统/price_monitor.py \
        > /Users/elonemusk/Desktop/自动化交易系统/logs/price_monitor.log 2>&1 &
    echo $! > /Users/elonemusk/Desktop/自动化交易系统/logs/price_monitor.pid

停止： kill $(cat /Users/elonemusk/Desktop/自动化交易系统/logs/price_monitor.pid)

功能（每 POLL_INTERVAL_SEC = 300s = 5分钟轮询1次）：
  1. 📊 FNG 恐惧贪婪分层：
        0-24: EXTREME_FEAR 极度恐惧（🆘警惕抄底假突破，优先空仓观望/轻仓空）
        25-39: FEAR 恐惧（⚠️偏空思路，做空优先，做多必须稳仓3AND）
        40-59: NEUTRAL 中性（🟡 SIDEWAYS双开3:1高频，v3.7默认模式）
        60-74: GREED 贪婪（🟢偏多思路，BULL策略，做多爆发仓允许）
        75-100: EXTREME_GREED 极度贪婪（🔥警惕反转，分批止盈，禁止追高）
  2. 💼 持仓接近止损/止盈预警：
        读 bitget_account_snapshot.json → positions，计算当前价 vs SL/TP：
        - 距离止损 < SL_DISTANCE_ALERT_PCT(20%) → 🚨🚨止损迫近，立即决定手动平 or 加风控
        - 距离TP1 < TP_DISTANCE_ALERT_PCT(30%) → ✅🛎TP1即将命中，准备分批止盈
        - 距离TP2 < TP_DISTANCE_ALERT_PCT(20%) → 🎯🛎TP2即将命中，准备大止盈/移动止损
  3. 🏁 目标达成分层告警（读v35_config.json capital.start_equity_usd / target_equity_usd + 当前权益）：
        0-29%: 🐣起步阶段（稳仓优先，单笔上限8-10%）
        30-59%: 🚀加速阶段（稳仓3:爆发仓7，日风险6%上限，允许1-2对持仓）
        60-89%: 🔥冲刺阶段（每日新增≤1笔，优先锁利，单笔压回8%）
        90-100%: 🎯临门一脚（不开新仓，只处理存量，TP2-TP1全部止盈）
        ≥100%: 🎉✅目标达成（立即出金50%，剩余转周级波段）
  4. 熔断机制已移除：每天当全新一天，按最新权益比例下单
  5. 只提醒不自动下单：进入区间 → 微信推送提醒 → 用户手工执行
"""

import json
import os
import sys
import time
import logging
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

# ================ 可调参数 ================
POLL_INTERVAL_SEC = int(os.environ.get("PM_POLL_INTERVAL", "300"))  # 默认5分钟
SL_DISTANCE_ALERT_PCT = 0.20   # 距离止损<20%时触发🚨止损迫近
TP1_DISTANCE_ALERT_PCT = 0.30  # 距离TP1<30%时触发✅🛎
TP2_DISTANCE_ALERT_PCT = 0.20  # 距离TP2<20%时触发🎯🛎
FNG_API_CACHE_SEC = 600        # FNG 10分钟缓存，避免Alternative.me限流
WATCHLIST_INTERVAL_SEC = int(os.environ.get("PM_WATCHLIST_INTERVAL", "300"))  # 观察名单轮询（默认5分钟，覆盖美股盘前/盘后）

SNAPSHOT_PATH = os.path.join(BASE_DIR, 'bitget_account_snapshot.json')
CONFIG_PATH = os.path.join(BASE_DIR, 'v35_config.json')
CIRCUIT_BREAKER_PATH = os.path.join(BASE_DIR, 'circuit_breaker_state.json')
INDEPENDENT_ANALYSIS_LATEST = os.path.join(BASE_DIR, 'logs', 'independent_3market_result_latest.json')
INDEPENDENT_ANALYSIS_PATTERN = os.path.join(BASE_DIR, 'logs', 'independent_3market_result_*.json')
EXTRA_WATCHLIST_PATH = os.path.join(BASE_DIR, 'extra_watchlist.json')  # 手动添加的额外盯盘标的
LOG_DIR = os.path.join(BASE_DIR, 'logs')
ALERT_LOG = os.path.join(LOG_DIR, 'price_monitor_alerts.log')

# ================ 日志 ================
os.makedirs(LOG_DIR, exist_ok=True)
alert_handler = logging.FileHandler(ALERT_LOG)
alert_handler.setLevel(logging.INFO)
alert_handler.setFormatter(logging.Formatter('%(asctime)s | %(levelname)-7s | %(message)s'))

ch = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(logging.Formatter('%(asctime)s | %(levelname)-7s | %(message)s'))

logger = logging.getLogger('price_monitor')
logger.setLevel(logging.INFO)
logger.addHandler(ch)
logger.addHandler(alert_handler)

# ================ 状态（防重复刷屏，告警触发后冷却ALERT_COOLDOWN_SEC秒再告警同key） ================
ALERT_COOLDOWN_SEC = 1800  # 同key 30分钟内不重复刷
_last_alert_ts: Dict[str, float] = {}
_fng_cache: Optional[Tuple[int, float]] = None  # (fng_value, ts)
_watchlist_last_run_ts: float = 0.0


def _in_cooldown(key: str) -> bool:
    now = time.time()
    last = _last_alert_ts.get(key, 0)
    return (now - last) < ALERT_COOLDOWN_SEC


def _alert(key: str, level: str, msg: str):
    """有冷却的告警输出，防止同一条每5分钟刷一次"""
    if _in_cooldown(key):
        return
    _last_alert_ts[key] = time.time()
    logger.log(logging.getLevelName(level) if isinstance(level, str) else level, f"[{key}] {msg}")

    # 同步推送到Server酱（微信）
    try:
        from auto_trading.notifier import send_alert
        # 只推CRITICAL和WARNING，INFO只打日志
        if level in ("CRITICAL", "WARNING"):
            send_alert(key, msg, level=level)
    except Exception as e:
        logger.debug(f"Server酱推送失败（非致命）: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# 1. FNG 恐惧贪婪指标（Alternative.me API，10分钟缓存）
# ═══════════════════════════════════════════════════════════════════════════════
def fetch_fng() -> Optional[int]:
    global _fng_cache
    now = time.time()
    if _fng_cache and (now - _fng_cache[1]) < FNG_API_CACHE_SEC:
        return _fng_cache[0]
    try:
        import requests
        r = requests.get('https://api.alternative.me/fng/?limit=1', timeout=10)
        r.raise_for_status()
        val = int(r.json()['data'][0]['value'])
        _fng_cache = (val, now)
        return val
    except Exception as e:
        logger.debug(f"FNG API获取失败（网络或限流）: {e}")
        return None


def classify_fng(val: Optional[int]) -> Tuple[str, str]:
    if val is None:
        return "UNKNOWN", "⚪ FNG暂不可用，跳过FNG分层判定"
    if val <= 24:
        return "EXTREME_FEAR", (f"🆘 FNG={val} 极度恐惧（v3.7：优先空仓观望，做空仅允许稳仓3AND通过；"
                                f"若ETH/BTC破支撑减仓1/2以上，禁止新多单）")
    if val <= 39:
        return "FEAR", (f"⚠️ FNG={val} 恐惧（v3.7：偏空思路，BEAR状态机规则；"
                        f"做多必须稳仓3AND+EV≥2.0；爆发仓做多只允许评分≥6.5才开）")
    if val <= 59:
        return "NEUTRAL", (f"🟡 FNG={val} 中性震荡（v4.1: SIDEWAYS仓位缩50%，RR 1:0.5；"
                           f"2对/天上限；做评分≥6.5+EV>0的币）")
    if val <= 74:
        return "GREED", (f"🟢 FNG={val} 贪婪（v3.7 BULL策略：做多优先，ETH/BTC稳仓+爆发仓；"
                         f"做空仅当评分≥7.0+EV≥2.0，避免逆势空）")
    return "EXTREME_GREED", (f"🔥 FNG={val} 极度贪婪（v3.7：分批止盈TP1+TP2，禁止追高开新多；"
                             f"若已有持仓≥3笔立即平最低优先级1笔，保留现金等回调）")


def check_fng():
    val = fetch_fng()
    cls, desc = classify_fng(val)
    # 只有非NEUTRAL或UNKNOWN的状态才告警（NEUTRAL属于正常情况，刷冷却只在状态变化时）
    if cls in ("EXTREME_FEAR", "EXTREME_GREED"):
        _alert(f"FNG_{cls}", "CRITICAL", f"FNG极端告警：{desc}")
    elif cls in ("FEAR", "GREED"):
        _alert(f"FNG_{cls}", "WARNING", f"FNG偏离告警：{desc}")
    else:
        # NEUTRAL/UNKNOWN只在DEBUG输出，不刷屏
        logger.debug(f"[FNG_{cls}] {desc}")
    return cls, desc


# ═══════════════════════════════════════════════════════════════════════════════
# 1.5 观察名单（独立三市场 Top 推荐）的入场区间到价提醒
# ═══════════════════════════════════════════════════════════════════════════════
def _read_independent_top_recs() -> List[Dict[str, Any]]:
    """读独立分析 JSON，返回 {symbol,market,entry_price_low,entry_price_high,sl_price,tp1_price,tp2_price,tp3_price,score,entry_range_display,sl_display,tp1_display} 列表"""
    path = None
    if os.path.exists(INDEPENDENT_ANALYSIS_LATEST):
        path = INDEPENDENT_ANALYSIS_LATEST
    else:
        # fallback: 取最新日期文件
        try:
            import glob as _g
            files = sorted(_g.glob(INDEPENDENT_ANALYSIS_PATTERN), reverse=True)
            files = [f for f in files if "latest" not in os.path.basename(f)]
            if files:
                path = files[0]
        except Exception:
            pass
    if not path or not os.path.exists(path):
        return []
    age = time.time() - os.path.getmtime(path)
    if age > 24 * 3600:
        logger.debug(f"[WATCHLIST] 独立分析文件 {path} 年龄 {age/3600:.1f}h > 24h，跳过")
        return []
    try:
        with open(path) as f:
            d = json.load(f)
    except Exception as e:
        logger.warning(f"[WATCHLIST] 读取独立分析失败: {e}")
        return []
    status = str(d.get("status") or d.get("fetch_status") or "").lower()
    if status not in ("ok", "partial"):
        return []
    recs = d.get("top_recommendations_ranked") or d.get("ranked_recommendations") or []
    out = []
    for r in recs:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        if not sym:
            continue
        # 优先用数值字段，没有再尝试解析 display 字符串的兜底（保证老 JSON 也能跑）
        try:
            entry_low = float(r.get("entry_price_low") or 0)
        except (TypeError, ValueError):
            entry_low = 0.0
        try:
            entry_high = float(r.get("entry_price_high") or 0)
        except (TypeError, ValueError):
            entry_high = 0.0
        try:
            sl_price = float(r.get("sl_price") or 0)
        except (TypeError, ValueError):
            sl_price = 0.0
        try:
            tp1 = float(r.get("tp1_price") or 0)
        except (TypeError, ValueError):
            tp1 = 0.0
        try:
            tp2 = float(r.get("tp2_price") or 0)
        except (TypeError, ValueError):
            tp2 = 0.0
        try:
            tp3 = float(r.get("tp3_price") or 0)
        except (TypeError, ValueError):
            tp3 = 0.0
        out.append({
            "symbol": sym,
            "market": r.get("market") or "",
            "direction": str(r.get("direction") or "LONG").upper(),
            "rank": r.get("rank"),
            "score": r.get("score"),
            "entry_low": entry_low,
            "entry_high": entry_high,
            "sl_price": sl_price,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "entry_range_display": r.get("entry_range_display") or "",
            "sl_display": r.get("sl_display") or "",
            "tp1_display": r.get("tp1_display") or "",
            "tp2_display": r.get("tp2_display") or "",
            "tp3_display": r.get("tp3_display") or "",
        })
    return out


def _read_extra_watchlist() -> List[Dict[str, Any]]:
    """读取手动配置的额外盯盘标的（extra_watchlist.json），格式与独立分析推荐一致"""
    if not os.path.exists(EXTRA_WATCHLIST_PATH):
        return []
    try:
        with open(EXTRA_WATCHLIST_PATH, encoding='utf-8') as f:
            items = json.load(f)
    except Exception as e:
        logger.warning(f"[WATCHLIST] 读取 extra_watchlist 失败: {e}")
        return []
    out = []
    for r in items:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        if not sym:
            continue
        try:
            entry_low = float(r.get("entry_price_low") or 0)
            entry_high = float(r.get("entry_price_high") or 0)
            sl_price = float(r.get("sl_price") or 0)
            tp1 = float(r.get("tp1_price") or 0)
            tp2 = float(r.get("tp2_price") or 0)
            tp3 = float(r.get("tp3_price") or 0)
        except (TypeError, ValueError):
            continue
        if entry_low <= 0 or entry_high <= 0:
            continue
        out.append({
            "symbol": sym,
            "market": r.get("market") or "",
            "direction": str(r.get("direction") or "LONG").upper(),
            "rank": r.get("rank", 99),
            "score": r.get("score", 0),
            "entry_low": entry_low,
            "entry_high": entry_high,
            "sl_price": sl_price,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "entry_range_display": r.get("entry_range_display") or "",
            "sl_display": r.get("sl_display") or "",
            "tp1_display": r.get("tp1_display") or "",
            "tp2_display": r.get("tp2_display") or "",
            "tp3_display": r.get("tp3_display") or "",
        })
    return out


def _fetch_us_stock_price_sina(symbol: str) -> Optional[float]:
    """美股实时价：新浪 gb_{lower} 国内专线；失败返回 None"""
    import ssl, urllib.request, re as _re
    ssl._create_default_https_context = ssl._create_unverified_context
    code = f"gb_{symbol.lower()}"
    url = f"https://hq.sinajs.cn/list={code}"
    req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn/"})
    try:
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", "ignore")
        m = _re.search(r'"([^"]+)"', raw)
        if not m:
            return None
        parts = m.group(1).split(",")
        # 新浪 gb_* 美股格式：[0]=名称 [1]=实时价 [2]=涨跌幅 [3]=时间 [4]=涨跌额 [5]=买一 [6]=卖一 [26]=昨收 [34]=收盘
        if len(parts) < 2:
            return None
        for _idx in (1, 5, 34, 26, 6):
            if _idx < len(parts) and parts[_idx].strip():
                try:
                    _v = float(parts[_idx])
                    if _v > 0: return _v
                except ValueError:
                    continue
        return None
    except Exception:
        return None


def _fetch_us_stock_price_yahoo(symbol: str) -> Optional[float]:
    """美股实时价备用：Yahoo Chart v5 最新 bar"""
    import ssl, urllib.request, json as _json
    ssl._create_default_https_context = ssl._create_unverified_context
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=1m"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        raw = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
        d = _json.loads(raw)
        r = d["chart"]["result"][0]
        meta = r.get("meta", {})
        rp = meta.get("regularMarketPrice")
        if rp and float(rp) > 0:
            return float(rp)
        # fallback: 最后一根 close
        q = (r.get("indicators", {}) or {}).get("quote", [{}])[0]
        closes = [c for c in (q.get("close") or []) if c is not None]
        if closes:
            return float(closes[-1])
        return None
    except Exception:
        return None


def _fetch_crypto_price_binance(symbol: str) -> Optional[float]:
    """加密实时价：Binance public /api/v3/ticker/price"""
    import ssl, urllib.request, json as _json
    ssl._create_default_https_context = ssl._create_unverified_context
    sym = symbol.upper()
    if not sym.endswith("USDT"):
        sym = sym + "USDT"
    url = f"https://api.binance.com/api/v3/ticker/price?symbol={sym}"
    try:
        raw = urllib.request.urlopen(url, timeout=8).read().decode("utf-8")
        d = _json.loads(raw)
        return float(d.get("price") or 0) or None
    except Exception:
        return None


def _fetch_gold_price_sina() -> Optional[float]:
    """黄金 XAUUSD 现货价：新浪 hf_XAU (parts[0]=最新价) → Yahoo GC=F 备用"""
    import ssl, urllib.request, re as _re, json as _json
    ssl._create_default_https_context = ssl._create_unverified_context
    # 源1: 新浪 hf_XAU 现货金（parts[0]=最新价, parts[1]=昨收价）
    for code in ("hf_XAU", "hf_GC"):
        try:
            url = f"https://hq.sinajs.cn/list={code}"
            req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn/"})
            raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "ignore")
            m = _re.search(r'"([^"]+)"', raw)
            if not m:
                continue
            parts = m.group(1).split(",")
            # parts[0] = 最新价, parts[1] = 昨收价；优先取 parts[0]
            if len(parts) >= 1 and parts[0].strip():
                try:
                    p = float(parts[0])
                    if p > 0:
                        return p
                except ValueError:
                    pass
            # fallback: parts[1] (部分品种格式不同)
            if len(parts) >= 2 and parts[1].strip():
                try:
                    p = float(parts[1])
                    if p > 0:
                        return p
                except ValueError:
                    pass
        except Exception:
            continue
    # 源2: Yahoo Finance GC=F (COMEX黄金期货) 备用
    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?range=1d&interval=1m"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
        d = _json.loads(raw)
        meta = d["chart"]["result"][0].get("meta", {})
        rp = meta.get("regularMarketPrice")
        if rp and float(rp) > 0:
            return float(rp)
    except Exception:
        pass
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# 1.6 全自动执行：风控校验 + Bitget 自动下单 + 美股微信操作卡
# ═══════════════════════════════════════════════════════════════════════════════

# 已自动下单的标的冷却（避免一轮内重复下单）；symbol -> 触发时间戳
_auto_executed: Dict[str, float] = {}
AUTO_EXEC_COOLDOWN_SEC = 3600  # 同一标的 1 小时内不重复触发自动下单

# Bitget 可自动交易的标的判定：加密 / 黄金（XAU）/ 美股合约（USDT-FUTURES 下的 NVDAUSDT 等）
def _is_bitget_auto_tradeable(symbol: str, market: str) -> bool:
    """判断标的是否可通过 Bitget API 自动下单（加密/黄金/美股USDT合约均可）"""
    sym = symbol.upper().replace("/", "").replace("-", "")
    mkt = (market or "").lower()
    # 1) 带 USDT 后缀的一律视作可自动（加密/美股合约/黄金合约统一格式）
    if sym.endswith("USDT"):
        return True
    # 2) 明确黄金品类或 XAU 字样 → 自动
    if mkt == "gold" or "xau" in sym.lower() or mkt == "xau":
        return True
    # 3) 明确加密品类 → 自动
    if "crypto" in mkt or mkt == "crypto":
        return True
    # 4) 美股品类 → 标准化为 xxxUSDT 后也能自动（Bitget USDT-FUTURES 已支持 NVDAUSDT/TSLAUSDT/AAPLUSDT/MSTRUSDT/MSFTUSDT）
    if mkt.startswith("us") or "stock" in mkt:
        return True
    return False


def _normalize_bitget_symbol(symbol: str, market: str) -> str:
    """标准化为 Bitget USDT-FUTURES 合约 symbol，如 ETHUSDT / XAUUSDT / NVDAUSDT"""
    sym = symbol.upper().replace("/", "").replace("-", "")
    mkt = (market or "").lower()
    # 黄金品类特殊处理
    if mkt == "gold" or "xau" in sym.lower():
        return "XAUUSDT"
    # 先去掉末尾已有的 USD / USDT 后缀，再统一加 USDT，避免双后缀
    while sym.endswith("USDT"):
        sym = sym[:-4]
    while sym.endswith("USD"):
        sym = sym[:-3]
    sym = sym + "USDT"
    return sym


def _risk_check_before_order(rec: Dict[str, Any], current_price: float) -> Tuple[bool, str, float]:
    """五重风控校验，返回 (是否通过, 原因, 建议保证金USD)

    五重校验：
      1. 熔断 BLOCKED（day=0 或 level=BLOCKED）→ 拒绝
      2. 评分 ≥ 6.5
      3. 盈亏比 ≥ 3:1（扣手续费后；按 entry 中位 vs SL vs TP1）
      4. 持仓数 < 2 + 总保证金 < 10% equity
      5. 单笔保证金 ≤ 5% equity（权益≤$2000 时 8%）
    """
    sym = rec.get("symbol", "?")
    direction = (rec.get("direction") or "LONG").upper()
    score = float(rec.get("score") or 0)
    entry_low = float(rec.get("entry_low") or 0)
    entry_high = float(rec.get("entry_high") or 0)
    sl = float(rec.get("sl_price") or 0)
    tp1 = float(rec.get("tp1_price") or 0)

    # 熔断机制已移除：每天读最新权益，按比例下单，每天当全新一天

    # 2. 评分门槛
    if score < 6.5:
        return False, f"评分 {score}/10 < 6.5 阈值，不自动下单", 0.0

    # 3. 盈亏比校验（用区间中位作为预估入场价）
    entry_mid = (entry_low + entry_high) / 2 if entry_low > 0 and entry_high > 0 else current_price
    if sl <= 0 or tp1 <= 0 or entry_mid <= 0:
        return False, f"SL/TP/入场价缺失（sl={sl}, tp1={tp1}, entry_mid={entry_mid}），无法校验盈亏比", 0.0
    if direction == "LONG":
        gross_rr = (tp1 - entry_mid) / (entry_mid - sl)
    else:
        gross_rr = (entry_mid - tp1) / (sl - entry_mid)
    # 扣手续费（单边 0.04% × 2 边 = 0.08%）
    fee_pct = 0.0008
    if direction == "LONG":
        net_profit = (tp1 - entry_mid) - entry_mid * fee_pct
        net_loss = (entry_mid - sl) + entry_mid * fee_pct
    else:
        net_profit = (entry_mid - tp1) - entry_mid * fee_pct
        net_loss = (sl - entry_mid) + entry_mid * fee_pct
    net_rr = net_profit / net_loss if net_loss > 0 else 0
    if net_rr < 3.0:
        return False, f"净盈亏比 {net_rr:.2f} < 3:1（毛 {gross_rr:.2f}），不自动下单", 0.0

    # 4. 持仓数 + 总保证金
    try:
        from auto_trading.config import get_equity
        equity = get_equity()
    except Exception:
        equity = 0.0
    if equity <= 0:
        return False, "无法读取账户权益，拒绝自动下单", 0.0

    try:
        from auto_trading.executor import create_executor
        ex = create_executor(dry_run=True)
        positions = ex.get_positions() if ex else []
    except Exception as e:
        logger.warning(f"[RISK] 持仓查询失败: {e}")
        positions = []
    if len(positions) >= 2:
        return False, f"当前持仓 {len(positions)} 笔已达上限 2，不自动下单", 0.0

    used_margin = 0.0
    for p in positions:
        used_margin += float(getattr(p, "margin_size", 0) or 0)
    total_margin_cap = equity * 0.10
    if used_margin >= total_margin_cap:
        return False, f"已用保证金 ${used_margin:.2f} ≥ 总上限 ${total_margin_cap:.2f}（10% equity），不自动下单", 0.0

    # 5. 单笔保证金上限（权益≤$2000 用 8%，否则 5%）
    single_cap_pct = 0.08 if equity <= 2000.0 else 0.05
    single_cap_usd = equity * single_cap_pct
    remaining_cap = total_margin_cap - used_margin
    position_margin = min(single_cap_usd, remaining_cap)
    if position_margin < 10.0:
        return False, f"可用保证金 ${position_margin:.2f} 过小（单笔上限 ${single_cap_usd:.2f}，剩余 ${remaining_cap:.2f}），不自动下单", 0.0

    return True, (
        f"五重风控通过：评分 {score}/10 ≥6.5 | 净RR {net_rr:.2f} ≥3:1 | "
        f"持仓 {len(positions)}/2 | 已用保证金 ${used_margin:.2f}/${total_margin_cap:.2f} | "
        f"单笔上限 {single_cap_pct*100:.0f}%=${single_cap_usd:.2f}"
    ), position_margin


def _auto_execute_bitget_order(rec: Dict[str, Any], current_price: float, position_margin_usd: float) -> Dict[str, Any]:
    """通过 Bitget API 自动下单（含杠杆设置 + 止盈止损）

    返回执行结果 dict：{success, mode, symbol, side, size, entry, sl, tp1, tp2, tp3, order_id, error}
    """
    sym_raw = rec.get("symbol", "?")
    market = rec.get("market", "")
    direction = (rec.get("direction") or "LONG").upper()
    sl = float(rec.get("sl_price") or 0)
    tp1 = float(rec.get("tp1_price") or 0)
    tp2 = float(rec.get("tp2_price") or 0)
    tp3 = float(rec.get("tp3_price") or 0)
    bg_symbol = _normalize_bitget_symbol(sym_raw, market)

    result = {
        "success": False, "mode": "UNKNOWN", "symbol": bg_symbol, "side": direction,
        "size": 0.0, "entry": current_price, "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
        "order_id": "", "error": "",
    }

    try:
        from auto_trading.config import is_live_mode
        live = is_live_mode()
    except Exception:
        live = False
    result["mode"] = "LIVE" if live else "DRY-RUN"

    try:
        from auto_trading.executor import create_executor, OrderSide, OrderType, OrderRequest
        ex = create_executor(dry_run=(not live))
        if ex is None:
            result["error"] = "API Key 未配置或执行器创建失败"
            return result

        # 计算合约张数（基于保证金 + 杠杆 20）
        leverage = 20
        notional_usd = position_margin_usd * leverage
        size = ex.calc_contract_size(bg_symbol, notional_usd)
        if size <= 0:
            result["error"] = f"合约张数计算为 0（notional=${notional_usd:.2f}）"
            return result
        result["size"] = size

        side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
        order_req = OrderRequest(
            symbol=bg_symbol, side=side, order_type=OrderType.MARKET,
            size=size, leverage=leverage, margin_mode="isolated",
        )
        order_res = ex.place_order(order_req)
        if not order_res.success:
            result["error"] = f"下单失败: {order_res.error}"
            return result
        result["order_id"] = order_res.order_id

        # 设置止盈止损（用 TP1 作为初始止盈，后续由 guardian 分层止盈）
        hold_side = "long" if direction == "LONG" else "short"
        if sl > 0 and tp1 > 0:
            try:
                ex.set_stop_profit_loss(bg_symbol, hold_side, sl, tp1)
            except Exception as e:
                logger.warning(f"[AUTO_EXEC] {bg_symbol} 止盈止损设置异常: {e}")

        result["success"] = True
        return result

    except Exception as e:
        result["error"] = f"自动下单异常: {e}"
        logger.exception(f"[AUTO_EXEC] {bg_symbol} 自动下单异常: {e}")
        return result


def _send_us_stock_action_card(rec: Dict[str, Any], current_price: float, risk_msg: str, position_margin_usd: float) -> bool:
    """美股到价 → 推送微信操作卡（含完整下单参数，用户手动执行）"""
    sym = rec.get("symbol", "?")
    direction = (rec.get("direction") or "LONG").upper()
    score = rec.get("score", "--")
    entry_low = float(rec.get("entry_low") or 0)
    entry_high = float(rec.get("entry_high") or 0)
    sl = float(rec.get("sl_price") or 0)
    tp1 = float(rec.get("tp1_price") or 0)
    tp2 = float(rec.get("tp2_price") or 0)
    tp3 = float(rec.get("tp3_price") or 0)

    direction_cn = "做多 📈" if direction == "LONG" else "做空 📉"
    action = "BUY" if direction == "LONG" else "SELL"

    desp = "\n".join([
        f"### 🇺🇸 美股自动操作卡（手动执行）",
        "",
        f"**标的**：{sym}  |  **方向**：{direction_cn}  |  **评分**：{score}/10",
        f"**现价**：${current_price:.2f}",
        f"**入场区间**：${entry_low:.2f} ~ ${entry_high:.2f}",
        f"**止损价**：${sl:.2f}",
        f"**止盈1（3:1）**：${tp1:.2f}",
        f"**止盈2（5:1）**：${tp2:.2f}",
        f"**止盈3（7:1）**：${tp3:.2f}",
        f"**建议保证金**：${position_margin_usd:.2f}（券商端按此设置）",
        "",
        f"#### ✅ 风控校验",
        f"{risk_msg}",
        "",
        f"#### 📋 手动执行步骤（券商 App / Webull / IBKR）",
        f"1. 标的：**{sym}**",
        f"2. 方向：**{action}**（市价单 或 限价 ${entry_low:.2f}~${entry_high:.2f}）",
        f"3. 数量：按保证金 ${position_margin_usd:.2f} + 自选杠杆计算",
        f"4. **必设止损**：${sl:.2f}",
        f"5. **必设止盈1**：${tp1:.2f}（先平 40%）",
        f"6. 止盈2 ${tp2:.2f} / 止盈3 ${tp3:.2f} 达到后再分批平",
        "",
        f"> ⚠️ 美股无 API 自动下单，需手动执行。执行后回到 TRAE 说「已手动开 {sym}」更新持仓。",
    ])
    title = f"美股操作卡 {sym} {direction}"
    try:
        from auto_trading.notifier import send_alert
        return send_alert(title, desp, level="WARNING")
    except Exception as e:
        logger.warning(f"[AUTO_EXEC] 美股操作卡推送失败: {e}")
        return False


SCREENSHOT_DIR = os.path.join(LOG_DIR, 'screenshots')
PENDING_CONFIRM_PATH = os.path.join(LOG_DIR, 'pending_confirmations.json')


def _capture_dashboard_screenshot(label: str) -> Optional[str]:
    """自动截取交易面板（localhost:8090）或全屏 → 保存 PNG

    优先策略：
      1) macOS screencapture 全屏截图（14MB左右，稳定），保存在 logs/screenshots/
      2) 失败则返回 None

    label 用于文件名：如 "NVDAUSDT_LIVE_20260811_093012"
    """
    try:
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    except Exception:
        pass
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    safe_label = "".join(c if c.isalnum() or c in ('-', '_') else '_' for c in label) or "auto"
    fname = f"{safe_label}_{ts}.png"
    fpath = os.path.join(SCREENSHOT_DIR, fname)

    # 策略：screencapture 全屏（macOS 自带，无需权限以外的依赖）
    # 在 launchd / 后台进程下也能执行，但若屏幕锁定/熄屏会是黑屏，失败自动返回 None
    try:
        import subprocess
        r = subprocess.run(
            ['/usr/sbin/screencapture', '-x', '-t', 'png', fpath],
            capture_output=True, timeout=20,
        )
        if r.returncode == 0 and os.path.exists(fpath) and os.path.getsize(fpath) > 1024:
            logger.info(f"[SCREENSHOT] 面板截图保存: {fpath} ({os.path.getsize(fpath)//1024}KB)")
            return fpath
        else:
            logger.warning(f"[SCREENSHOT] screencapture 失败 ret={r.returncode} err={r.stderr.decode()[:120]}")
    except Exception as e:
        logger.warning(f"[SCREENSHOT] 截图异常: {e}")

    # 兜底：尝试用 Python urllib + PIL 合成 Dashboard 为 PNG（如果装了 playwright/chrome 可后续增强）
    return None


def _append_pending_confirmation(result: Dict[str, Any], rec: Dict[str, Any], screenshot_path: Optional[str]):
    """把一次自动下单结果写入待确认队列 logs/pending_confirmations.json

    用户下次进入对话时会被读取并主动展示截图 + 订单详情供确认。
    同时也会在日志里保留历史。
    """
    entry = {
        "ts": datetime.now().isoformat(),
        "timestamp": int(time.time()),
        "confirmed": False,
        "symbol": result.get("symbol"),
        "mode": result.get("mode"),
        "side": result.get("side"),
        "success": result.get("success"),
        "size": result.get("size"),
        "entry": result.get("entry"),
        "sl": result.get("sl"),
        "tp1": result.get("tp1"),
        "tp2": result.get("tp2"),
        "tp3": result.get("tp3"),
        "order_id": result.get("order_id"),
        "error": result.get("error", ""),
        "score": rec.get("score"),
        "market": rec.get("market"),
        "screenshot_path": screenshot_path,
        "screenshot_file": os.path.basename(screenshot_path) if screenshot_path else None,
    }

    # 读现有队列
    data = {"entries": []}
    try:
        if os.path.exists(PENDING_CONFIRM_PATH):
            with open(PENDING_CONFIRM_PATH) as f:
                data = json.load(f)
            if not isinstance(data, dict) or "entries" not in data:
                data = {"entries": []}
    except Exception:
        data = {"entries": []}

    data["entries"].insert(0, entry)  # 最新在前
    # 最多保留 20 条
    data["entries"] = data["entries"][:20]

    try:
        with open(PENDING_CONFIRM_PATH, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"[PENDING_CONFIRM] 已写入待确认队列：{entry['symbol']} {entry['mode']} success={entry['success']}")
        return True
    except Exception as e:
        logger.warning(f"[PENDING_CONFIRM] 写入失败: {e}")
        return False


def _send_auto_exec_notification(result: Dict[str, Any], rec: Dict[str, Any],
                                  screenshot_path: Optional[str] = None):
    """自动下单结果 → 微信推送 + (LIVE+成功) 截图 + 待确认队列

    行为：
      - DRY-RUN 成功：正常推微信（含提示 8/11 前非实盘）
      - LIVE + 成功：截图 Dashboard → 写待确认队列 → 微信通知里加截图路径 + "请回 TRAE 看截图确认"
      - 任何失败：CRITICAL 级推微信 + 写待确认队列（无截图）
    """
    sym = result["symbol"]
    mode = result["mode"]
    side = result["side"]
    size = result["size"]
    entry = result["entry"]
    sl = result["sl"]
    tp1 = result["tp1"]
    tp2 = result["tp2"]
    tp3 = result["tp3"]
    order_id = result["order_id"]
    direction_cn = "做多 📈" if side == "LONG" else "做空 📉"
    is_live = (mode == "LIVE")
    ok = result["success"]

    # ── 自动截图：LIVE + 成功 或 LIVE + (用户要求 NVDA 实时截图) ──
    label_base = f"{sym}_{mode}"
    if is_live and ok:
        # 用户明确要求 NVDA 实时截图；其他标的 LIVE 成功也一起截
        label = f"{label_base}_SUCCESS"
        screenshot_path = _capture_dashboard_screenshot(label) or screenshot_path

    # ── 写入待确认队列（LIVE 模式必写；DRY-RUN 成功也写以便用户体验确认）──
    if is_live or ok:
        _append_pending_confirmation(result, rec, screenshot_path)

    if ok:
        title = f"✅ 自动下单 {sym} {mode}"
        parts = [
            f"### 🤖 Bitget 自动下单成功",
            "",
            f"**模式**：{mode} {'🔴 **真实下单**' if is_live else '🟡 模拟，8/11 前不实盘'}",
            f"**标的**：{sym}  |  **方向**：{direction_cn}",
            f"**合约张数**：{size}",
            f"**入场价（市价）**：${entry:.4f}",
            f"**止损价**：${sl:.4f}",
            f"**止盈1（3:1）**：${tp1:.4f}",
            f"**止盈2（5:1）**：${tp2:.4f}",
            f"**止盈3（7:1）**：${tp3:.4f}",
            f"**订单ID**：{order_id}",
            "",
            f"#### 风控已通过",
            f"- 评分 ≥6.5 ✅",
            f"- 净盈亏比 ≥3:1 ✅",
            f"- 持仓数 <2 ✅",
            f"- 总保证金 <10% ✅",
            f"- 单笔保证金 ≤5%/8% ✅",
            "",
            f"> 止盈止损已自动设置。后续由 guardian.py 持仓守护，达到 TP1/TP2/TP3 分批止盈。",
        ]
        if is_live:
            parts.append("")
            if screenshot_path:
                parts.append(f"#### 📸 截图确认（LIVE 模式）")
                parts.append(f"> 截图已保存：`{screenshot_path}`")
                parts.append(f"> 请回到 TRAE APP 查看对话框，已自动附带截图 + 订单详情供确认")
            else:
                parts.append(f"#### 📸 截图确认（LIVE 模式）")
                parts.append(f"> ⚠️ 截图未生成（可能屏幕被锁/黑屏），请回到 TRAE APP 说「看今日截图」手动截取 Dashboard 确认")
        level = "WARNING"
    else:
        title = f"❌ 自动下单失败 {sym}"
        parts = [
            f"### ⚠️ Bitget 自动下单失败",
            "",
            f"**标的**：{sym}  |  **方向**：{direction_cn}",
            f"**模式**：{mode}",
            f"**失败原因**：{result['error']}",
            "",
            f"> 请人工核查：1) API Key 权限  2) 保证金是否充足  3) 标的是否支持  4) 熔断状态",
        ]
        level = "CRITICAL"

    try:
        from auto_trading.notifier import send_alert
        send_alert(title, "\n".join(parts), level=level)
    except Exception as e:
        logger.warning(f"[AUTO_EXEC] 通知推送失败: {e}")


def check_watchlist_entry_zones():
    """观察名单入场区间到价提醒：读取独立分析 Top 推荐，拉对应市场实时价，进入区间立刻推微信+写面板告警"""
    global _watchlist_last_run_ts
    now = time.time()
    if now - _watchlist_last_run_ts < WATCHLIST_INTERVAL_SEC:
        return
    _watchlist_last_run_ts = now
    recs = _read_independent_top_recs()
    extra = _read_extra_watchlist()
    # 去重：extra 中与独立分析同 symbol 的不重复加入
    existing_syms = {r["symbol"] for r in recs}
    for e in extra:
        if e["symbol"] not in existing_syms:
            recs.append(e)
    if not recs:
        logger.debug("[WATCHLIST] 无推荐（独立分析+额外盯盘均为空），跳过观察名单检查")
        return
    extra_note = f"（含额外盯盘 {len(extra)}）" if extra else ""
    logger.info(f"[WATCHLIST] 观察名单检查，共 {len(recs)} 笔推荐待盯盘{extra_note}")
    for r in recs:
        sym = r["symbol"]
        market = (r.get("market") or "").lower()
        direction = r.get("direction") or "LONG"
        entry_low = r.get("entry_low") or 0
        entry_high = r.get("entry_high") or 0
        if entry_low <= 0 or entry_high <= 0 or entry_low > entry_high:
            logger.debug(f"[WATCHLIST] {sym} 入场区间无效（low={entry_low}, high={entry_high}），跳过")
            continue
        # 按市场抓实时价（美股=新浪主→Yahoo备；加密=Binance；黄金=新浪hX）
        current_price = None
        if market.startswith("us") or "stock" in market or market in ("",):
            current_price = _fetch_us_stock_price_sina(sym)
            if not current_price or current_price <= 0:
                current_price = _fetch_us_stock_price_yahoo(sym)
        elif "crypto" in market or market in ("crypto",):
            cur_crypto = sym.replace("/USDT", "").replace("/USD", "")
            current_price = _fetch_crypto_price_binance(cur_crypto)
            if not current_price or current_price <= 0:
                try:
                    import ssl as _scg, urllib.request as _ucg, json as _jcg
                    _scg._create_default_https_context = _scg._create_unverified_context
                    _gecko = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum,solana,ripple,cardano,dogecoin&vs_currencies=usd"
                    _graw = _ucg.urlopen(_gecko, timeout=8).read().decode("utf-8")
                    _gd = _jcg.loads(_graw)
                    _gm = {"BTC":"bitcoin","ETH":"ethereum","SOL":"solana","XRP":"ripple","ADA":"cardano","DOGE":"dogecoin"}
                    _cid = _gm.get(cur_crypto.upper()) or cur_crypto.lower()
                    if _cid in _gd and _gd[_cid].get("usd"):
                        current_price = float(_gd[_cid]["usd"])
                except Exception:
                    pass
        elif "gold" in market or "xau" in sym.lower() or sym in ("XAU", "XAUUSD", "XAU/USD"):
            current_price = _fetch_gold_price_sina()
            if not current_price or current_price <= 0:
                try:
                    import ssl as _sg2, urllib.request as _ug2, json as _jg2
                    _sg2._create_default_https_context = _sg2._create_unverified_context
                    for _tk in ("XAUUSD=X", "GC=F"):
                        try:
                            _u = f"https://query1.finance.yahoo.com/v8/finance/chart/{_tk}?range=1d&interval=1m"
                            _rq = _ug2.Request(_u, headers={"User-Agent":"Mozilla/5.0"})
                            _rw = _ug2.urlopen(_rq, timeout=8).read().decode("utf-8","ignore")
                            _dj = _jg2.loads(_rw)
                            _rp = _dj["chart"]["result"][0].get("meta",{}).get("regularMarketPrice")
                            if _rp and float(_rp) > 0:
                                current_price = float(_rp); break
                        except Exception: pass
                except Exception: pass
        if not current_price or current_price <= 0:
            logger.warning(f"[WATCHLIST] {sym} ({market}) 实时价抓取失败，跳过本轮")
            continue
        in_zone = (current_price >= entry_low) and (current_price <= entry_high)
        above = current_price > entry_high
        # LONG 方向：现价在区间内 → "已进入回踩区，可等确认不破"；现价高于区间顶 3% 内 → "接近上沿，等回踩"；现价跌破区间下沿 → "区间破，暂不进"
        # SHORT 方向：反向
        pct_vs_mid = (current_price - ((entry_low + entry_high) / 2)) / ((entry_low + entry_high) / 2) * 100
        logger.info(f"[WATCHLIST] {sym} ({market}) 现价=${current_price:.2f}  区间=${entry_low:.2f}~${entry_high:.2f}  偏离中位={pct_vs_mid:+.1f}%  进入区间={in_zone}")
        key_prefix = f"WATCH_{sym}_{direction}_ENTRY"
        if in_zone:
            # ── 只提醒不自动下单（优化4：手工下单模式）──
            exec_key = f"ALERT_{sym}_{direction}"
            last_alert = _auto_executed.get(exec_key, 0)
            if (now - last_alert) < AUTO_EXEC_COOLDOWN_SEC:
                logger.info(f"[ALERT] {sym} 提醒冷却中（{int((AUTO_EXEC_COOLDOWN_SEC - (now - last_alert))/60)}min 剩余）")
            else:
                _auto_executed[exec_key] = now
                sl_p = r.get("sl_price") or 0
                tp1_p = r.get("tp1_price") or 0
                tp2_p = r.get("tp2_price") or 0
                tp3_p = r.get("tp3_price") or 0
                score = r.get("score", "?")
                # 读取最新权益用于建议仓位
                try:
                    from auto_trading.config import get_equity
                    equity = get_equity()
                except Exception:
                    equity = 0.0
                # 建议保证金：权益的 5%（≤$2000 用 8%）
                cap_pct = 0.08 if equity <= 2000 else 0.05
                suggest_margin = equity * cap_pct if equity > 0 else 0
                logger.info(f"[ALERT] {sym} 已进入区间，推送手工下单提醒")
                _alert(f"{key_prefix}_MANUAL", "WARNING",
                       f"🔔 {sym} 已进入入场区间！请手工下单\n"
                       f"方向：{direction}\n"
                       f"现价：${current_price:.2f}\n"
                       f"入场区间：${entry_low:.2f} ~ ${entry_high:.2f}\n"
                       f"止损：${sl_p:.2f}\n"
                       f"止盈1：${tp1_p:.2f} (3:1)\n"
                       f"止盈2：${tp2_p:.2f} (5:1)\n"
                       f"止盈3：${tp3_p:.2f} (7:1)\n"
                       f"评分：{score}/10\n"
                       f"建议保证金：${suggest_margin:.2f}（权益${equity:.2f}的{cap_pct*100:.0f}%）\n"
                       f"⚠️ 请在 Bitget 手工开仓，本系统不会自动下单")

            # 即使已自动下单，仍打一条"已进入区间"的日志（不发重复告警）
            sl_p = r.get("sl_price") or 0
            sl_txt = r.get("sl_display") or (f"${sl_p:.2f}" if sl_p else "--")
            tp1_p = r.get("tp1_price") or 0
            tp1_txt = r.get("tp1_display") or (f"${tp1_p:.2f}" if tp1_p else "--")
            logger.info(f"[WATCHLIST] {sym} 已进入区间 ${entry_low:.2f}~${entry_high:.2f}，方向 {direction}，SL={sl_txt}，TP1={tp1_txt}，评分 {r.get('score', '--')}/10")
        elif not in_zone and above:
            # 区间上方：如果距离区间顶 < 3%，发"接近上沿"轻提醒（冷却更长=2h）
            pct_above = (current_price / entry_high - 1) * 100
            if pct_above < 3:
                _alert(f"{key_prefix}_ABOVE", "INFO",
                       f"⚠️ {sym} 现价 ${current_price:.2f} 仅高于入场区间上沿 (${entry_high:.2f}) +{pct_above:.1f}%。\n建议：再等等回踩 ${entry_high:.2f} 以下进入 $ {entry_low:.2f}~${entry_high:.2f} 区间再进；如果直接往上不回踩，最多 1/3 仓试。")
            else:
                logger.debug(f"[WATCHLIST] {sym} 在区间上方 {pct_above:.1f}%，距入场尚远，等")
        else:
            # 跌破区间下沿 → LONG 方向禁止进
            pct_below = (1 - current_price / entry_low) * 100
            if pct_below >= 3:
                _alert(f"{key_prefix}_BELOW", "WARNING",
                       f"🔻 {sym} 现价 ${current_price:.2f} 跌破入场区间下沿 (${entry_low:.2f}) {pct_below:.1f}%。\n入场区间支撑已破，本轮观望，不要硬进；等独立分析下一次重新算点位。")


# ═══════════════════════════════════════════════════════════════════════════════
# 2. 持仓接近止损止盈预警
# ═══════════════════════════════════════════════════════════════════════════════
def _read_snapshot() -> Dict[str, Any]:
    if not os.path.exists(SNAPSHOT_PATH):
        return {}
    try:
        with open(SNAPSHOT_PATH) as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"读取snapshot失败: {e}")
        return {}


def check_positions():
    snap = _read_snapshot()
    positions = snap.get('positions', []) or []
    if not positions:
        logger.debug("[POSITION] 无持仓，跳过持仓预警")
        return

    for pos in positions:
        sym = pos.get('symbol', 'UNKNOWN')
        side = pos.get('side', '')  # LONG or SHORT
        entry = float(pos.get('entryPrice') or pos.get('open_price') or 0)
        size = float(pos.get('size') or pos.get('quantity') or 0)
        current = float(pos.get('markPrice') or pos.get('current_price') or entry)
        if not entry or not current or size <= 0:
            continue
        # 止损止盈优先读snapshot中takeProfit/stopLoss，其次估算(3:1 RR with 8% SL)
        sl = pos.get('stop_loss_price') or pos.get('stopLoss') or (
            entry * (1 - 0.08) if side.upper() == 'LONG' else entry * (1 + 0.08)
        )
        tp1 = pos.get('tp1_price') or (
            entry * (1 + 0.24) if side.upper() == 'LONG' else entry * (1 - 0.24)  # 3:1×8%=24%
        )
        tp2 = pos.get('tp2_price') or (
            entry * (1 + 0.32) if side.upper() == 'LONG' else entry * (1 - 0.32)  # 4:1×8%=32%
        )
        sl, tp1, tp2 = float(sl), float(tp1), float(tp2)

        # 距离 = abs(current - target) / abs(entry - target)
        def pct_to_target(target):
            total = abs(target - entry)
            if total <= 1e-12:
                return None
            return abs(target - current) / total

        # 止损迫近：当前 → 止损 的距离 < SL_DISTANCE_ALERT_PCT
        sl_pct = pct_to_target(sl)
        if sl_pct is not None and sl_pct < SL_DISTANCE_ALERT_PCT:
            _alert(f"SL_{sym}_{side}", "CRITICAL",
                   f"🚨🚨 {sym} {side} 止损迫近（当前${current:.4f}，止损${sl:.4f}，"
                   f"剩余距离={sl_pct*100:.1f}%<{SL_DISTANCE_ALERT_PCT*100:.0f}%），"
                   f"建议立即决策：手动平 or 移动止损 or 加保证金")

        # TP1接近
        tp1_pct = pct_to_target(tp1)
        if tp1_pct is not None and tp1_pct < TP1_DISTANCE_ALERT_PCT:
            _alert(f"TP1_{sym}_{side}", "WARNING",
                   f"✅🛎 {sym} {side} TP1即将命中（当前${current:.4f}，TP1=${tp1:.4f}，"
                   f"剩余距离={tp1_pct*100:.1f}%<{TP1_DISTANCE_ALERT_PCT*100:.0f}%），"
                   f"准备分批止盈TP1=50%仓位，剩余推保护止损至入场价附近")

        # TP2接近
        tp2_pct = pct_to_target(tp2)
        if tp2_pct is not None and tp2_pct < TP2_DISTANCE_ALERT_PCT:
            _alert(f"TP2_{sym}_{side}", "INFO",
                   f"🎯🛎 {sym} {side} TP2即将命中（当前${current:.4f}，TP2=${tp2:.4f}，"
                   f"剩余距离={tp2_pct*100:.1f}%<{TP2_DISTANCE_ALERT_PCT*100:.0f}%），"
                   f"准备大止盈TP2=80-100%，或者移动止损锁定利润到+1.5R")


# ═══════════════════════════════════════════════════════════════════════════════
# 3. 目标达成分层告警
# ═══════════════════════════════════════════════════════════════════════════════
def _read_capital_cfg() -> Tuple[Optional[float], Optional[float]]:
    if not os.path.exists(CONFIG_PATH):
        return None, None
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        cap = cfg.get('capital', {}) or {}
        return float(cap.get('start_equity_usd', 0) or 0), float(cap.get('target_equity_usd', 0) or 0)
    except Exception:
        return None, None


def check_target_progress():
    start, target = _read_capital_cfg()
    snap = _read_snapshot()
    equity = float(
        snap.get('equity') or snap.get('total_equity')
        or snap.get('account', {}).get('total_equity') or 0
    )
    if not start or not target or start <= 0 or target <= start or equity <= 0:
        logger.debug(f"[PROGRESS] 参数不完整 start={start} target={target} equity={equity}，跳过")
        return

    gain = equity - start
    target_gain = target - start
    progress = gain / target_gain * 100

    key_stage = ""
    if progress < 0:
        stage, desc = "LOSS", (f"📉 当前权益${equity:,.0f}低于起始${start:,.0f}，亏损占目标{progress:.1f}%，"
                                f"建议收缩仓位，单笔上限≤8%，优先保本，日风险≤4%")
        key_stage = "LOSS"
    elif progress < 30:
        stage, desc = "SEEDLING", (f"🐣 起步阶段：进度{progress:.1f}%（权益${equity:,.0f}，目标${target:,.0f}），"
                                    f"建议稳仓7:爆发仓3，单笔8-10%，30%风险分配给爆发仓")
        key_stage = "SEEDLING_30"
    elif progress < 60:
        stage, desc = "ACCEL", (f"🚀 加速阶段：进度{progress:.1f}%，权益${equity:,.0f}，"
                                f"建议稳仓6:爆发仓4，日风险=权益×6%上限，允许1-3笔持仓，胜率≥55%")
        key_stage = "ACCEL_60"
    elif progress < 90:
        stage, desc = "SPRINT", (f"🔥 冲刺阶段：进度{progress:.1f}%，权益${equity:,.0f}，"
                                 f"建议每日新增≤1笔，优先锁利，单笔压回8%，回撤≥2% ATR触发T+1")
        key_stage = "SPRINT_90"
    elif progress < 100:
        stage, desc = "FINAL", (f"🎯 临门一脚：进度{progress:.1f}%，权益${equity:,.0f}，目标${target:,.0f}，"
                                f"建议不开新仓，只处理存量TP，TP2-TP1全部止盈达成目标")
        key_stage = "FINAL_100"
    else:
        stage, desc = "ACHIEVED", (f"🎉✅ 目标达成！进度{progress:.1f}%，权益${equity:,.0f}，目标${target:,.0f}，"
                                    f"✅立即出金50%锁定利润，剩余50%转周级波段，周维度≤2笔，不做高频日内")
        key_stage = "ACHIEVED"

    # 极端阶段升级告警
    level = "INFO"
    if progress < 0 or progress >= 100:
        level = "CRITICAL"
    elif progress >= 90 or progress < 30:
        level = "WARNING"
    _alert(f"PROGRESS_{key_stage}", level, f"[目标进度] {stage}: {desc}")


# ═══════════════════════════════════════════════════════════════════════════════
# 4. 熔断状态检测
# ═══════════════════════════════════════════════════════════════════════════════
def check_circuit_breaker():
    """熔断机制已移除：每天当全新一天，按最新权益比例下单"""
    return


# ═══════════════════════════════════════════════════════════════════════════════
# 主循环
# ═══════════════════════════════════════════════════════════════════════════════
def run_once():
    logger.info(f"─── 盯盘轮询 v4.1（pid={os.getpid()}，轮询间隔{POLL_INTERVAL_SEC}s） ───")
    try:
        check_fng()
    except Exception as e:
        logger.exception(f"FNG检查异常: {e}")
    try:
        check_watchlist_entry_zones()
    except Exception as e:
        logger.exception(f"观察名单检查异常: {e}")
    try:
        check_positions()
    except Exception as e:
        logger.exception(f"持仓检查异常: {e}")
    try:
        check_target_progress()
    except Exception as e:
        logger.exception(f"目标进度检查异常: {e}")
    logger.info("─── 本轮结束 ───")


def main():
    logger.info("=" * 70)
    logger.info(f"v4.1 P2-1 盯盘监控启动，轮询={POLL_INTERVAL_SEC}s，告警冷却={ALERT_COOLDOWN_SEC}s")
    logger.info(f"  告警日志：{ALERT_LOG}")
    logger.info(f"  持仓数据：{SNAPSHOT_PATH}")
    logger.info("=" * 70)
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            logger.info("收到Ctrl+C，退出")
            sys.exit(0)
        except Exception as e:
            logger.exception(f"主循环异常: {e}")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == '__main__':
    # 单次测试模式：python3 price_monitor.py once
    if len(sys.argv) > 1 and sys.argv[1] == 'once':
        run_once()
    else:
        main()
