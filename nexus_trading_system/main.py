#!/usr/bin/env python3
"""
涅克萨斯融合交易系统 — 主入口
NEXUS FUSION TRADING SYSTEM — Main Entry

基于四位交易者（风火、老恶魔、Bit浪浪、tony）融合策略的全自动化交易系统。
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
import yaml
from datetime import datetime
from pathlib import Path

from core import (
    DataLayer, SentimentGate, CycleDetector, DirectionEngine,
    SignalEngine, EntryEngine, RiskManager, PositionManager,
    CapitalManager, OrderExecutor, Direction,
)
from core.order_executor import OrderSide
from monitor import AlertManager, TradeLogger, Dashboard

# ─── 日志配置 ───────────────────────────────────────────────

def setup_logging(level: str = "INFO"):
    """配置日志"""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / f"nexus_{datetime.now().strftime('%Y%m%d')}.log"),
        ],
    )


# ─── 配置加载 ───────────────────────────────────────────────

def load_config() -> dict:
    """加载配置文件"""
    config_dir = Path(__file__).parent / "config"

    with open(config_dir / "settings.yaml", "r") as f:
        settings = yaml.safe_load(f)

    with open(config_dir / "risk_params.yaml", "r") as f:
        risk_params = yaml.safe_load(f)

    with open(config_dir / "symbols.yaml", "r") as f:
        symbols = yaml.safe_load(f)

    return {**settings, "risk_params": risk_params, "symbols_config": symbols}


# ─── 交易系统主循环 ─────────────────────────────────────────

class NexusTradingSystem:
    """涅克萨斯融合交易系统"""

    def __init__(self, config: dict):
        self.config = config
        self.risk_config = config.get("risk_params", {})
        self.symbols_config = config.get("symbols_config", {})

        # 初始化各模块
        self.data_layer = DataLayer(config)
        self.sentiment_gate = SentimentGate(config)
        self.cycle_detector = CycleDetector(config)
        self.direction_engine = DirectionEngine(config)
        self.signal_engine = SignalEngine(config)
        self.entry_engine = EntryEngine(config)
        self.risk_manager = RiskManager(config, self.risk_config)
        self.position_manager = PositionManager(config)
        self.capital_manager = CapitalManager(config, self.risk_config)
        self.order_executor = OrderExecutor(config)

        # 监控
        self.alert_manager = AlertManager(config)
        self.trade_logger = TradeLogger()
        self.dashboard = Dashboard()

        # 运行状态
        self._running = False
        self._mode = config.get("system", {}).get("mode", "paper")

    async def initialize(self):
        """初始化系统"""
        logger = logging.getLogger(__name__)
        logger.info("=" * 60)
        logger.info("  涅克萨斯融合交易系统 (Nexus) 启动中...")
        logger.info("=" * 60)

        # 启动数据层
        await self.data_layer.start()

        # 初始化资金管理
        initial_capital = float(os.getenv("NEXUS_INITIAL_CAPITAL", "10000"))
        self.capital_manager.initialize(initial_capital)
        self.risk_manager.set_account_state(initial_capital, initial_capital)

        # 初始化仪表盘
        self.dashboard.update_status(
            running=True,
            mode=self._mode,
            start_time=datetime.now(),
        )

        logger.info(f"系统初始化完成 | 模式: {self._mode} | 初始资金: {initial_capital} USDT")

    async def shutdown(self):
        """关闭系统"""
        logger = logging.getLogger(__name__)
        logger.info("正在关闭系统...")
        self._running = False
        await self.data_layer.stop()
        self.dashboard.update_status(running=False)
        logger.info("系统已安全关闭")

    async def run_once(self):
        """执行一次完整的交易决策循环"""
        logger = logging.getLogger(__name__)

        try:
            # ─── Step 1: 获取 Top100 数据 + 情绪闸门 ───
            top100 = await self.data_layer.fetch_top100()
            sentiment = self.sentiment_gate.evaluate(
                top100.btc_change_24h, top100.top100_up_ratio
            )
            logger.info(f"情绪: {sentiment.label} (评分={sentiment.score})")

            # ─── Step 2: 遍历所有交易对 ───
            all_symbols = self.symbols_config.get("majors", []) + self.symbols_config.get("altcoins", [])

            for sym_config in all_symbols:
                symbol = sym_config["symbol"]

                # 情绪差时仅保留 BTC/ETH
                if not sentiment.allow_altcoin and symbol not in ["BTC/USDT", "ETH/USDT"]:
                    continue

                # 获取多周期数据
                daily_data = self.data_layer.get_indicator_data(symbol, "1d")
                h4_data = self.data_layer.get_indicator_data(symbol, "4h")
                h1_data = self.data_layer.get_indicator_data(symbol, "1h")

                if not daily_data or not h4_data:
                    await self.data_layer.fetch_ohlcv(symbol, "1d")
                    await self.data_layer.fetch_ohlcv(symbol, "4h")
                    await self.data_layer.fetch_ohlcv(symbol, "1h")
                    daily_data = self.data_layer.get_indicator_data(symbol, "1d")
                    h4_data = self.data_layer.get_indicator_data(symbol, "4h")
                    h1_data = self.data_layer.get_indicator_data(symbol, "1h")

                if not daily_data:
                    continue

                # ─── Step 3: 周期检测 ───
                cycle = self.cycle_detector.detect(daily_data)
                logger.debug(f"{symbol} 周期: {cycle.phase.value} (评分={cycle.score})")

                # ─── Step 4: 方向判定 ───
                direction = self.direction_engine.evaluate(daily_data, h4_data, h1_data)
                logger.debug(f"{symbol} 方向: {direction.direction.value} (共振={direction.resonance})")

                # ─── Step 5: 四维评分 ───
                signal = self.signal_engine.evaluate(sentiment, cycle, direction, daily_data)
                logger.info(f"{symbol} 信号: {signal.details}")

                self.dashboard.update_status(
                    signals_generated=self.dashboard._status["signals_generated"] + 1,
                    last_signal_time=datetime.now().isoformat(),
                )

                # 记录信号
                self.trade_logger.log_signal({
                    "symbol": symbol,
                    "total_score": signal.total_score,
                    "sentiment_score": signal.sentiment_score,
                    "cycle_score": signal.cycle_score,
                    "direction_score": signal.direction_score,
                    "structure_score": signal.structure_score,
                    "level": signal.level.value,
                    "allow_trade": signal.allow_trade,
                })

                if not signal.allow_trade:
                    continue

                # ─── Step 6: 入场评估 ───
                entry = self.entry_engine.evaluate(
                    signal, daily_data, symbol, top100.top100_gainers
                )

                if entry is None:
                    continue

                # ─── Step 7: 风控校验 ───
                risk = self.risk_manager.assess(
                    symbol=symbol,
                    signal_level=signal.level.value,
                    entry_price=entry.price,
                    stop_loss_price=entry.stop_loss,
                )

                if not risk.approved:
                    logger.warning(f"{symbol} 风控拒绝: {risk.reject_reason}")
                    continue

                # ─── Step 8: 执行入场 ───
                trade_amount = risk.max_position_size / entry.price
                side = OrderSide.BUY if entry.direction == "LONG" else OrderSide.SELL

                result = await self.order_executor.place_market_order(
                    symbol=symbol,
                    side=side,
                    amount=trade_amount,
                    leverage=risk.max_leverage,
                )

                if result.success:
                    # 挂止损单
                    await self.order_executor.place_stop_loss(
                        symbol=symbol,
                        side=OrderSide.SELL if entry.direction == "LONG" else OrderSide.BUY,
                        amount=trade_amount,
                        stop_price=entry.stop_loss,
                    )

                    # 注册持仓
                    self.position_manager.update_position(
                        symbol=symbol,
                        entry_price=entry.price,
                        direction=entry.direction,
                        position_size=trade_amount,
                        stop_loss=entry.stop_loss,
                        take_profit=entry.take_profit,
                        current_price=entry.price,
                    )

                    self.risk_manager.record_trade()
                    self.dashboard.update_status(
                        trades_executed=self.dashboard._status["trades_executed"] + 1,
                        last_trade_time=datetime.now().isoformat(),
                    )

                    # 记录交易
                    self.trade_logger.log_trade({
                        "symbol": symbol,
                        "action": "entry",
                        "mode": entry.mode.value,
                        "direction": entry.direction,
                        "price": entry.price,
                        "amount": trade_amount,
                        "leverage": risk.max_leverage,
                        "stop_loss": entry.stop_loss,
                        "take_profit": entry.take_profit,
                        "signal_score": signal.total_score,
                    })

                    # 发送告警
                    await self.alert_manager.send_trade_alert(
                        action=f"{entry.mode.value}入场",
                        symbol=symbol,
                        details=entry.details,
                    )

                    logger.info(f"✅ {symbol} {entry.mode.value}入场成功: {entry.details}")

            # ─── Step 9: 持仓管理 ───
            for pos in self.position_manager.get_all_positions():
                current_data = self.data_layer.get_indicator_data(pos.symbol, "1h")
                if not current_data:
                    continue

                current_price = current_data["closes"][-1]
                action = self.position_manager.evaluate(pos.symbol, current_price, current_data)

                if action.action_type == "move_stop":
                    logger.info(f"🔄 {pos.symbol} {action.reason}")
                elif action.action_type == "partial_close":
                    await self.order_executor.partial_close(
                        symbol=pos.symbol,
                        side=OrderSide.SELL if pos.direction == "LONG" else OrderSide.BUY,
                        amount=pos.position_size,
                        close_ratio=action.close_ratio,
                    )
                    await self.alert_manager.send_take_profit_alert(
                        symbol=pos.symbol,
                        profit_pct=pos.unrealized_pnl_pct,
                        details=action.reason,
                    )
                    logger.info(f"💰 {pos.symbol} {action.reason}")
                elif action.action_type == "full_close":
                    await self.order_executor.close_position(
                        symbol=pos.symbol,
                        side=OrderSide.SELL if pos.direction == "LONG" else OrderSide.BUY,
                        amount=pos.position_size,
                    )
                    self.position_manager.remove_position(pos.symbol)
                    self.risk_manager.record_loss()

                    if pos.unrealized_pnl_pct < 0:
                        await self.alert_manager.send_stop_loss_alert(
                            symbol=pos.symbol,
                            loss_pct=abs(pos.unrealized_pnl_pct),
                            details=action.reason,
                        )
                    else:
                        await self.alert_manager.send_take_profit_alert(
                            symbol=pos.symbol,
                            profit_pct=pos.unrealized_pnl_pct,
                            details=action.reason,
                        )

                    # 记录平仓
                    self.trade_logger.log_trade({
                        "symbol": pos.symbol,
                        "action": "exit",
                        "direction": pos.direction,
                        "entry_price": pos.entry_price,
                        "exit_price": current_price,
                        "pnl_pct": pos.unrealized_pnl_pct,
                        "duration": "",
                        "reason": action.reason,
                    })

                    logger.info(f"🔴 {pos.symbol} {action.reason}")

            # ─── Step 10: 资金规则检查 ───
            capital_decision = self.capital_manager.check_rules()
            if capital_decision.action.value != "none":
                logger.warning(f"资金管理: {capital_decision.reason}")
                await self.alert_manager.send_risk_alert(
                    alert_type="资金管理",
                    details=capital_decision.reason,
                )

        except Exception as e:
            logger.error(f"交易循环异常: {e}", exc_info=True)
            self.dashboard.add_error(str(e))
            self.trade_logger.log_error("loop_error", str(e))

    async def run(self, interval: int = 60):
        """主循环"""
        logger = logging.getLogger(__name__)
        self._running = True

        logger.info(f"主循环启动，间隔 {interval} 秒")

        while self._running:
            try:
                await self.run_once()
            except Exception as e:
                logger.error(f"主循环异常: {e}", exc_info=True)

            await asyncio.sleep(interval)


# ─── CLI 入口 ────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="涅克萨斯融合交易系统 (Nexus Fusion Trading System)",
    )
    parser.add_argument(
        "--mode", choices=["paper", "live"], default="paper",
        help="运行模式: paper(模拟盘) / live(实盘)"
    )
    parser.add_argument(
        "--interval", type=int, default=60,
        help="交易循环间隔 (秒)"
    )
    parser.add_argument(
        "--once", action="store_true",
        help="仅执行一次循环后退出"
    )
    parser.add_argument(
        "--log-level", default="INFO",
        help="日志级别"
    )
    parser.add_argument(
        "--capital", type=float, default=10000,
        help="初始资金 (USDT)"
    )

    args = parser.parse_args()

    # 设置环境变量
    os.environ["NEXUS_INITIAL_CAPITAL"] = str(args.capital)

    # 配置日志
    setup_logging(args.log_level)
    logger = logging.getLogger("nexus")

    # 加载配置
    config = load_config()
    config["system"]["mode"] = args.mode

    # 创建系统实例
    system = NexusTradingSystem(config)

    # 信号处理
    def handle_signal(sig, frame):
        logger.info(f"收到信号 {sig}，正在关闭...")
        system._running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # 运行
    async def _run():
        await system.initialize()
        try:
            if args.once:
                await system.run_once()
            else:
                await system.run(interval=args.interval)
        finally:
            await system.shutdown()

    asyncio.run(_run())


if __name__ == "__main__":
    main()