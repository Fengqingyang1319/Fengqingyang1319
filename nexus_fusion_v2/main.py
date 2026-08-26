#!/usr/bin/env python3
"""
Nexus Fusion Trading System v2.0 — Main Entry
融合 三市场 v4.1 + Nexus 原始系统

融合特性：
  1. 五维信号引擎 (4D + 宏观三市场维度)
  2. 三模式入场 (突破 + 回调 + 回踩确认)
  3. 融合风控 (18模块 + 黑名单 + 熔断 + EV校验)
  4. 混合仓位 (9步计算 + 三段止盈 + 滚仓 + 本金分份)
  5. AI优化器 (动态参数调整)
  6. 全栈监控 (Web面板 + 多渠道通知)
"""

import argparse
import asyncio
import copy
import logging
import os
import signal as sig_module
import sys
import yaml
from datetime import datetime
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.data_layer import DataLayer
from core.sentiment_gate import SentimentGate
from core.cycle_detector import CycleDetector
from core.direction_engine import DirectionEngine
from core.signal_engine import SignalEngine, SignalResult, SignalLevel, MacroResult
from core.entry_engine import EntryEngine, EntryMode
from core.risk_manager import RiskManager, RuleResult
from core.position_manager import PositionManager
from core.capital_manager import CapitalManager
from core.order_executor import OrderExecutor, OrderSide
from core.macro_analyzer import MacroAnalyzer
from core.ai_optimizer import AIOptimizer
from monitor.alert import AlertManager
from monitor.logger import TradeLogger
from monitor.dashboard import Dashboard
from monitor.web_dashboard import WebDashboard

logger = logging.getLogger("nexus_fusion")


# ─── 日志配置 ───────────────────────────────────────────────

def setup_logging(level: str = "INFO"):
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / f"fusion_{datetime.now().strftime('%Y%m%d')}.log"),
        ],
    )


# ─── 配置加载 ───────────────────────────────────────────────

def load_config() -> dict:
    config_dir = PROJECT_ROOT / "config"
    with open(config_dir / "settings.yaml") as f:
        settings = yaml.safe_load(f)
    with open(config_dir / "risk_params.yaml") as f:
        risk_params = yaml.safe_load(f)
    with open(config_dir / "symbols.yaml") as f:
        symbols = yaml.safe_load(f)
    with open(config_dir / "macro_config.yaml") as f:
        macro_config = yaml.safe_load(f)
    return {
        **settings,
        "risk_params": risk_params,
        "symbols_config": symbols,
        "macro_config": macro_config,
    }


# ─── 交易系统 ───────────────────────────────────────────────

