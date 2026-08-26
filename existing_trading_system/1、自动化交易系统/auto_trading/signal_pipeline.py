#!/usr/bin/env python3
"""信号管线 v2 — 结构化JSON优先 + markdown报告兜底

职责：
  1. 主路径：从 bitget_v35_scored.json + bitget_scan_result.json 提取结构化交易信号
  2. 兜底路径：解析 v41_daily_report_*.md / v35_daily_report_*.md markdown 报告
  3. 验证信号完整性
  4. 生成标准化的 TradeSignal 列表供规则引擎消费
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import List, Optional

from .config import get_config
from .rule_engine import TradeSignal, SignalType

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

logger = logging.getLogger("auto_trading.signal_pipeline")


class SignalPipeline:
    """信号管线 v2: JSON结构化优先 → markdown兜底"""

    def __init__(self):
        self.config = get_config()

    def extract_from_daily_report(self, report_path: str = None) -> List[TradeSignal]:
        """提取交易信号: 优先从 JSON, 兜底 markdown"""
        # ① 主路径: 结构化 JSON
        signals = self._extract_from_json()
        if signals:
            logger.info(f"从 JSON 提取 {len(signals)} 个信号")
            return signals

        # ② 兜底: markdown 报告
        if report_path is None:
            report_path = self._find_latest_report()
        if report_path and os.path.exists(report_path):
            logger.info(f"从报告提取信号: {report_path}")
            return self._extract_from_markdown(report_path)

        return []

    # ============================================================
    # 主路径: JSON 结构化提取
    # ============================================================

    def _extract_from_json(self) -> List[TradeSignal]:
        """从 bitget_v35_scored.json + bitget_scan_result.json 提取信号。

        ★ 三市场独立分析同步：
        - 优先从 bitget_v35_scored._enhanced.independent_3market.top_recommendations_ranked
          追加提取 美股/黄金/加密 跨市场信号；
        - 独立分析不可用时，回退到原有 Bitget 单市场扫描（仅加密）；
        - 禁止从 system_config.json / v35_config.json 的扫描字段拿美股或黄金行情。
        """
        scored_path = os.path.join(PROJECT_ROOT, "bitget_v35_scored.json")
        scan_path = os.path.join(PROJECT_ROOT, "bitget_scan_result.json")

        if not os.path.exists(scored_path):
            # bitget_v35_scored 不存在时 → 尝试直接从 independent_3market_result_*.json 提取
            return self._extract_from_independent_only()

        try:
            with open(scored_path) as f:
                scored = json.load(f)
        except Exception:
            return []

        ranked = scored.get("ranked", []) if isinstance(scored, dict) else []

        # 加载扫描数据（用于补充价格/量/OI/资金费率）
        scan_data = {}
        if os.path.exists(scan_path):
            try:
                with open(scan_path) as f:
                    scan_data = json.load(f)
            except Exception:
                pass

        signals: List[TradeSignal] = []
        seen = set()

        for item in ranked:
            symbol = item.get("symbol", "")
            base = symbol.replace("USDT", "")
            if not symbol or base in seen:
                continue

            score_dict = item.get("v35_score", {})
            score = float(score_dict.get("total", 0)) if isinstance(score_dict, dict) else 0.0
            if score < self.config.stable.score_threshold:
                continue

            params = item.get("params", {})
            sl_pct = float(params.get("sl_pct", 5.0))
            tp_pct = float(params.get("tp1_pct", 15.0))

            # 判断信号类型：从报告结论区域推断方向
            signal_type, direction = self._classify_signal(symbol, item)

            entry_price = float(item.get("price", 0))
            volume_24h = float(item.get("volume24h_USDT", 0))
            atr_pct = float(item.get("atr_pct", 0))
            funding_rate = float(item.get("fundingRate_pct", 0))

            # 从扫描数据补充
            for t in scan_data.get("tickers", []) if isinstance(scan_data, dict) else []:
                if t.get("symbol") == symbol and entry_price == 0:
                    entry_price = float(t.get("lastPr", t.get("last", 0)))
                    break

            seen.add(base)
            signals.append(TradeSignal(
                symbol=symbol,
                signal_type=signal_type,
                direction=direction,
                entry_price=entry_price,
                stop_loss_pct=sl_pct,
                take_profit_pct=tp_pct,
                score=score,
                volume_24h=volume_24h,
                atr_pct=atr_pct,
                funding_rate=funding_rate,
                gate_passed=True,
                market="crypto",
            ))

        # ★ 追加：三市场独立分析跨市场推荐（美股/黄金/加密）
        enhanced = scored.get("_enhanced", {}) if isinstance(scored, dict) else {}
        ind_block = enhanced.get("independent_3market") if isinstance(enhanced, dict) else None
        if isinstance(ind_block, dict) and ind_block.get("available"):
            ind_signals = self._signals_from_independent_block(ind_block, seen=seen)
            signals.extend(ind_signals)
        else:
            # 兜底：评分快照没带独立分析字段，直接读日志目录的 JSON
            signals.extend(self._extract_from_independent_only(seen=seen))

        return signals

    # ============================================================
    # ★ 三市场独立分析：信号提取
    # ============================================================

    def _find_latest_independent_json(self) -> Optional[str]:
        import glob as _g
        log_dir = os.path.join(PROJECT_ROOT, "logs")
        forced = os.environ.get("INDEPENDENT_3MARKET_JSON")
        if forced and os.path.exists(forced):
            return forced
        cands = sorted(_g.glob(os.path.join(log_dir, "independent_3market_result_*.json")), reverse=True)
        return cands[0] if cands else None

    def _extract_from_independent_only(self, seen: Optional[set] = None) -> List[TradeSignal]:
        """仅从 independent_3market_result_*.json 提取信号（bitget_v35_scored 不存在时兜底）。"""
        path = self._find_latest_independent_json()
        if not path:
            return []
        try:
            with open(path) as f:
                d = json.load(f)
        except Exception:
            return []
        if not isinstance(d, dict) or str(d.get("status") or "").lower() != "ok":
            return []
        block = {
            "available": True,
            "markets": d.get("markets", {}),
            "top_recommendations_ranked": d.get("top_recommendations_ranked", []),
            "summary": d.get("summary", {}),
        }
        return self._signals_from_independent_block(block, seen=seen or set())

    def _signals_from_independent_block(self, block: dict, seen: Optional[set] = None) -> List[TradeSignal]:
        """从独立分析 JSON 块提取标准化 TradeSignal 列表（支持美股/黄金/加密三市场）。

        价格解析策略（独立分析的 entry_notes/sl_notes/tp_notes 常是中文策略描述，不一定含价格）：
        1. 优先直接取推荐对象自带的 entry_price / sl_price / tp_price 数字字段（若有）
        2. 其次从 notes 文本中匹配带货币符号 ($/¥) 或含小数点且有合理数位的数字
        3. 再次回退到 block.markets.{market}.price_snapshot.benchmark 作为当前价估算入场，
           再结合评分默认风险 5% SL 和 RR 推算 TP
        4. 以上都失败则 entry_price 置 0，标记为 info-only（不触发下单）
        """
        signals: List[TradeSignal] = []
        seen = seen if seen is not None else set()
        recs = block.get("top_recommendations_ranked") or []
        markets_block = block.get("markets") or {} if isinstance(block.get("markets"), dict) else {}
        if not isinstance(recs, list):
            return signals
        for r in recs:
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").strip()
            market = str(r.get("market") or "").strip()
            if not sym:
                continue
            key = f"{market}:{sym}"
            if key in seen:
                continue
            try:
                score = float(r.get("score", 0) or 0)
            except (TypeError, ValueError):
                score = 0.0
            # 独立分析门槛：分数≥5.0 且 RR≥2:1 才出信号（更严格≥6.0 标记为强信号）
            try:
                rr = float(r.get("rr", 0) or 0)
            except (TypeError, ValueError):
                rr = 0.0
            if score < 5.0 or rr < 2.0:
                continue
            direction_raw = str(r.get("direction") or "FLAT").upper()
            if "LONG" in direction_raw or "多" in direction_raw:
                direction = "long"
                sig_type = SignalType.BREAKOUT_LONG
            elif "SHORT" in direction_raw or "空" in direction_raw:
                direction = "short"
                sig_type = SignalType.SHORT
            else:
                continue
            # ---- 价格解析（智能分级解析） ----
            import re as _re
            def _smart_parse_price(s: str, label_hint: str = "") -> float:
                """从 notes 中智能抽取价格，过滤掉仓位描述(1/3)、日期(8/13)、百分比(10%)等非价格数字。"""
                if not s:
                    return 0.0
                s = s.replace(",", "")
                # 1) 匹配 $XXX 或 ¥XXX（最可信的价格标志）
                m_money = _re.search(r"[\$¥€£]\s*(\d+(?:\.\d{1,6})?)", s)
                if m_money:
                    try:
                        return float(m_money.group(1))
                    except (TypeError, ValueError):
                        pass
                # 2) 价格区间格式：如 "$4300-$4350" 或 "4300-4350" → 取中间值
                m_range = _re.search(r"(?:[\$¥€£]\s*)?(\d{3,}(?:\.\d+)?)\s*[-~–]\s*(?:[\$¥€£]\s*)?(\d{3,}(?:\.\d+)?)", s)
                if m_range:
                    try:
                        a = float(m_range.group(1)); b = float(m_range.group(2))
                        if a > 0 and b > 0:
                            return round((a + b) / 2, 4)
                    except (TypeError, ValueError):
                        pass
                # 3) 取所有数字，但过滤：a. 分数分子/分母(如 1/3)  b. 日期(如8/13,MM/DD)  c. 百分比 d. 纯个位数
                raw_nums = _re.findall(r"(?<![/\d])(\d{3,}(?:\.\d{1,6})?)(?![/\d%])", s)
                if not raw_nums:
                    # 兜底：如果加密货币常带小数位数 1-2（如 65030.0 是 5 位数以上也算 OK）
                    raw_nums = _re.findall(r"(?<![/\d])(\d+(?:\.\d+)?)(?![/\d%])", s)
                    raw_nums = [n for n in raw_nums if not _re.match(r"^\d{1,2}$", n)]  # 过滤纯 1-2 位整数
                if not raw_nums:
                    return 0.0
                try:
                    # 对剩下数字：取第一个看起来最像价格的（位数最多 / 值最大的通常是价格不是仓位/天数百分比）
                    prices_sorted = sorted([float(n) for n in raw_nums if float(n) > 0], reverse=True)
                    if prices_sorted:
                        return prices_sorted[0]
                except (TypeError, ValueError):
                    pass
                return 0.0

            # 层1：直接字段（若推荐对象已预填）
            entry_price = 0.0
            sl_price = 0.0
            tp_price = 0.0
            try:
                entry_price = float(r.get("entry_price") or 0)
            except (TypeError, ValueError): entry_price = 0.0
            try:
                sl_price = float(r.get("stop_loss_price") or r.get("sl_price") or 0)
            except (TypeError, ValueError): sl_price = 0.0
            try:
                tp_price = float(r.get("take_profit_price") or r.get("tp_price") or 0)
            except (TypeError, ValueError): tp_price = 0.0

            # 层2：从 notes 文本解析
            if entry_price <= 0:
                entry_price = _smart_parse_price(str(r.get("entry_notes") or r.get("entry_zone") or ""), "entry")
            if sl_price <= 0:
                sl_price = _smart_parse_price(str(r.get("sl_notes") or ""), "sl")
            if tp_price <= 0:
                tp_price = _smart_parse_price(str(r.get("tp_notes") or ""), "tp")

            # 层3：用对应市场基准价作兜底（独立分析时 notes 可能是纯中文策略，无价格数字）
            if entry_price <= 0 and isinstance(markets_block, dict):
                bench = None
                mb = markets_block.get(market) or {}
                if isinstance(mb, dict):
                    ps = mb.get("price_snapshot") or {}
                    if isinstance(ps, dict):
                        bench = ps.get("benchmark") or {}
                if isinstance(bench, dict) and bench.get("price"):
                    try:
                        bp = float(bench.get("price") or 0)
                        if bp > 0:
                            entry_price = round(bp, 6)
                            # 默认 SL 5% / TP = SL * max(RR, 3)（估算，仅用于结构完整性）
                            if sl_price <= 0:
                                sl_price = round(entry_price * (0.95 if direction == "long" else 1.05), 6)
                            if tp_price <= 0:
                                tp_price = round(entry_price * (1 + 0.05 * max(rr, 3.0)) if direction == "long" else entry_price * (1 - 0.05 * max(rr, 3.0)), 6)
                    except (TypeError, ValueError):
                        pass

            # 百分比计算
            sl_pct = round((abs(entry_price - sl_price) / entry_price * 100), 2) if (entry_price > 0 and sl_price > 0) else 5.0
            tp_pct = round((abs(tp_price - entry_price) / entry_price * 100), 2) if (entry_price > 0 and tp_price > 0) else (sl_pct * max(rr, 3.0))

            # 合理性保护：entry_price 不应是 1-10 这种极小值（说明解析到了仓位/天数数字），此时置 0 作 info-only
            if 0 < entry_price < 10 and market in ("us_stocks", "gold", "crypto"):
                # 再次 fallback 到 benchmark（上面层3已经做过，没成功的话这里置 0）
                if entry_price < 10:
                    entry_price = 0.0

            seen.add(key)
            signals.append(TradeSignal(
                symbol=sym,
                signal_type=sig_type,
                direction=direction,
                entry_price=entry_price,
                stop_loss_pct=sl_pct,
                take_profit_pct=tp_pct,
                score=score,
                volume_24h=0.0,
                atr_pct=0.0,
                funding_rate=0.0,
                gate_passed=True,
                market=market or "cross_market",
                extra={
                    "source": "independent_3market_analysis",
                    "regime": r.get("regime"),
                    "weight": r.get("weight"),
                    "risk": r.get("risk"),
                    "reason": (r.get("reason") or "")[:200],
                    "rank": r.get("rank"),
                    "entry_price_parsed": entry_price > 0,  # 下游可根据此字段判断是否可执行
                    "entry_notes_original": str(r.get("entry_notes") or r.get("entry_zone") or "")[:200],
                },
            ))
        return signals

    def _classify_signal(self, symbol: str, item: dict) -> tuple:
        """根据报告内容推断信号类型和方向"""
        # 尝试从当日报告读取最终结论来分类
        report_path = self._find_latest_report()
        if report_path and os.path.exists(report_path):
            try:
                with open(report_path, "r", encoding="utf-8") as f:
                    content = f.read()

                # 检查是否在做空推荐中
                short_block = self._extract_section(content, "模块2.5", "模块6")
                if short_block and symbol in short_block:
                    if "✅最终达标" in short_block or "最终达标" in short_block:
                        return SignalType.SHORT, "short"

                # 检查市场方向
                if "BEAR" in content:
                    return SignalType.SHORT, "short"
                elif "BULL" in content:
                    return SignalType.BREAKOUT_LONG, "long"
            except Exception:
                pass

        # 兜底: 根据市场方向文件判断
        regime_path = os.path.join(PROJECT_ROOT, ".last_regime")
        try:
            with open(regime_path) as f:
                regime = f.read().strip()
            if regime == "BEAR":
                return SignalType.SHORT, "short"
        except Exception:
            pass

        return SignalType.BREAKOUT_LONG, "long"

    # ============================================================
    # 兜底路径: markdown 报告解析
    # ============================================================

    def _find_latest_report(self) -> Optional[str]:
        today = datetime.now().strftime("%Y%m%d")
        import glob
        v41_today = os.path.join(PROJECT_ROOT, f"v41_daily_report_{today}.md")
        if os.path.exists(v41_today):
            return v41_today
        v41_files = sorted(glob.glob(os.path.join(PROJECT_ROOT, "v41_daily_report_*.md")), reverse=True)
        if v41_files:
            return v41_files[0]
        path = os.path.join(PROJECT_ROOT, f"v35_daily_report_{today}.md")
        if os.path.exists(path):
            return path
        files = sorted(glob.glob(os.path.join(PROJECT_ROOT, "v35_daily_report_*.md")), reverse=True)
        return files[0] if files else None

    def _extract_from_markdown(self, report_path: str) -> List[TradeSignal]:
        """从 markdown 报告提取信号（兜底路径）"""
        with open(report_path, "r", encoding="utf-8") as f:
            content = f.read()

        signals: List[TradeSignal] = []

        stable = self._parse_stable_signal(content)
        if stable:
            signals.append(stable)

        breakout = self._parse_breakout_signal(content)
        if breakout:
            signals.append(breakout)

        shorts = self._parse_short_signals(content)
        signals.extend(shorts)

        return self._enrich_with_market_data(signals)

    def _parse_stable_signal(self, content: str) -> Optional[TradeSignal]:
        stable_block = self._extract_section(content, "仓位A - 稳仓", "仓位B - 爆发仓")
        if not stable_block:
            return None
        if "❌" in stable_block and "未通过" in stable_block:
            return None
        symbol = self._extract_field(stable_block, r"(?:ETH|BTC|SOL|AVAX)USDT") or ""
        if not symbol:
            m = re.search(r'(?:ETH|BTC|SOL|AVAX)(?:/USDT|USDT)', stable_block)
            if m:
                symbol = m.group(0).replace("/", "")
        direction = "short" if "做空" in stable_block else "long"
        entry = self._extract_price(stable_block, r"入场价.*?\$?([0-9,]+\.[0-9]+)")
        sl_pct = self._extract_pct(stable_block, r"止损.*?(\d+\.?\d*)%")
        tp_pct = self._extract_pct(stable_block, r"(?:目标1|止盈).*?(\d+\.?\d*)%")
        score_match = re.search(r"v3\.[57]\s*评分.*?(\d+\.?\d*)", stable_block)
        return TradeSignal(
            symbol=symbol or "ETHUSDT",
            signal_type=SignalType.STABLE_LONG,
            direction=direction,
            entry_price=entry or 0,
            stop_loss_pct=sl_pct or 2.0,
            take_profit_pct=tp_pct or 6.0,
            score=float(score_match.group(1)) if score_match else 0.0,
            gate_passed=("✅" in stable_block or "通过" in stable_block),
        )

    def _parse_breakout_signal(self, content: str) -> Optional[TradeSignal]:
        breakout_block = self._extract_section(content, "仓位B - 爆发仓", "模块5")
        if not breakout_block:
            return None
        if "无评分" in breakout_block or "无合格" in breakout_block or "无标的" in breakout_block:
            return None
        symbol_match = re.search(r"(?:🔸|🔹)\s*(\w+USDT)", breakout_block)
        score_match = re.search(r"总分.*?(\d+\.?\d*)", breakout_block)
        if not symbol_match:
            return None
        return TradeSignal(
            symbol=symbol_match.group(1),
            signal_type=SignalType.BREAKOUT_LONG,
            direction="long",
            entry_price=0,
            stop_loss_pct=5.0,
            take_profit_pct=15.0,
            score=float(score_match.group(1)) if score_match else 0.0,
        )

    def _parse_short_signals(self, content: str) -> List[TradeSignal]:
        short_block = self._extract_section(content, "模块2.5", "模块6")
        if not short_block:
            return []
        final_match = re.search(r"最终做空达标.*?：\s*(\d+)个", short_block)
        if final_match and int(final_match.group(1)) == 0:
            return []
        signals = []
        for m in re.finditer(r"(\w+USDT).*?✅最终达标", short_block):
            symbol = m.group(1)
            sl_match = re.search(rf"{symbol}.*?止损.*?(\d+\.?\d*)%", short_block)
            tp_match = re.search(rf"{symbol}.*?止盈.*?(\d+\.?\d*)%", short_block)
            score_match = re.search(rf"{symbol}.*?(\d+\.\d+).*?✅.*?✅.*?✅", short_block)
            signals.append(TradeSignal(
                symbol=symbol,
                signal_type=SignalType.SHORT,
                direction="short",
                entry_price=0,
                stop_loss_pct=float(sl_match.group(1)) if sl_match else 8.0,
                take_profit_pct=float(tp_match.group(1)) if tp_match else 24.0,
                score=float(score_match.group(1)) if score_match else 0.0,
            ))
        return signals

    def _enrich_with_market_data(self, signals: List[TradeSignal]) -> List[TradeSignal]:
        scan_path = os.path.join(PROJECT_ROOT, "bitget_scan_result.json")
        scored_path = os.path.join(PROJECT_ROOT, "bitget_v35_scored.json")
        scan_data = {}
        scored_data = {}
        if os.path.exists(scan_path):
            try:
                with open(scan_path) as f:
                    scan_data = json.load(f)
            except Exception:
                pass
        if os.path.exists(scored_path):
            try:
                with open(scored_path) as f:
                    scored_data = json.load(f)
            except Exception:
                pass
        for s in signals:
            tickers = scan_data.get("tickers", []) if isinstance(scan_data, dict) else []
            for t in tickers:
                if t.get("symbol") == s.symbol:
                    s.entry_price = float(t.get("lastPr", t.get("last", s.entry_price)))
                    s.volume_24h = float(t.get("usdtVolume", t.get("volUsdt", 0)))
                    s.funding_rate = float(t.get("fundingRate", 0))
                    break
            crypto = scan_data.get("crypto", []) if isinstance(scan_data, dict) else []
            for c in crypto:
                if c.get("symbol") == s.symbol:
                    s.atr_pct = float(c.get("atr_pct", c.get("atrPct", 0)))
                    s.atr14_value = float(c.get("atr14_pct", c.get("atr14", 0)))
                    if s.entry_price == 0:
                        s.entry_price = float(c.get("price", 0))
                    break
            if isinstance(scored_data, list):
                for sc in scored_data:
                    if sc.get("symbol") == s.symbol:
                        s.score = float(sc.get("total_score", sc.get("totalScore", s.score)))
                        break
        return signals

    # ── 工具 ──

    @staticmethod
    def _extract_section(content: str, start_marker: str, end_marker: str) -> Optional[str]:
        start_idx = content.find(start_marker)
        if start_idx == -1:
            return None
        end_idx = content.find(end_marker, start_idx + len(start_marker))
        return content[start_idx:end_idx if end_idx != -1 else len(content)]

    @staticmethod
    def _extract_field(text: str, pattern: str) -> Optional[str]:
        m = re.search(pattern, text)
        return m.group(0) if m else None

    @staticmethod
    def _extract_price(text: str, pattern: str) -> Optional[float]:
        m = re.search(pattern, text)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
        return None

    @staticmethod
    def _extract_pct(text: str, pattern: str) -> Optional[float]:
        m = re.search(pattern, text)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
        return None


def get_signals(report_path: str = None) -> List[TradeSignal]:
    return SignalPipeline().extract_from_daily_report(report_path)
