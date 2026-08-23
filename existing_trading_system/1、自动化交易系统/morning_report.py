#!/usr/bin/env python3
"""每日决策包 — 07:50自动跑完整流水线，08:00微信推送决策包

★ 2026-08 同步三市场独立分析：
   - 行情/打分/推荐事实源：independent_3market_analysis.py 输出
   - 禁止使用 system_config.json / v35_config.json 的扫描结果作美股/黄金行情
"""

import sys
import os
import json
import glob
import time
import subprocess
import traceback
from datetime import datetime

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, WORK_DIR)

LOG_FILE = os.path.join(WORK_DIR, "logs", "morning_report.log")

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def ensure_independent_analysis(max_age_minutes: int = 120):
    """保证今日有三市场独立分析；若没有或过旧，则重跑一份。
       返回结果dict，失败返回 {}
    """
    today = datetime.now().strftime("%Y%m%d")
    pattern = os.path.join(WORK_DIR, "logs", f"independent_3market_result_{today}.json")
    candidates = sorted(glob.glob(pattern), reverse=True)
    latest = candidates[0] if candidates else None
    need_run = True
    if latest:
        try:
            mtime = os.path.getmtime(latest)
            age = (time.time() - mtime) / 60.0
            if age <= max_age_minutes:
                need_run = False
        except OSError:
            pass
    if need_run:
        log("▶ 三市场独立分析不存在或过期，运行 independent_3market_analysis.py")
        try:
            subprocess.run(
                [sys.executable, os.path.join(WORK_DIR, "independent_3market_analysis.py")],
                cwd=WORK_DIR, timeout=300, check=False,
            )
            time.sleep(1)
            candidates = sorted(glob.glob(pattern), reverse=True)
            latest = candidates[0] if candidates else None
        except Exception as e:
            log(f"⚠️ 独立分析脚本运行失败: {type(e).__name__}: {e}")
    if latest:
        try:
            with open(latest) as f:
                d = json.load(f)
            log(f"📥 载入独立分析结果: {os.path.basename(latest)} (status={d.get('fetch_status','?')})")
            return d
        except Exception as e:
            log(f"⚠️ 读取独立分析结果异常: {e}")
    return {}


def get_state():
    """获取系统状态"""
    state = {}
    try:
        import requests
        r = requests.get("http://127.0.0.1:8090/api/state", timeout=10)
        if r.status_code == 200:
            state = r.json()
    except Exception:
        pass
    return state


def get_circuit_breaker():
    cb = {}
    try:
        with open(os.path.join(WORK_DIR, "circuit_breaker_state.json")) as f:
            cb = json.load(f)
    except Exception:
        pass
    return cb


def get_best_signals():
    """获取最佳交易信号（★ 三市场独立分析优先，旧 RuleEngine 加密信号作为兜底备份）"""
    # 1) 首选：独立三市场 top_recommendations_ranked（覆盖美股/黄金/加密）
    ana = ensure_independent_analysis()
    ranked = ana.get("top_recommendations_ranked") or []
    if ranked:
        mapped = []
        for r in ranked:
            sym = r.get("symbol", "--")
            entry = r.get("entry_notes") or ""
            sl = r.get("sl_notes") or ""
            tp = r.get("tp_notes") or ""
            reason = r.get("reason") or ""
            mapped.append({
                "symbol": sym,
                "display": r.get("display", sym),
                "market": r.get("market", "--"),
                "direction": r.get("direction", "FLAT"),
                "score": r.get("score", 0),
                "score_max": 10,
                "rr": r.get("rr", 0),
                "regime": r.get("regime", "--"),
                "weight": r.get("weight", 0),
                "risk": r.get("risk", ""),
                # —— ★ 确定点位范围：优先数值字段（格式化字符串或原始数值二选一）——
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
                # —— 解释型文字作为第二档保留 ——
                "entry_notes": entry,
                "sl_notes": sl,
                "tp_notes": tp,
                "reason": reason,
                "from_independent_analysis": True,
                "has_exact_levels": bool(r.get("entry_price_low") is not None and r.get("sl_price") is not None),
            })
        return mapped

    # 2) 兜底：RuleEngine 加密信号（仅当独立分析完全失败时使用）
    log("⚠️ 独立分析无结果，回退到 RuleEngine 加密信号（仅加密单市场）")
    signals = []
    try:
        from auto_trading.main import get_rule_engine
        engine = get_rule_engine()
        all_signals = []
        for sym in ["XAUUSDT", "ETHUSDT", "BTCUSDT", "BEUSDT", "SOLUSDT"]:
            try:
                sig = engine.analyze_symbol(sym)
                if sig and sig.get("score", 0) >= 35:
                    sig.setdefault("from_independent_analysis", False)
                    all_signals.append(sig)
            except Exception:
                pass
        all_signals.sort(key=lambda x: x.get("score", 0), reverse=True)
        signals = all_signals[:3]
    except Exception as e:
        log(f"信号扫描异常: {e}")
    return signals