class NexusFusionSystem:
    """Nexus Fusion v2.0 — 融合交易系统"""

    def __init__(self, config: dict):
        self.config = config
        self.risk_config = config.get("risk_params", {})
        self.symbols_config = config.get("symbols_config", {})
        self.macro_config = config.get("macro_config", {})

        # ─── 核心模块 ───
        self.data_layer = DataLayer(config)
        self.sentiment_gate = SentimentGate(config)
        self.cycle_detector = CycleDetector(config)
        self.direction_engine = DirectionEngine(config)
        self.signal_engine = SignalEngine(config)
        self.entry_engine = EntryEngine(config)
        self.risk_manager = RiskManager(
            config, self.risk_config,
            state_dir=str(PROJECT_ROOT / "logs"),
        )
        self.position_manager = PositionManager(config, self.risk_config)
        self.capital_manager = CapitalManager(config, self.risk_config)
        self.order_executor = OrderExecutor(config)
        self.macro_analyzer = MacroAnalyzer(self.data_layer, config)
        self.ai_optimizer = AIOptimizer(config)

        # ─── 监控 ───
        self.alert_manager = AlertManager(config)
        self.trade_logger = TradeLogger()
        self.dashboard = Dashboard()
        self.web_dashboard = WebDashboard(self, config)

        # ─── 运行状态 ───
        self._running = False
        self._mode = config.get("system", {}).get("mode", "paper")
        self._loop_count = 0
        self._consecutive_empty_days = 0
        self._last_macro_result = None
        self._last_signal_results = {}
        self._effective_config = copy.deepcopy(config)

    async def initialize(self):
        logger.info("=" * 60)
        logger.info("  Nexus Fusion v2.0 启动中...")
        logger.info("  融合: 三市场 v4.1 + Nexus 原始系统")
        logger.info("=" * 60)

        await self.data_layer.start()

        initial_capital = float(
            os.getenv("NEXUS_INITIAL_CAPITAL",
                      str(self.config.get("system", {}).get("initial_capital", 10000)))
        )
        self.capital_manager.initialize(initial_capital)
        self.risk_manager.set_account_state(initial_capital, initial_capital)

        self.dashboard.update_status(
            running=True, mode=self._mode, start_time=datetime.now(),
        )

        # 启动 Web 面板 (非阻塞)
        try:
            web_cfg = self.config.get("web", {})
            self.web_dashboard.init_web(
                system=self,
                risk_manager=self.risk_manager,
                position_manager=self.position_manager,
                executor=self.order_executor,
            )
            logger.info(f"Web 面板: http://{web_cfg.get('host', '0.0.0.0')}:{web_cfg.get('port', 8080)}")
        except Exception as e:
            logger.warning(f"Web 面板未启动 (Flask 不可用): {e}")

        logger.info(f"系统就绪 | 模式: {self._mode} | 资金: {initial_capital} USDT")

    async def shutdown(self):
        logger.info("正在关闭...")
        self._running = False
        await self.data_layer.stop()
        self.dashboard.update_status(running=False)
        logger.info("系统已安全关闭")

    async def run_once(self):
        """执行一次完整交易决策循环"""
        self._loop_count += 1
        logger.info(f"--- 循环 #{self._loop_count} ---")

        try:
            # ═══ Step 1: 数据采集 ═══
            top100 = await self.data_layer.fetch_top100()
            logger.info(f"Top100: BTC 24h={top100.btc_change_24h:+.2%} 上涨比={top100.top100_up_ratio:.0%}")

            # ═══ Step 2: 三市场宏观分析 ═══
            macro_result = self.macro_analyzer.run_analysis()
            self._last_macro_result = macro_result

            summary = macro_result.get("summary", {})
            macro_composite = summary.get("macro_composite_score", 0)
            us_regime = summary.get("regime_us_stocks", "SIDEWAYS")
            gold_regime = summary.get("regime_gold", "SIDEWAYS")
            crypto_regime = summary.get("regime_crypto", "SIDEWAYS")
            us_score = summary.get("score_us_stocks_10", 5)
            gold_score = summary.get("score_gold_10", 5)
            crypto_score = summary.get("score_crypto_10", 5)
            fng_value = macro_result.get("markets", {}).get("crypto", {}).get("fng_value")

            logger.info(
                f"三市场: 美股={us_score}/10({us_regime}) 黄金={gold_score}/10({gold_regime}) "
                f"加密={crypto_score}/10({crypto_regime}) FNG={fng_value} 宏观={macro_composite:+.3f}"
            )

            # 构建 MacroResult 供信号引擎使用
            macro_signal_score = self.macro_analyzer.macro_to_signal_score(crypto_score)
            macro_result_obj = MacroResult(
                raw_score=crypto_score,
                signal_score=macro_signal_score,
                label=crypto_regime,
                us_stocks_trend=us_regime,
                gold_trend=gold_regime,
                crypto_trend=crypto_regime,
                fng=fng_value,
                details=f"美股{us_score} 黄金{gold_score} 加密{crypto_score} 宏观{macro_composite:+.3f}",
            )

            # ═══ Step 3: AI 优化器动态调参 ═══
            equity = self.capital_manager.get_total_equity()
            initial = self.config.get("system", {}).get("initial_capital", 10000)
            target = initial * 10  # 目标10倍

            ai_report = self.ai_optimizer.analyze(
                macro_result=macro_result,
                equity=equity,
                initial_capital=initial,
                target_capital=target,
                signal_data={"crypto_score": crypto_score},
                consecutive_empty_days=self._consecutive_empty_days,
            )

            adjustment = ai_report.get("adjustment")
            if adjustment:
                from core.ai_optimizer import StrategyAdjustment
                if isinstance(adjustment, dict):
                    adj_obj = StrategyAdjustment(**adjustment)
                else:
                    adj_obj = adjustment
                if adj_obj.reason:
                    self._effective_config = self.ai_optimizer.adjust_config(self.config, adj_obj)
                    logger.info(f"AI调参: {adj_obj.reason}")

            # ═══ Step 4: 情绪闸门 ═══
            sentiment = self.sentiment_gate.evaluate(
                top100.btc_change_24h, top100.top100_up_ratio
            )
            logger.info(f"情绪闸门: {sentiment.label} (评分={sentiment.score})")

            # ═══ Step 5: 遍历交易对 ═══
            primary = self.symbols_config.get("symbols", {}).get("primary", [])
            altcoins = self.symbols_config.get("symbols", {}).get("altcoins", [])
            all_symbols = primary + altcoins

            symbols_data = {}
            signal_results = {}

            for sym_config in all_symbols:
                symbol = sym_config["symbol"]

                # 情绪差时仅保留 BTC/ETH
                if not sentiment.allow_altcoin and symbol not in ["BTC/USDT", "ETH/USDT"]:
                    continue

                # 黑名单检查
                if self.risk_manager.is_blacklisted(symbol):
                    logger.debug(f"{symbol} 在黑名单中，跳过")
                    continue

                # 获取多周期数据
                for tf in ["1d", "4h", "1h"]:
                    if not self.data_layer.get_candles(symbol, tf):
                        await self.data_layer.fetch_ohlcv(symbol, tf)

                daily_data = self.data_layer.get_indicator_data(symbol, "1d")
                h4_data = self.data_layer.get_indicator_data(symbol, "4h")
                h1_data = self.data_layer.get_indicator_data(symbol, "1h")

                if not daily_data or len(daily_data.get("closes", [])) < 20:
                    continue

                symbols_data[symbol] = daily_data

                # 周期检测
                cycle = self.cycle_detector.detect(daily_data)

                # 方向判定
                direction = self.direction_engine.evaluate(daily_data, h4_data, h1_data)

                # ═══ Step 6: 五维评分 ═══
                signal = self.signal_engine.evaluate(
                    sentiment=sentiment,
                    cycle=cycle,
                    direction=direction,
                    macro_result=macro_result_obj,
                    indicator_data=daily_data,
                )

                signal_results[symbol] = signal

                logger.info(
                    f"{symbol} 五维: 总分={signal.total_score:.1f} "
                    f"(情绪{signal.sentiment_score}+周期{signal.cycle_score}+"
                    f"方向{signal.direction_score}+结构{signal.structure_score:.1f}+"
                    f"宏观{signal.macro_score}) → {signal.level.value}"
                )

                # 记录信号
                self.trade_logger.log_signal({
                    "symbol": symbol,
                    "total_score": signal.total_score,
                    "sentiment_score": signal.sentiment_score,
                    "cycle_score": signal.cycle_score,
                    "direction_score": signal.direction_score,
                    "structure_score": signal.structure_score,
                    "macro_score": signal.macro_score,
                    "level": signal.level.value,
                    "allow_trade": signal.allow_trade,
                })

            self._last_signal_results = signal_results

            # 检查空仓天数
            any_tradable = any(s.allow_trade for s in signal_results.values())
            if not any_tradable:
                self._consecutive_empty_days += 1
            else:
                self._consecutive_empty_days = 0

            # ═══ Step 7: 入场信号生成 (三模式) ═══
            entries = self.entry_engine.generate_entries(symbols_data, signal_results)

            for entry in entries:
                logger.info(
                    f"入场信号: {entry.symbol} {entry.mode.value} {entry.direction} "
                    f"价格={entry.entry_price:.2f} SL={entry.stop_loss:.2f} "
                    f"TP={entry.take_profit:.2f} RR={entry.rr_ratio:.1f} "
                    f"信心={entry.confidence:.2f} | {entry.reason}"
                )

                # ═══ Step 8: 融合风控校验 ═══
                sl_pct = abs(entry.entry_price - entry.stop_loss) / entry.entry_price * 100
                tp_pct = abs(entry.take_profit - entry.entry_price) / entry.entry_price * 100
                signal_score = signal_results[entry.symbol].total_score

                risk = self.risk_manager.assess(
                    symbol=entry.symbol,
                    signal_level=signal_results[entry.symbol].level.value,
                    entry_price=entry.entry_price,
                    stop_loss_pct=sl_pct,
                    take_profit_pct=tp_pct,
                    signal_score=signal_score + crypto_score,  # 融合评分
                    signal_type=entry.mode.value,
                    is_long=(entry.direction == "LONG"),
                    daily_volatility=0.0,
                    market_regime=crypto_regime,
                    existing_exposure=0.0,
                )

                if not risk.approved:
                    logger.warning(f"{entry.symbol} 风控拒绝: {risk.reject_reason}")

                    # 假突破锁定
                    if "false_breakout" in risk.reject_reason.lower():
                        self.risk_manager.add_to_blacklist(
                            entry.symbol, "假突破", 24, false_breakout=True
                        )
                    continue

                logger.info(
                    f"{entry.symbol} 风控通过: EV={risk.ev_pct:.2f}% RR={risk.rr_ratio:.2f} "
                    f"仓位={risk.max_position_size:.2f} 杠杆={risk.max_leverage}x"
                )

                # ═══ Step 9: 仓位计算 (9步) ═══
                pos_result = self.position_manager.calculate(
                    symbol=entry.symbol,
                    direction=entry.direction.lower(),
                    entry_price=entry.entry_price,
                    stop_loss_pct=sl_pct,
                    take_profit_pct=tp_pct,
                    equity=equity,
                    existing_exposure=0.0,
                    leverage=risk.max_leverage,
                    signal_level=signal_results[entry.symbol].level.value,
                )

                if not pos_result.valid:
                    logger.warning(f"{entry.symbol} 仓位计算失败: {pos_result.reason}")
                    continue

                # ═══ Step 10: 执行入场 ═══
                if self._mode == "live":
                    side = OrderSide.BUY if entry.direction == "LONG" else OrderSide.SELL
                    result = await self.order_executor.place_market_order(
                        symbol=entry.symbol,
                        side=side,
                        amount=pos_result.contracts,
                        leverage=risk.max_leverage,
                    )
                    if not result.success:
                        logger.error(f"{entry.symbol} 下单失败: {result.error}")
                        continue

                # 注册持仓
                self.position_manager.register_position(
                    symbol=entry.symbol,
                    direction=entry.direction.lower(),
                    entry_price=entry.entry_price,
                    contracts=pos_result.contracts,
                    sl_price=pos_result.sl_price,
                    tp1_price=pos_result.tp1_price,
                    tp2_price=pos_result.tp2_price,
                    tp3_price=pos_result.tp3_price,
                    leverage=risk.max_leverage,
                    margin=pos_result.margin,
                )

                self.risk_manager.record_trade(entry.symbol)

                self.trade_logger.log_trade({
                    "symbol": entry.symbol,
                    "action": "entry",
                    "mode": entry.mode.value,
                    "direction": entry.direction,
                    "price": entry.entry_price,
                    "amount": pos_result.contracts,
                    "leverage": risk.max_leverage,
                    "stop_loss": pos_result.sl_price,
                    "take_profit": pos_result.tp1_price,
                    "signal_score": signal_score,
                    "ev_pct": risk.ev_pct,
                    "rr_ratio": risk.rr_ratio,
                    "macro_score": crypto_score,
                })

                await self.alert_manager.send_trade_alert(
                    action=f"{entry.mode.value}入场",
                    symbol=entry.symbol,
                    details=f"价格={entry.entry_price} 杠杆={risk.max_leverage}x "
                            f"RR={risk.rr_ratio:.1f} EV={risk.ev_pct:.2f}%",
                )

                logger.info(
                    f"✅ {entry.symbol} {entry.mode.value}入场: "
                    f"仓位={pos_result.position_value:.2f} 保证金={pos_result.margin:.2f} "
                    f"SL={pos_result.sl_price:.2f} TP1={pos_result.tp1_price:.2f}"
                )

            # ═══ Step 11: 持仓管理 (三段止盈 + 滚仓 + 保本) ═══
            for pos in self.position_manager.get_all_positions():
                pos_data = self.data_layer.get_indicator_data(pos.symbol, "1h")
                if not pos_data:
                    continue

                current_price = float(pos_data["closes"][-1])
                closes = pos_data["closes"]
                sma20 = float(closes[-20:].mean()) if len(closes) >= 20 else current_price

                # 信号是否仍然强劲
                sig = self._last_signal_results.get(pos.symbol)
                signal_still_strong = sig and sig.allow_trade

                action = self.position_manager.manage_position(
                    symbol=pos.symbol,
                    current_price=current_price,
                    sma20_value=sma20,
                    signal_still_strong=signal_still_strong,
                )

                act = action.get("action", "hold")

                if act == "hold":
                    continue

                if act in ("tp1", "tp2"):
                    close_ratio = action.get("close_ratio", 0)
                    reason = action.get("reason", "")
                    logger.info(f"💰 {pos.symbol} {reason} (平{close_ratio:.0%})")

                    self.trade_logger.log_trade({
                        "symbol": pos.symbol,
                        "action": f"partial_close_{act}",
                        "direction": pos.direction,
                        "entry_price": pos.entry_price,
                        "exit_price": current_price,
                        "reason": reason,
                    })

                    await self.alert_manager.send_take_profit_alert(
                        symbol=pos.symbol,
                        profit_pct=0,
                        details=reason,
                    )

                elif act in ("full_close", "trailing_close"):
                    reason = action.get("reason", "")
                    logger.info(f"🔴 {pos.symbol} {reason}")

                    self.position_manager.remove_position(pos.symbol)

                    if "stop" in reason.lower() or "loss" in reason.lower():
                        self.risk_manager.record_loss(0, 0)

                    self.trade_logger.log_trade({
                        "symbol": pos.symbol,
                        "action": "exit",
                        "direction": pos.direction,
                        "entry_price": pos.entry_price,
                        "exit_price": current_price,
                        "reason": reason,
                    })

                    await self.alert_manager.send_stop_loss_alert(
                        symbol=pos.symbol,
                        loss_pct=0,
                        details=reason,
                    )

                elif act == "breakeven":
                    reason = action.get("reason", "")
                    logger.info(f"🔄 {pos.symbol} {reason}")

                elif act == "roll":
                    reason = action.get("reason", "")
                    logger.info(f"📈 {pos.symbol} {reason}")

            # ═══ Step 12: 资金管理规则 ═══
            capital_decision = self.capital_manager.check_rules()
            if capital_decision.action.value != "none":
                logger.warning(f"资金管理: {capital_decision.reason}")
                await self.alert_manager.send_risk_alert(
                    alert_type="资金管理",
                    details=capital_decision.reason,
                )

            # ═══ Step 13: 更新仪表盘 ═══
            self.dashboard.update_status(
                signals_generated=len(signal_results),
                last_signal_time=datetime.now().isoformat(),
            )

            logger.info(f"循环完成: 信号={len(signal_results)} 入场={len(entries)} 持仓={len(self.position_manager.get_all_positions())}")

        except Exception as e:
            logger.error(f"交易循环异常: {e}", exc_info=True)
            self.dashboard.add_error(str(e))
            self.trade_logger.log_error("loop_error", str(e))

    async def run(self, interval: int = 60):
        self._running = True
        logger.info(f"主循环启动，间隔 {interval} 秒")

        while self._running:
            try:
                await self.run_once()
            except Exception as e:
                logger.error(f"主循环异常: {e}", exc_info=True)
            await asyncio.sleep(interval)


