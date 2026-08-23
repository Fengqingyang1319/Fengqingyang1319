#!/usr/bin/env python3
"""智能化自动交易系统 v1.0 — 主入口

三层架构：
  1. 规则引擎 — 硬约束防线（不可绕过）
  2. AI 策略优化 — 动态参数调整
  3. Web 监控面板 — 实时状态可视化

运行模式：
  python -m auto_trading.main web              — 启动 Web 监控面板 (dry-run)
  python -m auto_trading.main web --live       — 启动 Web 监控面板 (实盘)
  python -m auto_trading.main run              — 执行一次信号分析+规则检查 (dry-run)
  python -m auto_trading.main run --live       — 执行一次信号分析+自动下单 (实盘)
  python -m auto_trading.main monitor          — 仅启动后台风控监控
  python -m auto_trading.main analyze          — 仅运行 AI 策略分析
  python -m auto_trading.main hourly           — 每小时智能交易 (v4 主模式)
  python hourly_runner.py                      — 每小时智能交易 (直接运行)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime

# 确保项目根在 sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def setup_logging(level: str = "INFO"):
    """配置日志"""
    log_dir = os.path.join(PROJECT_ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台
    sh = logging.StreamHandler()
    sh.setLevel(getattr(logging, level.upper(), logging.INFO))
    sh.setFormatter(fmt)

    # 文件
    today = datetime.now().strftime("%Y%m%d")
    fh = logging.FileHandler(
        os.path.join(log_dir, f"auto_trading_{today}.log"),
        mode="a", encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.handlers.clear()
    root.addHandler(sh)
    root.addHandler(fh)

    # 抑制第三方库日志
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


# ============================================================
# 模式：analyze — AI 策略分析
# ============================================================

def cmd_analyze():
    """运行 AI 策略分析"""
    from auto_trading.ai_optimizer import get_optimizer

    print("\n" + "=" * 60)
    print("AI 策略分析")
    print("=" * 60)

    opt = get_optimizer()
    analysis = opt.analyze()

    print(f"\n📊 市场状态: {analysis['market_regime']}")
    print(f"  恐惧贪婪: {analysis['fng']}")
    print(f"  宏观评分: {analysis['macro_score']}")

    print(f"\n📈 进度追踪:")
    print(f"  当前权益: ${analysis['equity']:,.2f}")
    print(f"  目标达成率: {analysis['progress_pct']:.1f}%")
    print(f"  阶段: {analysis['progress_stage']}")
    print(f"  剩余天数: {analysis['remaining_days']}")
    print(f"  需日收益率: {analysis['required_daily_return_pct']:.2f}%")

    print(f"\n🔧 策略调整:")
    adj = analysis['adjustment']
    print(f"  评分门槛: {adj['score_threshold_adjust']:+.1f}")
    print(f"  持仓上限: {adj['max_positions_adjust']:+d}")
    print(f"  稳仓权重: {adj['weight_stable_adjust']:+.0%}")
    print(f"  爆发仓权重: {adj['weight_breakout_adjust']:+.0%}")
    print(f"  日风险上限: {adj['daily_risk_cap_adjust']:+.1%}")
    print(f"  原因: {adj['reason']}")

    print(f"\n📋 有效参数:")
    ep = analysis['effective_params']
    print(f"  爆发仓评分门槛: {ep['breakout_score_threshold']:.1f}")
    print(f"  做空评分门槛: {ep['short_score_threshold']:.1f}")
    print(f"  最大持仓: {ep['max_positions']} 笔")
    print(f"  稳仓权重: {ep['stable_weight']:.0%}")
    print(f"  爆发仓权重: {ep['breakout_weight']:.0%}")
    print(f"  日风险上限: {ep['daily_risk_cap_pct']:.1%}")

    print(f"\n{'=' * 60}\n")


# ============================================================
# 模式：run — 信号分析+规则检查
# ============================================================

def cmd_run(dry_run: bool = True):
    """执行信号分析 + 规则检查"""
    from auto_trading.config import get_config
    from auto_trading.executor import create_executor
    from auto_trading.rule_engine import TradeSignal, SignalType, RuleResult, get_rule_engine
    from auto_trading.signal_pipeline import get_signals
    from auto_trading.ai_optimizer import get_optimizer

    print("\n" + "=" * 60)
    print(f"智能化交易系统 v1.0 — 信号分析")
    print(f"模式: {'DRY RUN (模拟)' if dry_run else 'LIVE (实盘)'}")
    print("=" * 60)

    # 1. AI 策略优化
    print("\n[1/4] AI 策略分析...")
    opt = get_optimizer()
    analysis = opt.analyze()
    print(f"  市场: {analysis['market_regime']} | 进度: {analysis['progress_pct']:.1f}%")
    print(f"  阶段: {analysis['progress_stage']} | 剩余: {analysis['remaining_days']}天")

    # 2. 提取信号
    print("\n[2/4] 提取交易信号...")
    signals = get_signals()
    if not signals:
        print("  ⚠️ 未从报告中提取到有效信号")
    else:
        for s in signals:
            print(f"  📡 {s.symbol} | {s.signal_type.value} | 评分:{s.score:.1f} | "
                  f"止损:{s.stop_loss_pct:.1f}% 止盈:{s.take_profit_pct:.1f}%")

    # 3. 规则检查
    print("\n[3/4] 规则引擎检查...")
    engine = get_rule_engine()
    approved = 0
    rejected = 0

    for signal in signals:
        result = engine.check_signal(signal)
        status = "✅ APPROVED" if result.approved else f"❌ {result.result.value}"
        print(f"  {signal.symbol} [{signal.signal_type.value}] → {status}")
        if result.approved:
            print(f"    仓位: ${result.suggested_position_size:,.2f} | "
                  f"保证金: ${result.suggested_margin:,.2f} | "
                  f"止损: {result.suggested_sl_price} | 止盈: {result.suggested_tp_price}")
            approved += 1
        else:
            print(f"    原因: {result.reason}")
            rejected += 1

    print(f"\n  结果: {approved} 通过 / {rejected} 拒绝")

    # 4. 执行（如果是实盘模式）
    if dry_run or approved == 0:
        print("\n[4/4] 执行: 跳过（DRY RUN 或无通过信号）")
    else:
        print("\n[4/4] 执行下单...")
        executor = create_executor(dry_run=False)
        if executor is None:
            print("  ❌ 执行器初始化失败（API Key未配置？）")
            return

        for signal in signals:
            result = engine.check_signal(signal)
            if not result.approved:
                continue

            from auto_trading.executor import OrderSide, OrderType, OrderRequest

            # 计算合约张数
            size = executor.calc_contract_size(signal.symbol, result.suggested_position_size)
            if size <= 0:
                print(f"  ❌ {signal.symbol} 无法计算合约张数")
                continue

            side = OrderSide.BUY if signal.direction == "long" else OrderSide.SELL

            print(f"  📤 {signal.symbol} {side.value} size={size} margin=${result.suggested_margin:.2f}")

            order = executor.place_market_order(signal.symbol, side, size)
            if order.success:
                print(f"    ✅ 订单: {order.order_id}")
                # 设置止盈止损
                executor.set_stop_profit_loss(
                    signal.symbol,
                    "long" if signal.direction == "long" else "short",
                    result.suggested_sl_price,
                    result.suggested_tp_price,
                )
                print(f"    🎯 止损: {result.suggested_sl_price} / 止盈: {result.suggested_tp_price}")
                engine.record_trade(signal)
            else:
                print(f"    ❌ 下单失败: {order.error}")

    print(f"\n{'=' * 60}\n")


# ============================================================
# 模式：monitor — 后台风控
# ============================================================

def cmd_monitor(dry_run: bool = True):
    """仅启动后台风控监控"""
    from auto_trading.executor import create_executor
    from auto_trading.risk_controller import create_risk_controller

    print("\n启动后台风控监控...")
    executor = create_executor(dry_run=dry_run)
    rc = create_risk_controller(executor)

    def on_alert(snap):
        print(f"\n⚠️ [{snap.risk_level}] {'; '.join(snap.alerts)}")

    rc.on_alert = on_alert
    rc.start_monitoring()

    print("风控监控运行中... (Ctrl+C 停止)")
    try:
        while True:
            import time
            time.sleep(2)
            snap = rc.snapshot()
            print(f"\r💰 ${snap.equity:,.2f} | "
                  f"保证金:{snap.margin_usage_pct:.1f}% | "
                  f"日PnL:${snap.daily_pnl:+,.2f} | "
                  f"持仓:{len(snap.positions)} | "
                  f"{snap.risk_level}",
                  end="", flush=True)
    except KeyboardInterrupt:
        print("\n停止监控")
        rc.stop_monitoring()


# ============================================================
# 模式：hourly — 每小时智能交易 (v4)
# ============================================================

def cmd_hourly():
    """运行 v4 每小时智能交易管线"""
    import subprocess
    runner = os.path.join(PROJECT_ROOT, "hourly_runner.py")
    print("\n启动 Plan C v4 每小时智能交易...")
    print(f"日志: logs/hourly_{datetime.now().strftime('%Y%m%d')}.jsonl")
    print("按 Ctrl+C 停止\n")
    subprocess.run([sys.executable, runner])


# ============================================================
# main
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="智能化自动交易系统 v1.0",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m auto_trading.main web              # 启动 Web 面板 (模拟)
  python -m auto_trading.main web --live       # 启动 Web 面板 (实盘)
  python -m auto_trading.main run              # 信号分析 (模拟)
  python -m auto_trading.main run --live       # 信号分析+自动下单 (实盘)
  python -m auto_trading.main monitor          # 后台风控监控
  python -m auto_trading.main analyze          # AI 策略分析
        """,
    )
    parser.add_argument("mode", choices=["web", "run", "monitor", "analyze", "hourly"],
                        help="运行模式")
    parser.add_argument("--live", action="store_true",
                        help="实盘模式（默认模拟）")
    parser.add_argument("--auto", action="store_true",
                        help="自动判断模式：日期≥2026-08-11自动切实盘，否则DRY-RUN")
    parser.add_argument("--port", type=int, default=8090,
                        help="Web 面板端口 (默认: 8090)")
    parser.add_argument("--host", type=str, default="0.0.0.0",
                        help="Web 面板监听地址 (默认: 0.0.0.0)")
    parser.add_argument("--debug", action="store_true",
                        help="Flask 调试模式")
    parser.add_argument("--log-level", type=str, default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="日志级别")

    args = parser.parse_args()

    setup_logging(args.log_level)

    # --auto 模式：根据日期自动判断DRY-RUN还是LIVE
    if args.auto:
        from auto_trading.config import is_live_mode
        args.live = is_live_mode()
        mode_str = "LIVE (实盘)" if args.live else "DRY-RUN (模拟)"
        print(f"⚡ 自动模式：今日 = {mode_str}")

    if args.mode == "analyze":
        cmd_analyze()
    elif args.mode == "run":
        cmd_run(dry_run=not args.live)
    elif args.mode == "monitor":
        cmd_monitor(dry_run=not args.live)
    elif args.mode == "hourly":
        cmd_hourly()
    elif args.mode == "web":
        from auto_trading.web_dashboard import start_web
        start_web(host=args.host, port=args.port, debug=args.debug,
                  dry_run=not args.live)


if __name__ == "__main__":
    main()