def build_decision_pack(state, cb, signals, independent=None):
    """构建决策包。signals 来自 get_best_signals（含独立分析三市场数据）。"""
    today = datetime.now().strftime("%m月%d日")
    weekday = ["一", "二", "三", "四", "五", "六", "日"][datetime.now().weekday()]

    equity = state.get("equity", 0)
    start_eq = state.get("start_equity", 1500)
    target_eq = state.get("target_capital", 15000)
    pnl = state.get("total_pnl", 0)
    pnl_pct = state.get("total_pnl_pct", 0)
    progress = state.get("progress_pct", 0)
    remaining = state.get("remaining_days", 0)
    regime = state.get("market_regime", "--")
    fng = state.get("fng_value", 50)
    risk_level = state.get("risk_level", "--")
    cb_active = state.get("circuit_breaker_active", False)
    daily_trades = state.get("daily_trades", 0)
    max_trades = state.get("max_daily_trades", 3)
    margin_pct = state.get("margin_usage_pct", 0)

    independent = independent or {}
    markets = independent.get("markets") or {}
    us_m = markets.get("us_stocks") or {}
    gold_m = markets.get("gold") or {}
    crypto_m = markets.get("crypto") or {}

    # — 三市场行情总览（来自独立分析，优先级高） —
    def _score_line(m_obj: dict, cn: str) -> str:
        if not m_obj:
            return f"{cn}: --"
        score = m_obj.get("score_10", "--")
        reg = m_obj.get("regime", "--")
        return f"{cn} {score}/10 ({reg})"

    three_market_line = " · ".join([
        _score_line(us_m, "美股"),
        _score_line(gold_m, "黄金"),
        _score_line(crypto_m, "加密"),
    ])

    # 取独立分析中的 FNG 覆盖 state 中的（更实时）
    if crypto_m and crypto_m.get("fng_value") is not None:
        fng = crypto_m["fng_value"]

    # 聚合市场分（替代旧的 market_scores）
    market_score_map = {
        "us_stocks": us_m.get("score_10", 0) or 0 if us_m else 0,
        "gold": gold_m.get("score_10", 0) or 0 if gold_m else 0,
        "crypto": crypto_m.get("score_10", 0) or 0 if crypto_m else 0,
    }

    # 综合评分 (和面板一致)
    score = 0
    if equity > 0: score += 20
    if regime == "BULL": score += 20
    elif regime == "SIDEWAYS": score += 10
    if not cb_active: score += 15
    if 40 <= fng <= 80: score += 15
    if risk_level == "OK": score += 15
    if margin_pct < 10: score += 10
    if state.get("position_count", 0) == 0: score += 5
    # 三市场总分加成（独立分析专用）
    try:
        avg_mkt = sum(market_score_map.values()) / len(market_score_map) if market_score_map else 0
        if avg_mkt >= 6: score += 10
        elif avg_mkt >= 4: score += 5
    except Exception:
        pass
    score = min(100, score)

    if score >= 65: score_label = "强势 · 可积极开仓"
    elif score >= 35: score_label = "中性 · 轻仓试探"
    else: score_label = "防御 · 建议观望"

    # 熔断状态
    if cb_active:
        cb_line = f"💀 熔断中 (Day {cb.get('day', 0)}) · 禁止开仓"
    else:
        cb_line = "✅ 熔断正常 · 允许开仓"

    # 风险等级
    risk_map = {"OK": "✅ OK", "WARN": "⚠️ 警告", "CRITICAL": "🚨 危险", "CIRCUIT_BREAKER": "💀 熔断"}
    risk_line = risk_map.get(risk_level, risk_level)

    # 交易建议
    if cb_active:
        advice = "🔒 今日熔断中，系统不会自动开仓。如需手动操作请先解除熔断。"
    elif score < 35:
        advice = "🛡️ 系统建议观望，市场条件不佳，保持空仓等待机会。"
    elif score < 65:
        advice = "⚖️ 市场中性，建议轻仓试探，单仓不超5%。"
    else:
        advice = "🚀 市场强势，可考虑金字塔式加仓，但严格执行止损。"

    # 推荐标的 — 区分来自独立分析 or RuleEngine
    signals_text = ""
    if signals:
        for i, sig in enumerate(signals[:3], 1):
            sym = sig.get("symbol", "--")
            display = sig.get("display", sym)
            direction = sig.get("direction", "--")
            is_ind = sig.get("from_independent_analysis", False)
            if is_ind:
                score_s = sig.get("score", 0)
                score_max = sig.get("score_max", 10)
                regime_s = sig.get("regime", "--")
                weight_s = sig.get("weight", 0)
                rr_s = sig.get("rr", 0) or 0
                risk_s = sig.get("risk", "")
                # —— ★ 确定点位（优先使用格式化好的显示字符串，这是用户要的直接数值）——
                cur_p = sig.get("current_price")
                cur_s = f"现价 ${cur_p:,.2f}" if isinstance(cur_p, (int, float)) and cur_p else ""
                entry_rng = sig.get("entry_range_display") or sig.get("entry_notes", "") or "--"
                sl_line = sig.get("sl_display") or "--"
                tp1_line = sig.get("tp1_display") or "--"
                tp2_line = sig.get("tp2_display") or "--"
                tp3_line = sig.get("tp3_display") or "--"
                reason_s = sig.get("reason", "")
                # 现价单独列出
                if cur_s:
                    signals_text += (
                        f"\n{i}. 📌 [{sig.get('market','--')}] {display} ({sym}) | {direction}"
                        f"\n   {cur_s}"
                        f"\n   评分 {score_s}/{score_max} · 状态 {regime_s} · 仓位建议 {weight_s:.0%} · R:R {rr_s:.1f}:1"
                    )
                else:
                    signals_text += (
                        f"\n{i}. 📌 [{sig.get('market','--')}] {display} ({sym}) | {direction}"
                        f"\n   评分 {score_s}/{score_max} · 状态 {regime_s} · 仓位建议 {weight_s:.0%} · R:R {rr_s:.1f}:1"
                    )
                if risk_s:
                    signals_text += f"\n   风险: {risk_s}"
                # ★ 明确点位行（强制放数值范围，不单独放模糊文字）
                signals_text += (
                    f"\n   🎯 入场区间: {entry_rng}"
                    f"\n   🛑 止损价:   {sl_line}"
                    f"\n   ✅ 止盈1(3:1): {tp1_line}  止盈2(5:1): {tp2_line}  止盈3(7:1): {tp3_line}"
                )
                if reason_s:
                    signals_text += f"\n   逻辑: {reason_s}"
                signals_text += "\n"
            else:
                # RuleEngine 旧格式兼容
                score_s = sig.get("score", 0)
                rr = sig.get("rr", 0)
                sl_pct = sig.get("sl_pct", 0)
                tp_pct = sig.get("tp_pct", 0)
                signals_text += f"\n{i}. [旧/加密] {sym} | {direction} | 评分 {score_s}/100 | RR {rr:.1f}:1 | SL {sl_pct:.1f}% TP {tp_pct:.1f}%\n"
    else:
        signals_text = "\n暂无推荐信号"

    # 附：关键价格（独立分析抓取的实时快照，给用户直观参考）
    price_snap = ""
    if independent:
        indices = (us_m.get("indices") or {}) if us_m else {}
        stocks = (us_m.get("stocks") or {}) if us_m else {}
        # 黄金价格：现货优先
        gold_primary = gold_m.get("xauusd_spot") if gold_m else None
        if not gold_primary or not gold_primary.get("price"):
            gold_primary = gold_m.get("comex_gc_futures") if gold_m else None
        gold_p = (gold_primary or {}).get("price")
        wti_p = (gold_m.get("wti_crude") or {}).get("price") if gold_m else None
        dxy_p = (gold_m.get("dxy_usd_index") or {}).get("price") if gold_m else None
        coins = (crypto_m.get("coins") or {}) if crypto_m else {}
        idx_chunks = []
        for ysym, short in [("^GSPC", "SPX"), ("^IXIC", "IXIC"), ("^DJI", "DOW")]:
            p = (indices.get(ysym) or {}).get("price")
            ch = (indices.get(ysym) or {}).get("change_pct")
            if p is not None:
                idx_chunks.append(f"{short} {p:,.2f}({ch:+.2f}%)" if ch is not None else f"{short} {p:,.2f}")
        st_chunks = []
        for ysym, short in [("NVDA", "NVDA"), ("TSLA", "TSLA"), ("META", "META"), ("AAPL", "AAPL")]:
            p = (stocks.get(ysym) or {}).get("price")
            ch = (stocks.get(ysym) or {}).get("change_pct")
            if p is not None:
                st_chunks.append(f"{short} {p:,.2f}({ch:+.2f}%)" if ch is not None else f"{short} {p:,.2f}")
        snap_parts = []
        if idx_chunks:
            snap_parts.append("指数: " + " · ".join(idx_chunks))
        if st_chunks:
            snap_parts.append("个股: " + " · ".join(st_chunks))
        commodity_chunk = []
        if gold_p: commodity_chunk.append(f"XAU ${gold_p:,.2f}")
        if wti_p: commodity_chunk.append(f"WTI ${wti_p:,.2f}")
        if dxy_p: commodity_chunk.append(f"DXY {dxy_p:,.3f}")
        if commodity_chunk:
            snap_parts.append("商品: " + " · ".join(commodity_chunk))
        coin_chunk = []
        for k, nm in [("BTC", "BTC"), ("ETH", "ETH"), ("SOL", "SOL")]:
            c = coins.get(k) or {}
            p = c.get("price")
            ch = c.get("change_24h_pct")
            if p is not None:
                coin_chunk.append(f"{nm} ${p:,.2f}({ch:+.2f}%)" if ch is not None else f"{nm} ${p:,.2f}")
        if coin_chunk:
            snap_parts.append("加密: " + " · ".join(coin_chunk))
        if snap_parts:
            price_snap = "\n".join(snap_parts) + "\n"

    fetch_tag = independent.get("status", "")
    source_tag = f"[数据源: 独立分析 · {fetch_tag}]" if independent else "[数据源: 系统API（缺独立分析）]"

    # 决策包
    pack = f"""📊 **v4.1 每日决策包 · {today} 周{weekday}** · {source_tag}
━━━━━━━━━━━━━━━━━━

💰 **账户总览**
权益: ${equity:,.2f} ({pnl:+.2f} / {pnl_pct:+.2f}%)
目标: ${target_eq:,.0f} | 进度: {progress:.1f}% | 剩余: {remaining}天

⚡ **综合评分: {score}/100** — {score_label}
━━━━━━━━━━━━━━━━━━

🎯 **三市场分数 (独立分析)**
{three_market_line}
📊 **系统市场**: {regime} | 恐惧贪婪 FNG: {fng}
🛡️ **风控**: {risk_line} | 保证金: {margin_pct:.1f}%
🚨 **熔断**: {cb_line}
📋 **交易限制**: {daily_trades}/{max_trades} 笔/天
{('━━━━━━━━━━━━━━━━━━\n💹 **实时价格快照**\n' + price_snap) if price_snap else ''}
━━━━━━━━━━━━━━━━━━
🎯 **今日推荐 (独立分析 Top 3)**：{signals_text}

💡 **交易建议**:
{advice}

━━━━━━━━━━━━━━━━━━
📱 实时面板: https://8c91586e8da682.lhr.life/trade2026/
⏰ 本报告自动生成于 {datetime.now().strftime('%H:%M:%S')}"""

    return pack