# ─── CLI ────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Nexus Fusion v2.0 — 融合交易系统",
    )
    parser.add_argument("--mode", choices=["paper", "live"], default="paper",
                        help="运行模式")
    parser.add_argument("--interval", type=int, default=60,
                        help="循环间隔(秒)")
    parser.add_argument("--once", action="store_true",
                        help="仅执行一次")
    parser.add_argument("--log-level", default="INFO",
                        help="日志级别")
    parser.add_argument("--capital", type=float, default=10000,
                        help="初始资金(USDT)")
    parser.add_argument("--web", action="store_true",
                        help="启动Web面板")

    args = parser.parse_args()
    os.environ["NEXUS_INITIAL_CAPITAL"] = str(args.capital)

    setup_logging(args.log_level)
    config = load_config()
    config["system"]["mode"] = args.mode

    system = NexusFusionSystem(config)

    def handle_signal(sig, frame):
        logger.info(f"收到信号 {sig}，正在关闭...")
        system._running = False

    sig_module.signal(sig_module.SIGINT, handle_signal)
    sig_module.signal(sig_module.SIGTERM, handle_signal)

    async def _run():
        await system.initialize()

        # 启动 Web 面板 (后台线程)
        if args.web:
            try:
                import threading
                web_cfg = config.get("web", {})
                web_thread = threading.Thread(
                    target=system.web_dashboard.start,
                    kwargs={"host": web_cfg.get("host", "0.0.0.0"),
                            "port": web_cfg.get("port", 8080)},
                    daemon=True,
                )
                web_thread.start()
                logger.info("Web 面板已启动 (后台线程)")
            except Exception as e:
                logger.warning(f"Web 面板启动失败: {e}")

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
