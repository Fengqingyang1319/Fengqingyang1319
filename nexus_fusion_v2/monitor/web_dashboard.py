#!/usr/bin/env python3
"""Nexus Fusion v2.0 — Web 实时监控面板 (Flask)

提供 HTTP 监控接口与可视化面板：

  - GET  /                       — 监控面板 HTML (5 秒 fetch 轮询自动刷新)
  - GET  /api/state              — 完整系统状态 JSON
                                    (account / positions / signals / risk / macro)
  - POST /api/emergency-stop     — 紧急停止 (平所有仓位 + 激活熔断)
  - POST /api/reset-circuit-breaker — 手动解除熔断 (需二次确认)
  - GET  /api/daily-summary      — 当日交易摘要

Flask 为 **可选依赖**：``__init__`` 内延迟导入，未安装时系统仍可运行
(``self.flask_available=False``，调用 ``start()`` 会抛出可读错误)。

设计为独立类 :class:`WebDashboard`，接收交易系统实例 (``system``)。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ============================================================
# 内联 HTML 模板 (render_template_string 安全：无 Jinja 定界符)
# ============================================================

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Nexus Fusion v2.0 · 监控面板</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { background: #0a0a0a; color: #fff; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display",
                 "PingFang SC", "Segoe UI", sans-serif;
    min-height: 100vh; padding: 0 0 48px; line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 880px; margin: 0 auto; padding: 20px; }
  h1 { font-size: 20px; font-weight: 700; margin-bottom: 4px; }
  .sub { font-size: 12px; color: rgba(255,255,255,0.4); margin-bottom: 18px; }

  /* Hero */
  .hero {
    background: linear-gradient(145deg, #1a1a2e, #16162a);
    border-radius: 22px; padding: 26px 24px; margin-bottom: 16px;
    position: relative; overflow: hidden;
  }
  .hero-top { display: flex; justify-content: space-between; align-items: flex-start; }
  .hero-label { font-size: 12px; color: rgba(255,255,255,0.5); letter-spacing: 1px; text-transform: uppercase; }
  .badge { font-size: 12px; padding: 5px 12px; border-radius: 16px; font-weight: 600; }
  .badge-live { background: rgba(74,222,128,0.15); color: #4ade80; }
  .badge-dry  { background: rgba(251,191,36,0.15); color: #fbbf24; }
  .badge-cb   { background: rgba(239,68,68,0.15); color: #ef4444; }
  .equity { font-size: 48px; font-weight: 800; letter-spacing: -2px; margin-top: 6px; }
  .change { font-size: 17px; font-weight: 600; margin-top: 4px; }
  .up   { color: #4ade80; }
  .down { color: #ef4444; }
  .meta { display: grid; grid-template-columns: repeat(4,1fr); gap: 14px; margin-top: 18px; }
  .meta-label { font-size: 11px; color: rgba(255,255,255,0.4); }
  .meta-value { font-size: 15px; font-weight: 600; margin-top: 2px; }

  /* Cards */
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-top: 14px; }
  .card { background: #16161e; border-radius: 18px; padding: 20px 18px; }
  .card.wide { grid-column: span 2; }
  .card-label { font-size: 12px; color: rgba(255,255,255,0.45); margin-bottom: 12px; font-weight: 500; }
  .card-value { font-size: 22px; font-weight: 700; letter-spacing: -0.5px; }
  .card-sub { font-size: 12px; color: rgba(255,255,255,0.4); margin-top: 8px; }

  /* Signal 5D bars */
  .bar-row { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
  .bar-row:last-child { margin-bottom: 0; }
  .bar-name { width: 72px; font-size: 13px; color: rgba(255,255,255,0.6); }
  .bar-track { flex: 1; height: 7px; background: rgba(255,255,255,0.08); border-radius: 4px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 4px; transition: width 0.6s ease; background: linear-gradient(90deg,#3b82f6,#60a5fa); }
  .bar-val { width: 44px; text-align: right; font-size: 13px; font-weight: 600; }

  /* Macro scores */
  .mkt-row { display: flex; align-items: center; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,0.05); }
  .mkt-row:last-child { border-bottom: none; }
  .mkt-name { font-size: 14px; color: rgba(255,255,255,0.7); }
  .mkt-score { font-size: 16px; font-weight: 700; }
  .mkt-regime { font-size: 11px; padding: 2px 8px; border-radius: 8px; margin-left: 8px; }
  .reg-bull { background: rgba(74,222,128,0.15); color: #4ade80; }
  .reg-bear { background: rgba(239,68,68,0.15); color: #ef4444; }
  .reg-side { background: rgba(251,191,36,0.15); color: #fbbf24; }

  /* Positions table */
  table { width: 100%; border-collapse: collapse; }
  th, td { padding: 9px 8px; text-align: left; font-size: 13px; border-bottom: 1px solid rgba(255,255,255,0.05); }
  th { color: rgba(255,255,255,0.4); font-weight: 500; font-size: 11px; text-transform: uppercase; }
  td.sym { font-weight: 700; }
  .side-long  { color: #4ade80; }
  .side-short { color: #ef4444; }
  .empty { text-align: center; padding: 26px; color: rgba(255,255,255,0.3); font-size: 13px; }

  /* Risk indicators */
  .risk-grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 10px; }
  .risk-item { text-align: center; padding: 8px 4px; background: #0f0f18; border-radius: 12px; }
  .risk-label { font-size: 10px; color: rgba(255,255,255,0.4); }
  .risk-value { font-size: 16px; font-weight: 700; margin-top: 4px; }

  /* Alerts */
  .alert { background: rgba(239,68,68,0.08); border: 1px solid rgba(239,68,68,0.3); border-radius: 12px; padding: 10px 14px; font-size: 13px; color: #fca5a5; margin-bottom: 8px; }

  /* Buttons */
  .actions { display: flex; gap: 10px; margin-top: 18px; }
  .btn { flex: 1; padding: 14px; border-radius: 14px; font-size: 14px; font-weight: 600; text-align: center; cursor: pointer; border: none; transition: opacity 0.2s; }
  .btn:hover { opacity: 0.85; }
  .btn-emergency { background: #ef4444; color: #fff; }
  .btn-reset { background: rgba(251,191,36,0.15); color: #fbbf24; border: 1px solid rgba(251,191,36,0.3); }
  .btn-refresh { background: rgba(255,255,255,0.06); color: rgba(255,255,255,0.6); }

  .ts { text-align: right; font-size: 11px; color: rgba(255,255,255,0.25); margin-top: 8px; }
  .disclaimer { text-align: center; font-size: 11px; color: rgba(255,255,255,0.2); margin-top: 14px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Nexus Fusion v2.0</h1>
  <div class="sub">融合交易系统 · 实时监控面板</div>

  <!-- Hero -->
  <div class="hero">
    <div class="hero-top">
      <div class="hero-label">账户权益</div>
      <div class="badge badge-dry" id="statusBadge">初始化</div>
    </div>
    <div class="equity" id="equity">$0.00</div>
    <div class="change" id="pnlChange">--</div>
    <div class="meta">
      <div><div class="meta-label">起始资金</div><div class="meta-value" id="startEquity">--</div></div>
      <div><div class="meta-label">目标资金</div><div class="meta-value" id="targetEquity">--</div></div>
      <div><div class="meta-label">进度</div><div class="meta-value" id="progressPct">--</div></div>
      <div><div class="meta-label">剩余天数</div><div class="meta-value" id="remainingDays">--</div></div>
    </div>
  </div>

  <!-- Risk status -->
  <div class="card wide">
    <div class="card-label">🛡️ 风险状态</div>
    <div class="risk-grid">
      <div class="risk-item"><div class="risk-label">熔断</div><div class="risk-value" id="circuitBreaker" style="color:#4ade80;">NORMAL</div></div>
      <div class="risk-item"><div class="risk-label">黑名单数</div><div class="risk-value" id="blacklistCount">0</div></div>
      <div class="risk-item"><div class="risk-label">今日交易</div><div class="risk-value" id="dailyTrades">0/0</div></div>
    </div>
    <div class="card-sub" id="riskExtra">日风险上限: -- · 日亏损: --</div>
  </div>

  <!-- Signal 5D breakdown -->
  <div class="grid">
    <div class="card">
      <div class="card-label">⚡ 信号评分 (五维)</div>
      <div id="signalBars"><div class="empty">加载中...</div></div>
      <div class="card-sub" id="signalLevel">等级: --</div>
    </div>

    <!-- Three-market macro scores -->
    <div class="card">
      <div class="card-label">🌐 三市场宏观</div>
      <div id="macroScores"><div class="empty">加载中...</div></div>
      <div class="card-sub" id="macroExtra">FNG: -- · 综合: --</div>
    </div>
  </div>

  <!-- Positions -->
  <div class="card wide" style="margin-top:14px;">
    <div class="card-label">📋 活跃持仓 (<span id="posCount">0</span>)</div>
    <div id="positionsWrap"><div class="empty">暂无持仓</div></div>
  </div>

  <!-- Alerts -->
  <div id="alertsWrap" style="margin-top:14px;"></div>

  <!-- Actions -->
  <div class="actions">
    <button class="btn btn-emergency" onclick="emergencyStop()">🛑 紧急停止</button>
    <button class="btn btn-reset" onclick="resetCircuitBreaker()">🔓 解除熔断</button>
    <button class="btn btn-refresh" onclick="refresh()">🔄 刷新</button>
  </div>

  <div class="ts" id="timestamp">--</div>
  <div class="disclaimer">Nexus Fusion v2.0 · 仅供交易系统监控使用</div>
</div>

<script>
function fmt(v, d) {
  d = (d == null) ? 2 : d;
  return (Number(v) || 0).toLocaleString('en-US', {minimumFractionDigits:d, maximumFractionDigits:d});
}

function regimeClass(r) {
  var s = String(r || '').toLowerCase();
  if (s.indexOf('bull') >= 0) return 'reg-bull';
  if (s.indexOf('bear') >= 0) return 'reg-bear';
  return 'reg-side';
}

function refresh() {
  fetch('/api/state').then(function(r){ return r.json(); }).then(function(data){
    // Account
    document.getElementById('equity').textContent = '$' + fmt(data.equity);
    var pnl = data.total_pnl || 0;
    var pnlPct = data.total_pnl_pct || 0;
    var ch = document.getElementById('pnlChange');
    ch.textContent = (pnl >= 0 ? '+' : '') + '$' + fmt(pnl) + '  (' + (pnlPct >= 0 ? '+' : '') + pnlPct.toFixed(2) + '%)';
    ch.className = 'change ' + (pnl >= 0 ? 'up' : 'down');

    document.getElementById('startEquity').textContent = '$' + fmt(data.start_equity);
    document.getElementById('targetEquity').textContent = '$' + fmt(data.target_capital);
    document.getElementById('progressPct').textContent = (data.progress_pct || 0).toFixed(1) + '%';
    document.getElementById('remainingDays').textContent = (data.remaining_days || 0) + ' 天';

    var sb = document.getElementById('statusBadge');
    if (data.circuit_breaker_active) { sb.textContent = '⚠️ 熔断中'; sb.className = 'badge badge-cb'; }
    else if (data.dry_run === false)  { sb.textContent = '● 实盘 LIVE'; sb.className = 'badge badge-live'; }
    else                              { sb.textContent = '○ 模拟 DRY'; sb.className = 'badge badge-dry'; }

    // Risk
    var cb = document.getElementById('circuitBreaker');
    if (data.circuit_breaker_active) { cb.textContent = 'BLOCKED'; cb.style.color = '#ef4444'; }
    else                              { cb.textContent = 'NORMAL';  cb.style.color = '#4ade80'; }
    document.getElementById('blacklistCount').textContent = data.blacklist_count || 0;
    document.getElementById('dailyTrades').textContent = (data.daily_trades || 0) + '/' + (data.max_daily_trades || 0);
    document.getElementById('riskExtra').textContent = '日风险上限: ' + (data.daily_risk_cap_pct || 0).toFixed(2) + '% · 日亏损: ' + (data.daily_loss_pct || 0).toFixed(2) + '%';

    // Signal 5D breakdown
    var sig = data.signals || {};
    var dims = [
      { name: '情绪', val: sig.sentiment_score },
      { name: '周期', val: sig.cycle_score },
      { name: '方向', val: sig.direction_score },
      { name: '结构', val: sig.structure_score },
      { name: '宏观', val: sig.macro_score }
    ];
    var sigHtml = dims.map(function(d){
      var v = Number(d.val) || 0;
      var pct = Math.max(0, Math.min(100, (v + 2) / 4 * 100));  // -2..+2 -> 0..100
      return '<div class="bar-row"><div class="bar-name">' + d.name + '</div>'
           + '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div>'
           + '<div class="bar-val">' + v.toFixed(1) + '</div></div>';
    }).join('');
    sigHtml += '<div class="bar-row" style="margin-top:6px;"><div class="bar-name" style="font-weight:700;">总分</div>'
             + '<div class="bar-track"><div class="bar-fill" style="width:' + Math.max(0,Math.min(100,(Number(sig.total_score)||0)/8*100)) + '%;background:linear-gradient(90deg,#22c55e,#4ade80);"></div></div>'
             + '<div class="bar-val" style="font-weight:700;">' + (Number(sig.total_score)||0).toFixed(1) + '</div></div>';
    document.getElementById('signalBars').innerHTML = sigHtml;
    document.getElementById('signalLevel').textContent = '等级: ' + (sig.level || '--') + (sig.allow_trade === false ? ' (禁止开仓)' : '');

    // Three-market macro scores
    var macro = data.macro || {};
    var mkts = macro.markets || macro.scores || {};
    var rows = [
      { name: '美股', score: mkts.us_stocks, regime: mkts.regime_us_stocks },
      { name: '黄金', score: mkts.gold,      regime: mkts.regime_gold },
      { name: '加密', score: mkts.crypto,    regime: mkts.regime_crypto }
    ];
    var macroHtml = rows.map(function(r){
      var sc = Number(r.score) || 0;
      var cls = regimeClass(r.regime);
      return '<div class="mkt-row"><div class="mkt-name">' + r.name + '</div><div>'
           + '<span class="mkt-score">' + sc.toFixed(1) + '/10</span>'
           + '<span class="mkt-regime ' + cls + '">' + (r.regime || '--') + '</span>'
           + '</div></div>';
    }).join('');
    document.getElementById('macroScores').innerHTML = macroHtml;
    document.getElementById('macroExtra').textContent = 'FNG: ' + (macro.fng != null ? macro.fng : '--')
        + ' · 综合: ' + (macro.macro_composite != null ? macro.macro_composite.toFixed(2) : '--')
        + ' · ' + (macro.regime || '--');

    // Positions
    var positions = data.positions || [];
    document.getElementById('posCount').textContent = positions.length;
    var pw = document.getElementById('positionsWrap');
    if (positions.length > 0) {
      var html = '<table><thead><tr>'
        + '<th>品种</th><th>方向</th><th>开仓价</th><th>现价</th>'
        + '<th>保证金</th><th>浮盈</th></tr></thead><tbody>';
      positions.forEach(function(p){
        var upl = Number(p.upl) || 0;
        var uplColor = upl >= 0 ? '#4ade80' : '#ef4444';
        var sideCls = (p.side === 'long') ? 'side-long' : 'side-short';
        var sideTxt = (p.side === 'long') ? '多' : '空';
        html += '<tr>'
          + '<td class="sym">' + (p.symbol || '--') + '</td>'
          + '<td class="' + sideCls + '">' + sideTxt + ' ' + (p.leverage || '') + 'x</td>'
          + '<td>' + fmt(p.entry) + '</td>'
          + '<td>' + fmt(p.mark) + '</td>'
          + '<td>$' + fmt(p.margin) + '</td>'
          + '<td style="color:' + uplColor + ';">' + (upl >= 0 ? '+' : '') + '$' + fmt(upl)
          + ' (' + (Number(p.upl_pct) || 0).toFixed(1) + '%)</td>'
          + '</tr>';
      });
      html += '</tbody></table>';
      pw.innerHTML = html;
    } else {
      pw.innerHTML = '<div class="empty">暂无持仓 · 系统运行中</div>';
    }

    // Alerts
    var aw = document.getElementById('alertsWrap');
    var alerts = data.alerts || [];
    aw.innerHTML = alerts.map(function(a){ return '<div class="alert">🚨 ' + a + '</div>'; }).join('');

    document.getElementById('timestamp').textContent = '更新: ' + new Date().toLocaleTimeString('zh-CN');
  }).catch(function(e){ console.error('Refresh error:', e); });
}

function emergencyStop() {
  if (!confirm('⚠️ 确认执行紧急停止？这将平掉所有仓位并激活熔断！')) return;
  fetch('/api/emergency-stop', { method: 'POST' }).then(function(r){ return r.json(); }).then(function(d){
    alert('紧急停止已执行: ' + d.status);
    refresh();
  }).catch(function(e){ alert('紧急停止失败: ' + e); });
}

function resetCircuitBreaker() {
  if (!confirm('⚠️ 确认手动解除熔断？这将允许重新开仓！')) return;
  fetch('/api/reset-circuit-breaker', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirm: 'YES_I_UNDERSTAND' })
  }).then(function(r){ return r.json(); }).then(function(d){
    alert('熔断已解除: ' + d.status);
    refresh();
  }).catch(function(e){ alert('解除熔断失败: ' + e); });
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>"""


