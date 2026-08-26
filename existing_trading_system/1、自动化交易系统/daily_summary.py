#!/usr/bin/env python3
"""每日交易总结生成器 v1.0 — Plan C v4.1

自动分析当日所有交易，输出：
  1. 交易记录明细
  2. 盈亏总结与关键指标
  3. 策略优化建议

用法：
  python3 daily_summary.py                  # 生成当日总结
  python3 daily_summary.py --date 20260807  # 指定日期
  python3 daily_summary.py --auto           # 自动模式（平仓时触发）
"""

import json, os, sys, time
from datetime import datetime, date, timedelta
from typing import List, Dict

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
LEDGER_PATH = os.path.join(PROJECT_ROOT, "position_ledger.json")


def load_ledger() -> dict:
    with open(LEDGER_PATH) as f:
        return json.load(f)


def get_today_trades(ledger: dict, target_date: str = None) -> List[dict]:
    """筛选指定日期的所有交易（开仓或平仓）"""
    if target_date is None:
        target_date = date.today().strftime("%Y%m%d")
    # 统一日期格式：去除 - 后比较
    target = target_date.replace("-", "")
    trades = []
    for p in ledger.get("positions", []):
        opened = p.get("opened_at", "")[:10].replace("-", "")
        closed = p.get("closed_at", "")[:10].replace("-", "")
        if opened == target or closed == target:
            trades.append(p)
    return trades