def main():
    log("=== 每日决策包开始 (三市场独立分析模式) ===")

    # ★ 先确保有独立分析结果
    independent = ensure_independent_analysis()

    state = get_state()
    if not state:
        log("⚠️ 无法获取系统状态，使用备用数据")
        state = {"equity": 0, "total_pnl": 0, "total_pnl_pct": 0, "progress_pct": 0,
                 "remaining_days": 0, "market_regime": "--", "fng_value": 50,
                 "risk_level": "CIRCUIT_BREAKER", "circuit_breaker_active": True,
                 "daily_trades": 0, "max_daily_trades": 3, "margin_usage_pct": 0,
                 "start_equity": 1500, "target_capital": 15000, "position_count": 0}

    cb = get_circuit_breaker()
    signals = get_best_signals()

    pack = build_decision_pack(state, cb, signals, independent)

    log(f"决策包构建完成，长度: {len(pack)} · 使用独立分析={'YES' if independent else 'NO'}")

    # 保存决策包
    today = datetime.now().strftime("%Y%m%d")
    report_dir = os.path.join(WORK_DIR, "reports")
    os.makedirs(report_dir, exist_ok=True)
    report_path = os.path.join(report_dir, f"decision_pack_{today}.md")
    with open(report_path, "w") as f:
        f.write(pack)
    log(f"决策包已保存: {report_path}")

    # 推微信
    try:
        from auto_trading.notifier import send_alert
        send_alert(f"📊 每日决策包 · {datetime.now().strftime('%m/%d')}", pack)
        log("决策包已推送微信")
    except Exception as e:
        log(f"微信推送失败: {e}")

    log("=== 每日决策包完成 ===")


if __name__ == "__main__":
    main()