class WebDashboard:
    """Flask Web 监控面板 (独立类，接收交易系统实例)。

    Args:
        system: 交易系统实例。预期暴露以下属性 (均可选，缺失时优雅降级)：

            - ``config``           — 配置 dict
            - ``dry_run``          — 是否模拟模式
            - ``risk_manager``     — :class:`RiskManager` (熔断/黑名单/日交易计数)
            - ``position_manager`` — 提供 ``get_positions()`` 的持仓管理器
            - ``order_executor`` / ``executor`` — 提供平仓接口
            - ``capital_manager`` / ``account`` — 权益 / 初始 / 目标资金
            - ``signal_engine`` / ``last_signal`` — 最近信号结果
            - ``macro_analyzer`` / ``last_macro_result`` — 最近宏观分析结果
            - ``get_daily_summary()`` — 当日摘要 (可选)

        config: 可选配置 dict (覆盖 ``system.config``)。
        host/port: Flask 监听地址与端口 (来自配置或默认)。
    """

    def __init__(
        self,
        system: Any = None,
        config: Optional[dict] = None,
        host: str = "0.0.0.0",
        port: int = 8080,
    ) -> None:
        self.system = system
        self.config = config or (getattr(system, "config", None) or {})
        self.host = host
        self.port = port

        # 系统组件 (init_web 中填充, 默认 None 以便提前调用 get_full_state)
        self._risk_manager: Any = self._resolve("risk_manager")
        self._position_manager: Any = self._resolve("position_manager")
        self._executor: Any = (self._resolve("order_executor")
                               or self._resolve("executor"))

        # Flask 为可选依赖：延迟导入
        self.flask_available = False
        self.app = None
        try:
            from flask import Flask, jsonify, render_template_string, request
            self._flask_jsonify = jsonify
            self._flask_render = render_template_string
            self._flask_request = request
            self.app = Flask(__name__)
            self.flask_available = True
            self._register_routes()
        except ImportError:
            logger.warning(
                "Flask 未安装，WebDashboard 不可用 (系统仍可正常运行)。"
                "安装方法: pip install flask"
            )

    # ============================================================
    # 初始化
    # ============================================================

    def init_web(
        self,
        system: Any = None,
        risk_manager: Any = None,
        position_manager: Any = None,
        executor: Any = None,
    ) -> None:
        """用系统组件初始化 Web 面板。

        可显式传入各组件，或仅传 ``system`` 由其属性自动发现。

        Args:
            system: 交易系统实例 (可选，覆盖构造时传入的)。
            risk_manager: 风控管理器 (可选)。
            position_manager: 持仓管理器 (可选)。
            executor: 订单执行器 (可选)。
        """
        if system is not None:
            self.system = system
            self.config = getattr(system, "config", None) or self.config
        self._risk_manager = risk_manager or self._resolve("risk_manager")
        self._position_manager = position_manager or self._resolve("position_manager")
        self._executor = executor or self._resolve("order_executor") \
            or self._resolve("executor")
        logger.info("WebDashboard initialized (flask=%s)", self.flask_available)

    # ============================================================
    # 路由注册
    # ============================================================

    def _register_routes(self) -> None:
        """将所有路由注册到 Flask app。"""
        self.app.add_url_rule("/", "index", self.index)
        self.app.add_url_rule("/api/state", "api_state", self.api_state)
        self.app.add_url_rule(
            "/api/emergency-stop", "api_emergency_stop",
            self.api_emergency_stop, methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/reset-circuit-breaker", "api_reset_circuit_breaker",
            self.api_reset_circuit_breaker, methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/daily-summary", "api_daily_summary", self.api_daily_summary,
        )

    # ============================================================
    # 路由处理函数
    # ============================================================

    def index(self):
        """GET / — 监控面板 HTML。"""
        return self._flask_render(DASHBOARD_HTML)

    def api_state(self):
        """GET /api/state — 完整系统状态 JSON。"""
        return self._flask_jsonify(self.get_full_state())

    def api_emergency_stop(self):
        """POST /api/emergency-stop — 紧急停止 (平所有仓位 + 激活熔断)。"""
        result = self.emergency_stop()
        return self._flask_jsonify(result)

    def api_reset_circuit_breaker(self):
        """POST /api/reset-circuit-breaker — 手动解除熔断 (需二次确认)。"""
        data = self._flask_request.get_json(silent=True) or {}
        if data.get("confirm") != "YES_I_UNDERSTAND":
            return self._flask_jsonify({
                "error": "需要确认参数 confirm=YES_I_UNDERSTAND",
            }), 400
        result = self.reset_circuit_breaker()
        return self._flask_jsonify(result)

    def api_daily_summary(self):
        """GET /api/daily-summary — 当日交易摘要。"""
        return self._flask_jsonify(self.get_daily_summary())

    # ============================================================
    # 状态组装 (供 /api/state 与外部调用)
    # ============================================================

    def get_full_state(self) -> dict:
        """组装完整系统状态 dict (account / positions / signals / risk / macro)。"""
        account = self._collect_account()
        risk = self._collect_risk()
        positions = self._collect_positions()
        signals = self._collect_signals()
        macro = self._collect_macro()

        circuit_active = bool(risk.get("circuit_breaker_active"))
        alerts: list[str] = []
        if circuit_active:
            alerts.append("熔断已激活：禁止开仓，请排查原因后手动解除")
        if risk.get("daily_loss_pct", 0) >= 4.0:
            alerts.append("日亏损接近阈值: " + str(round(risk["daily_loss_pct"], 2)) + "%")
        if (account.get("progress_pct", 0) or 0) < 0:
            alerts.append("权益低于起始资金，处于回撤修复期")

        return {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "dry_run": bool(getattr(self.system, "dry_run", True)),
            # account
            "equity": account.get("equity", 0.0),
            "total_pnl": account.get("total_pnl", 0.0),
            "total_pnl_pct": account.get("total_pnl_pct", 0.0),
            "start_equity": account.get("start_equity", 0.0),
            "target_capital": account.get("target_capital", 0.0),
            "progress_pct": account.get("progress_pct", 0.0),
            "remaining_days": account.get("remaining_days", 0),
            # risk
            "circuit_breaker_active": circuit_active,
            "blacklist_count": risk.get("blacklist_count", 0),
            "daily_trades": risk.get("daily_trades", 0),
            "max_daily_trades": risk.get("max_daily_trades", 0),
            "daily_loss_pct": risk.get("daily_loss_pct", 0.0),
            "daily_risk_cap_pct": risk.get("daily_risk_cap_pct", 0.0),
            "risk_level": risk.get("risk_level", "OK"),
            # positions
            "position_count": len(positions),
            "positions": positions,
            # signals (5D breakdown)
            "signals": signals,
            # macro (three-market)
            "macro": macro,
            # alerts
            "alerts": alerts,
        }

    # ============================================================
    # 控制操作
    # ============================================================

    def emergency_stop(self) -> dict:
        """紧急停止：平所有仓位 + 激活熔断。

        Returns:
            操作结果 dict (含 ``status`` / ``closed_positions`` / ``timestamp``)。
        """
        closed: list[str] = []
        errors: list[str] = []

        # 1. 平所有仓位
        try:
            positions = self._collect_positions()
            if self._executor is not None:
                close_all = getattr(self._executor, "close_all_positions", None)
                if callable(close_all):
                    close_all(reason="emergency_stop")
                    closed = [p.get("symbol", "?") for p in positions]
                else:
                    close_one = getattr(self._executor, "close_position", None)
                    for p in positions:
                        sym = p.get("symbol")
                        try:
                            if callable(close_one) and sym:
                                close_one(sym, reason="emergency_stop")
                                closed.append(sym)
                        except Exception as e:
                            errors.append(f"close {sym}: {e}")
            elif self._position_manager is not None:
                close_all = getattr(self._position_manager, "close_all", None)
                if callable(close_all):
                    close_all(reason="emergency_stop")
                    closed = [p.get("symbol", "?") for p in positions]
        except Exception as e:
            errors.append(f"close positions: {e}")
            logger.exception("emergency_stop: failed to close positions")

        # 2. 激活熔断
        rm = self._risk_manager
        if rm is not None:
            try:
                trigger = getattr(rm, "trigger_circuit_breaker", None)
                if callable(trigger):
                    trigger(block_hours=24)
            except Exception as e:
                errors.append(f"trigger cb: {e}")
                logger.exception("emergency_stop: failed to trigger circuit breaker")

        logger.critical(
            "EMERGENCY STOP executed: closed=%s errors=%s", closed, errors
        )
        return {
            "status": "EMERGENCY_STOP",
            "closed_positions": closed,
            "errors": errors,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }

    def reset_circuit_breaker(self) -> dict:
        """手动解除熔断。"""
        rm = self._risk_manager
        if rm is None:
            return {
                "status": "NO_RISK_MANAGER",
                "error": "risk_manager 未初始化",
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        try:
            clear = getattr(rm, "clear_circuit_breaker", None)
            if callable(clear):
                clear()
            else:
                # 兜底：直接清状态字段
                rm._cb_block_until = None
                rm.daily_loss_pct = 0.0
                rm.weekly_drawdown_pct = 0.0
        except Exception as e:
            logger.exception("reset_circuit_breaker failed")
            return {
                "status": "ERROR",
                "error": str(e),
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        logger.warning("Circuit breaker manually cleared via web dashboard")
        return {
            "status": "CIRCUIT_BREAKER_RESET",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }

    def get_daily_summary(self) -> dict:
        """当日交易摘要 dict。

        始终返回一致字段集 (组件缺失时填默认值)，便于面板稳定渲染。
        """
        rm = self._risk_manager
        summary: dict = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "daily_trades": 0,
            "max_daily_trades": int(self.config.get("risk", {}).get(
                "max_daily_trades", 0) or 0),
            "daily_losses": 0,
            "daily_loss_pct": 0.0,
            "weekly_drawdown_pct": 0.0,
            "circuit_breaker_active": False,
            "blacklisted_symbols": [],
        }
        if rm is not None:
            cb_blocked = False
            is_blocked = getattr(rm, "is_circuit_blocked", None)
            if callable(is_blocked):
                try:
                    cb_blocked = bool(is_blocked())
                except Exception:
                    cb_blocked = False
            summary.update({
                "daily_trades": getattr(rm, "daily_trade_count", 0),
                "max_daily_trades": int(getattr(rm, "max_daily_trades", 0) or 0),
                "daily_losses": getattr(rm, "daily_loss_count", 0),
                "daily_loss_pct": float(getattr(rm, "daily_loss_pct", 0.0)),
                "weekly_drawdown_pct": float(getattr(rm, "weekly_drawdown_pct", 0.0)),
                "circuit_breaker_active": cb_blocked,
                "blacklisted_symbols": sorted(self._active_blacklist_symbols(rm)),
            })

        # 优先调用系统自身的摘要方法
        sys_summary_fn = getattr(self.system, "get_daily_summary", None)
        if callable(sys_summary_fn):
            try:
                extra = sys_summary_fn()
                if isinstance(extra, dict):
                    summary.update(extra)
            except Exception:
                logger.exception("system.get_daily_summary() failed")

        return summary

    # ============================================================
    # 启动
    # ============================================================

    def start(self, host: Optional[str] = None, port: Optional[int] = None,
              debug: bool = False, **kwargs) -> None:
        """启动 Flask 监控面板 (阻塞)。

        Args:
            host: 监听地址 (默认取构造参数或配置)。
            port: 监听端口 (默认取构造参数或配置)。
            debug: Flask debug 模式。
        """
        if not self.flask_available:
            raise RuntimeError(
                "Flask 未安装，无法启动 Web 面板。安装: pip install flask"
            )
        host = host or self.host
        port = port or self.port
        print("\n" + "=" * 60)
        print("Nexus Fusion v2.0 — Web 监控面板")
        print("=" * 60)
        print(f"地址: http://localhost:{port}")
        print(f"API:  http://localhost:{port}/api/state")
        print(f"模式: {'DRY (模拟)' if getattr(self.system, 'dry_run', True) else 'LIVE (实盘)'}")
        print("=" * 60 + "\n")
        self.app.run(host=host, port=port, debug=debug, threaded=True, **kwargs)

    # ============================================================
    # 内部采集
    # ============================================================

    def _resolve(self, attr: str) -> Any:
        """从 system 实例解析组件 (容错)。"""
        return getattr(self.system, attr, None)

    def _collect_account(self) -> dict:
        """采集账户 / 权益信息。"""
        cm = self._resolve("capital_manager") or self._resolve("account")
        equity = float(self._get(cm, "equity",
                       getattr(self.system, "equity", 0.0)) or 0.0)
        start = float(self._get(cm, "initial_capital",
                      self.config.get("system", {}).get("initial_capital", 0.0)) or 0.0)
        target = float(self._get(cm, "target_capital",
                       getattr(self.system, "target_capital", 0.0)) or 0.0)
        total_pnl = equity - start if start else 0.0
        total_pnl_pct = (total_pnl / start * 100.0) if start else 0.0
        progress = 0.0
        if target > start:
            progress = (equity - start) / (target - start) * 100.0
        return {
            "equity": equity,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl_pct,
            "start_equity": start,
            "target_capital": target,
            "progress_pct": progress,
            "remaining_days": int(self._get(cm, "remaining_days", 0) or 0),
        }

    def _collect_risk(self) -> dict:
        """采集风控状态。"""
        rm = self._risk_manager
        if rm is None:
            daily_cap = float(self.config.get("stop_loss", {}).get(
                "daily_risk_cap_pct", 0.0) or 0.0)
            max_trades = int(self.config.get("risk", {}).get(
                "max_daily_trades", 0) or 0)
            return {
                "circuit_breaker_active": False,
                "blacklist_count": 0,
                "daily_trades": 0,
                "max_daily_trades": max_trades,
                "daily_loss_pct": 0.0,
                "daily_risk_cap_pct": daily_cap,
                "risk_level": "OK",
            }
        cb_blocked = False
        is_blocked = getattr(rm, "is_circuit_blocked", None)
        if callable(is_blocked):
            try:
                cb_blocked = bool(is_blocked())
            except Exception:
                cb_blocked = False
        blacklist_count = 0
        dyn = getattr(rm, "dynamic_blacklist", None)
        if isinstance(dyn, dict):
            now = datetime.now()
            blacklist_count = sum(1 for v in dyn.values()
                                  if self._after(v, now))
        perm = getattr(rm, "permanent_blacklist", None)
        if isinstance(perm, (set, list, tuple)):
            blacklist_count += len(perm)
        return {
            "circuit_breaker_active": cb_blocked,
            "blacklist_count": blacklist_count,
            "daily_trades": int(getattr(rm, "daily_trade_count", 0)),
            "max_daily_trades": int(getattr(rm, "max_daily_trades", 0) or 0),
            "daily_loss_pct": float(getattr(rm, "daily_loss_pct", 0.0)),
            "daily_risk_cap_pct": float(getattr(rm, "daily_risk_cap_pct", 0.0)),
            "risk_level": self._risk_level(rm),
        }

    def _collect_positions(self) -> list:
        """采集活跃持仓列表 (标准化 dict)。"""
        pm = self._position_manager
        raw: list = []
        if pm is not None:
            getter = getattr(pm, "get_positions", None) or getattr(pm, "positions", None)
            try:
                if callable(getter):
                    raw = list(getter() or [])
                else:
                    raw = list(getter or [])
            except Exception:
                logger.exception("collect positions failed")
        norm: list = []
        for p in raw:
            if isinstance(p, dict):
                norm.append({
                    "symbol": p.get("symbol") or p.get("s"),
                    "side": str(p.get("side", "long")).lower(),
                    "entry": float(p.get("entry") or p.get("entry_price") or 0.0),
                    "mark": float(p.get("mark") or p.get("mark_price") or p.get("current_price") or 0.0),
                    "margin": float(p.get("margin") or 0.0),
                    "upl": float(p.get("upl") or p.get("unrealized_pnl") or 0.0),
                    "upl_pct": float(p.get("upl_pct") or p.get("pnl_pct") or 0.0),
                    "leverage": p.get("leverage") or p.get("lev") or "",
                })
            else:
                # dataclass / 对象
                norm.append({
                    "symbol": getattr(p, "symbol", "?"),
                    "side": str(getattr(p, "side", "long")).lower(),
                    "entry": float(getattr(p, "entry", getattr(p, "entry_price", 0.0)) or 0.0),
                    "mark": float(getattr(p, "mark", getattr(p, "current_price", 0.0)) or 0.0),
                    "margin": float(getattr(p, "margin", 0.0) or 0.0),
                    "upl": float(getattr(p, "upl", getattr(p, "unrealized_pnl", 0.0)) or 0.0),
                    "upl_pct": float(getattr(p, "upl_pct", getattr(p, "pnl_pct", 0.0)) or 0.0),
                    "leverage": getattr(p, "leverage", ""),
                })
        return norm

    def _collect_signals(self) -> dict:
        """采集最近信号结果 (五维评分分解)。"""
        sig = (self._resolve("last_signal")
               or self._resolve("signal_result")
               or self._resolve("last_signal_result"))
        if sig is None:
            return {}
        return {
            "total_score": float(self._get(sig, "total_score", 0.0) or 0.0),
            "sentiment_score": float(self._get(sig, "sentiment_score", 0.0) or 0.0),
            "cycle_score": float(self._get(sig, "cycle_score", 0) or 0),
            "direction_score": float(self._get(sig, "direction_score", 0) or 0),
            "structure_score": float(self._get(sig, "structure_score", 0.0) or 0.0),
            "macro_score": float(self._get(sig, "macro_score", 0) or 0),
            "level": str(self._get(sig, "level", "") or ""),
            "allow_trade": bool(self._get(sig, "allow_trade", False)),
            "details": str(self._get(sig, "details", "") or ""),
        }

    def _collect_macro(self) -> dict:
        """采集三市场宏观分析结果。"""
        macro = (self._resolve("last_macro_result")
                 or self._resolve("macro_result"))
        if macro is None:
            return {}
        summary = self._get(macro, "summary", {}) or {}
        markets = self._get(macro, "markets", {}) or {}
        return {
            "fng": self._get(markets, "crypto", {}) and self._get(
                self._get(markets, "crypto", {}) or {}, "fng_value"),
            "macro_composite": float(self._get(summary, "macro_composite_score", 0.0) or 0.0),
            "regime": self._get(macro, "regime", None) or self._get(
                summary, "regime_crypto", ""),
            "markets": {
                "us_stocks": float(self._get(summary, "score_us_stocks_10", 0.0) or 0.0),
                "gold": float(self._get(summary, "score_gold_10", 0.0) or 0.0),
                "crypto": float(self._get(summary, "score_crypto_10", 0.0) or 0.0),
                "regime_us_stocks": self._get(summary, "regime_us_stocks", ""),
                "regime_gold": self._get(summary, "regime_gold", ""),
                "regime_crypto": self._get(summary, "regime_crypto", ""),
            },
            "narrative": str(self._get(self._get(macro, "macro", {}) or {},
                                       "narrative", "") or ""),
        }

    # ============================================================
    # 小工具
    # ============================================================

    def _active_blacklist_symbols(self, rm: Any) -> list:
        """返回当前生效的动态黑名单符号列表。"""
        dyn = getattr(rm, "dynamic_blacklist", None)
        if not isinstance(dyn, dict):
            return []
        now = datetime.now()
        out = []
        for sym, unlock in dyn.items():
            if self._after(unlock, now):
                out.append(sym)
        return out

    @staticmethod
    def _after(unlock_at: Any, now: datetime) -> bool:
        """unlock_at 是否在 now 之后 (即仍处于锁定)。"""
        if unlock_at is None:
            return False
        if isinstance(unlock_at, datetime):
            return unlock_at > now
        try:
            return datetime.fromisoformat(str(unlock_at)) > now
        except Exception:
            return False

    @staticmethod
    def _risk_level(rm: Any) -> str:
        """简单风险等级标签。"""
        try:
            if callable(getattr(rm, "is_circuit_blocked", None)) and rm.is_circuit_blocked():
                return "CIRCUIT_BREAKER"
            if float(getattr(rm, "daily_loss_pct", 0.0)) >= 4.0:
                return "CRITICAL"
            if float(getattr(rm, "daily_loss_pct", 0.0)) >= 2.0:
                return "WARN"
            return "OK"
        except Exception:
            return "OK"

    @staticmethod
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        """兼容 dict / dataclass / 对象的取值助手。"""
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)