def get_live_equity() -> float:
    """从 API 实时获取权益"""
    try:
        import requests, hmac, hashlib, base64
        api_path = os.path.join(PROJECT_ROOT, "bitget_api_config.json")
        with open(api_path) as f:
            cfg = json.load(f)
        ak, sk, pp = cfg["api_key"], cfg["api_secret"], cfg["passphrase"]
        ts = str(int(time.time() * 1000))
        path = "/api/v3/account/assets"
        sig = base64.b64encode(hmac.new(sk.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
        r = requests.get("https://api.bitget.com" + path, headers={
            "ACCESS-KEY": ak, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": pp
        }, timeout=10).json()
        if r.get("code") == "00000":
            return float(r.get("data", {}).get("accountEquity", 0))
    except Exception:
        pass
    from auto_trading.config import get_config
    return get_config().capital.start_equity


def compute_summary(trades: List[dict], equity: float) -> dict:
    """计算交易总结"""
    opens = [t for t in trades if t["status"] == "open"]
    closes = [t for t in trades if t["status"] == "closed"]

    total_pnl = sum(t.get("close_pnl", 0) for t in closes)
    wins = [t for t in closes if t.get("close_pnl", 0) > 0]
    losses = [t for t in closes if t.get("close_pnl", 0) <= 0]

    win_count = len(wins)
    loss_count = len(losses)
    total_count = win_count + loss_count
    win_rate = win_count / total_count * 100 if total_count > 0 else 0

    total_win = sum(t["close_pnl"] for t in wins)
    total_loss = sum(t["close_pnl"] for t in losses)
    avg_win = total_win / win_count if win_count > 0 else 0
    avg_loss = abs(total_loss / loss_count) if loss_count > 0 else 0
    profit_factor = abs(total_win / total_loss) if total_loss != 0 else (999 if total_win > 0 else 0)

    # 方向统计
    long_trades = [t for t in closes if t["direction"] == "long"]
    short_trades = [t for t in closes if t["direction"] == "short"]
    long_pnl = sum(t.get("close_pnl", 0) for t in long_trades)
    short_pnl = sum(t.get("close_pnl", 0) for t in short_trades)

    # 交易对统计
    by_symbol = {}
    for t in closes:
        sym = t["symbol"]
        if sym not in by_symbol:
            by_symbol[sym] = {"pnl": 0, "count": 0, "wins": 0}
        by_symbol[sym]["pnl"] += t.get("close_pnl", 0)
        by_symbol[sym]["count"] += 1
        if t.get("close_pnl", 0) > 0:
            by_symbol[sym]["wins"] += 1

    # 每日交易频率
    daily_trades = total_count  # 今日总交易笔数（完整开+平）

    from auto_trading.config import get_config
    cfg = get_config()
    start_equity = cfg.capital.start_equity
    total_return = (equity - start_equity) / start_equity * 100 if start_equity > 0 else 0

    # v4.1 进度
    days_elapsed = max((date.today() - datetime.strptime(cfg.capital.start_date, "%Y-%m-%d").date()).days, 1)
    target = cfg.capital.target_capital
    progress = (equity - start_equity) / (target - start_equity) * 100 if target > start_equity else 0
    remaining_days = max((datetime.strptime(cfg.capital.end_date, "%Y-%m-%d").date() - date.today()).days, 0)

    return {
        "date": date.today().strftime("%Y-%m-%d"),
        "equity": round(equity, 2),
        "start_equity": start_equity,
        "target": target,
        "total_return_pct": round(total_return, 2),
        "progress_pct": round(progress, 2),
        "days_elapsed": days_elapsed,
        "remaining_days": remaining_days,

        # 当日
        "today_trades": total_count,
        "open_positions": len(opens),
        "today_pnl": round(total_pnl, 2),
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate": round(win_rate, 1),
        "total_win": round(total_win, 2),
        "total_loss": round(total_loss, 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(profit_factor, 2),

        "long_pnl": round(long_pnl, 2),
        "short_pnl": round(short_pnl, 2),
        "by_symbol": by_symbol,
        "closed_trades": closes,
    }


def generate_optimizations(summary: dict) -> List[str]:
    """根据交易数据生成优化建议"""
    tips = []

    if summary["open_positions"] > 0:
        tips.append(f"⚠️ 仍有 {summary['open_positions']} 个未平仓持仓，总结仅在全部平仓后完整")

    wr = summary["win_rate"]
    if summary["today_trades"] > 0:
        if wr >= 60:
            tips.append("✅ 胜率 ≥ 60%，策略运行良好，继续执行")
        elif wr >= 45:
            tips.append("🟡 胜率 45-60%，关注入场时机和多周期共振确认")
        else:
            tips.append("🔴 胜率 < 45%，建议复盘：① 是否逆势开仓？② 止损是否过窄？③ 多周期共振是否严格执行？")

    pf = summary["profit_factor"]
    if summary["today_trades"] > 0:
        if pf >= 2.0:
            tips.append("✅ 盈亏比优秀（PF≥2），盈亏比3:1策略生效")
        elif pf >= 1.0:
            tips.append("🟡 盈亏比可接受（PF≥1），保持止盈纪律")
        else:
            tips.append("🔴 盈亏比 < 1，止损执行正常但止盈不足，检查是否过早手动平仓或止盈设置过远")

    # 方向分析
    if summary["long_pnl"] < -5 and summary["short_pnl"] >= 0:
        tips.append("💡 做多亏损、做空盈利 → 市场偏空，建议继续 BEAR 模式只做空")
    elif summary["short_pnl"] < -5 and summary["long_pnl"] >= 0:
        tips.append("💡 做空亏损、做多盈利 → 市场偏多，建议切换 BULL 模式只做多")

    # 交易频率
    if summary["today_trades"] == 0:
        tips.append("📊 今日无交易完成。系统可能在等待更好的入场信号（这是正确的风控行为）")
    elif summary["today_trades"] >= 3:
        tips.append("📊 今日交易 ≥ 3 笔，已达日上限。如果质量下降考虑收紧入场标准")

    # 进度分析
    progress = summary["progress_pct"]
    if progress < -2:
        tips.append(f"📉 净值回落 -{abs(progress):.1f}%，触发 DRAWDOWN 保护模式")
    elif progress < 5:
        tips.append(f"🌱 进度 {progress:.1f}%，处于 SEEDING 阶段，重点是保护本金")
    elif progress < 30:
        tips.append(f"📈 进度 {progress:.1f}%，爬坡期，可适当增加仓位置信度")
    else:
        tips.append(f"🚀 进度 {progress:.1f}%，加速中，注意锁定利润")

    # 交易对集中度
    by_sym = summary.get("by_symbol", {})
    if len(by_sym) == 1 and list(by_sym.values())[0]["count"] >= 3:
        tips.append("⚠️ 过度集中在单一币种，注意分散风险")

    return tips


def generate_report(summary: dict, optimizations: List[str], trades: List[dict]) -> str:
    """生成 Markdown 格式的每日交易总结"""
    lines = []
    lines.append(f"# Plan C v4.1 每日交易总结 — {summary['date']}")
    lines.append("")
    lines.append("## 一、账户概览")
    lines.append("")
    lines.append(f"| 指标 | 数值 |")
    lines.append(f"|------|------|")
    lines.append(f"| 当前权益 | ${summary['equity']:,.2f} |")
    lines.append(f"| 初始资金 | ${summary['start_equity']:,.2f} |")
    lines.append(f"| 整体收益率 | {summary['total_return_pct']:+.2f}% |")
    lines.append(f"| 目标达成率 | {summary['progress_pct']:.2f}% |")
    lines.append(f"| 目标资金 | ${summary['target']:,.0f} |")
    lines.append(f"| 已用天数 | {summary['days_elapsed']} 天 |")
    lines.append(f"| 剩余天数 | {summary['remaining_days']} 天 |")
    lines.append("")

    lines.append("## 二、当日交易记录")
    lines.append("")
    if summary["today_trades"] == 0:
        lines.append("> 今日无完成交易。")
    else:
        lines.append("| # | 交易对 | 方向 | 入场价 | 平仓价 | PnL | 原因 |")
        lines.append("|---|--------|------|--------|--------|-----|------|")
        for i, t in enumerate(summary["closed_trades"], 1):
            direction = "📈 多" if t["direction"] == "long" else "📉 空"
            pnl_icon = "🟢" if t.get("close_pnl", 0) > 0 else "🔴"
            lines.append(f"| {i} | {t['symbol']} | {direction} | ${t['entry_price']:,.4f} | ${t.get('close_price', 0):,.4f} | {pnl_icon} ${t.get('close_pnl', 0):+,.2f} | {t.get('close_reason', '')} |")
    lines.append("")

    if summary["open_positions"] > 0:
        lines.append("### 未平仓持仓")
        lines.append("")
        for t in trades:
            if t["status"] == "open":
                lines.append(f"- {t['symbol']} {t['direction']} @${t['entry_price']:,.4f}  保证金: ${t['margin']:.2f}")
        lines.append("")

    lines.append("## 三、盈亏分析")
    lines.append("")
    if summary["today_trades"] > 0:
        lines.append(f"| 指标 | 数值 |")
        lines.append(f"|------|------|")
        lines.append(f"| 当日净盈亏 | ${summary['today_pnl']:+,.2f} |")
        lines.append(f"| 胜率 | {summary['win_rate']:.1f}% ({summary['win_count']}赢/{summary['loss_count']}输) |")
        lines.append(f"| 总盈利 | ${summary['total_win']:,.2f} |")
        lines.append(f"| 总亏损 | ${summary['total_loss']:,.2f} |")
        lines.append(f"| 平均盈利 | ${summary['avg_win']:,.2f} |")
        lines.append(f"| 平均亏损 | ${summary['avg_loss']:,.2f} |")
        lines.append(f"| 盈亏比(Profit Factor) | {summary['profit_factor']:.2f} |")
        lines.append(f"| 做多 PnL | ${summary['long_pnl']:+,.2f} |")
        lines.append(f"| 做空 PnL | ${summary['short_pnl']:+,.2f} |")
        lines.append("")

        # 交易对统计
        if summary["by_symbol"]:
            lines.append("### 按交易对")
            lines.append("")
            lines.append("| 交易对 | 笔数 | 胜率 | PnL |")
            lines.append("|--------|------|------|-----|")
            for sym, stat in sorted(summary["by_symbol"].items(), key=lambda x: x[1]["pnl"], reverse=True):
                wr_sym = stat["wins"] / stat["count"] * 100 if stat["count"] > 0 else 0
                lines.append(f"| {sym} | {stat['count']} | {wr_sym:.0f}% | ${stat['pnl']:+,.2f} |")
            lines.append("")

    if summary["today_trades"] == 0:
        lines.append("> 今日尚无完成交易，盈亏分析将在持仓平仓后更新。")
        lines.append("")

    lines.append("## 四、优化建议")
    lines.append("")
    for i, tip in enumerate(optimizations, 1):
        lines.append(f"{i}. {tip}")
    lines.append("")

    lines.append("---")
    lines.append(f"*生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*")
    lines.append(f"*系统版本: Plan C v4.1*")

    return "\n".join(lines)


def run(target_date: str = None, auto_mode: bool = False):
    """生成每日总结"""
    ledger = load_ledger()
    equity = get_live_equity()
    trades = get_today_trades(ledger, target_date)
    summary = compute_summary(trades, equity)
    optimizations = generate_optimizations(summary)

    # 自动模式下，如果还有未平仓，不生成完整报告
    if auto_mode and summary["open_positions"] > 0:
        return

    report = generate_report(summary, optimizations, trades)

    # 保存到文件
    date_str = target_date or date.today().strftime("%Y%m%d")
    report_path = os.path.join(PROJECT_ROOT, f"daily_summary_{date_str}.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)

    print(f"✅ 每日交易总结已生成: {report_path}")
    print(f"   权益: ${summary['equity']:,.2f} | 今日PnL: ${summary['today_pnl']:+,.2f} | "
          f"胜率: {summary['win_rate']:.1f}% | 完成: {summary['today_trades']}笔")
    return report_path


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Plan C v4.1 每日交易总结")
    parser.add_argument("--date", type=str, help="指定日期 (YYYYMMDD)")
    parser.add_argument("--auto", action="store_true", help="自动模式(有未平仓则跳过)")
    args = parser.parse_args()
    run(target_date=args.date, auto_mode=args.auto)
