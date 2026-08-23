#!/usr/bin/env python3
"""Web 实时监控面板 — Flask HTTP 服务

提供：
  - GET  /            — 监控面板 HTML
  - GET  /api/state   — JSON 状态数据（5秒轮询刷新）
  - POST /api/emergency-stop — 紧急停止
  - POST /api/reset-circuit-breaker — 解除熔断
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

from flask import Flask, jsonify, render_template_string, request

from .config import get_config, get_equity, reload_config
from .executor import BitgetExecutor, create_executor
from .monitor import DashboardData, create_monitor
from .risk_controller import RiskController, create_risk_controller
from .rule_engine import get_rule_engine

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")

logger = logging.getLogger("auto_trading.web")

app = Flask(__name__, template_folder=TEMPLATE_DIR)

# 全局组件
_executor: BitgetExecutor = None
_monitor = None
_risk_controller: RiskController = None


def init_web(executor: BitgetExecutor = None, dry_run: bool = True):
    """初始化 Web 面板的全局组件"""
    global _executor, _monitor, _risk_controller

    if executor is None:
        executor = create_executor(dry_run=dry_run)
    _executor = executor
    _monitor = create_monitor(executor)
    _risk_controller = create_risk_controller(executor)

    # 设置告警回调
    _risk_controller.on_alert = _on_risk_alert
    _risk_controller.on_circuit_breaker = _on_circuit_breaker


def _on_risk_alert(snapshot):
    """风险告警回调 — 记录日志"""
    logger.warning(f"风险告警 [{snapshot.risk_level}]: {'; '.join(snapshot.alerts)}")


def _on_circuit_breaker(snapshot):
    """熔断触发回调"""
    logger.critical(f"熔断触发: {snapshot.alerts[0] if snapshot.alerts else '未知'}")


# ============================================================
# API 路由
# ============================================================

@app.route("/api/state")
def api_state():
    """返回完整 JSON 状态"""
    if _monitor is None:
        return jsonify({"error": "监控未初始化"}), 500
    data = _monitor.get_full_state()
    return jsonify(data.__dict__)


@app.route("/api/emergency-stop", methods=["POST"])
def api_emergency_stop():
    """紧急停止：平所有仓位 + 设置熔断"""
    engine = get_rule_engine()
    engine.config.circuit_breaker_active = True

    if _risk_controller:
        snap = _risk_controller.snapshot()
        _risk_controller._trigger_circuit_breaker(snap)

    return jsonify({"status": "EMERGENCY_STOP", "timestamp": datetime.now().isoformat()})


@app.route("/api/reset-circuit-breaker", methods=["POST"])
def api_reset_cb():
    """手动解除熔断（需要二次确认）"""
    data = request.get_json() or {}
    if data.get("confirm") != "YES_I_UNDERSTAND":
        return jsonify({"error": "需要确认参数 confirm=YES_I_UNDERSTAND"}), 400

    engine = get_rule_engine()
    engine.disable_circuit_breaker()
    return jsonify({"status": "CIRCUIT_BREAKER_RESET", "timestamp": datetime.now().isoformat()})


@app.route("/api/daily-summary")
def api_daily_summary():
    """当日交易摘要"""
    engine = get_rule_engine()
    return jsonify(engine.get_daily_summary())


# ============================================================
# HTML 面板
# ============================================================

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="theme-color" content="#0a0a0a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="交易系统">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/icon-192.png">
<title>交易系统 · 总览</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { background: #0a0a0a; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", sans-serif;
    background: #0a0a0a;
    color: #fff;
    min-height: 100vh;
    padding: 0 0 40px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .nav {
    display: flex;
    gap: 0;
    padding: 16px 20px 0;
    border-bottom: 1px solid rgba(255,255,255,0.06);
    position: sticky; top: 0; background: #0a0a0a; z-index: 10;
  }
  .nav-item {
    flex: 1;
    text-align: center;
    padding: 14px 8px;
    font-size: 15px;
    font-weight: 600;
    color: rgba(255,255,255,0.4);
    cursor: pointer;
    border-bottom: 2px solid transparent;
    transition: all 0.2s;
  }
  .nav-item.active { color: #fff; border-bottom-color: #3b82f6; }
  .nav-item .icon { margin-right: 6px; }

  .container { padding: 20px; max-width: 720px; margin: 0 auto; }

  /* Summary card */
  .hero {
    background: linear-gradient(145deg, #1a1a2e, #16162a);
    border-radius: 24px;
    padding: 28px 24px;
    margin-bottom: 20px;
    position: relative;
    overflow: hidden;
  }
  .hero::before {
    content: "";
    position: absolute;
    top: -40px; right: -40px;
    width: 180px; height: 180px;
    background: radial-gradient(circle, rgba(59,130,246,0.15), transparent);
    border-radius: 50%;
  }
  .hero-top { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 16px; }
  .hero-label { font-size: 13px; color: rgba(255,255,255,0.5); letter-spacing: 1px; text-transform: uppercase; }
  .hero-status { font-size: 12px; padding: 6px 14px; border-radius: 20px; font-weight: 600; }
  .status-live { background: rgba(74,222,128,0.15); color: #4ade80; }
  .status-dry { background: rgba(251,191,36,0.15); color: #fbbf24; }
  .status-cb { background: rgba(239,68,68,0.15); color: #ef4444; }

  .hero-equity { font-size: 56px; font-weight: 800; letter-spacing: -2px; }
  .hero-change { font-size: 18px; font-weight: 600; margin-top: 4px; }
  .up { color: #4ade80; }
  .down { color: #ef4444; }
  .neutral { color: #fbbf24; }

  .hero-meta { display: flex; gap: 24px; margin-top: 20px; }
  .hero-meta-item { flex: 1; }
  .hero-meta-label { font-size: 12px; color: rgba(255,255,255,0.4); }
  .hero-meta-value { font-size: 16px; font-weight: 600; margin-top: 4px; }

  .progress-ring-container { display: flex; justify-content: center; padding: 12px 0 8px; }
  .ring-wrap { position: relative; width: 160px; height: 160px; }
  .ring-center {
    position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
    text-align: center;
  }
  .ring-score { font-size: 48px; font-weight: 800; letter-spacing: -2px; }
  .ring-label { font-size: 13px; color: rgba(255,255,255,0.5); margin-top: 2px; }

  .ring-legend { display: flex; justify-content: center; gap: 20px; margin-top: 16px; font-size: 12px; color: rgba(255,255,255,0.5); }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
  .dot-red { background: #ef4444; }
  .dot-yellow { background: #fbbf24; }
  .dot-green { background: #4ade80; }

  /* Cards */
  .cards { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .card {
    background: #16161e;
    border-radius: 20px;
    padding: 22px 20px;
    position: relative;
    overflow: hidden;
  }
  .card-label { font-size: 13px; color: rgba(255,255,255,0.45); margin-bottom: 14px; font-weight: 500; }
  .card-value { font-size: 22px; font-weight: 700; letter-spacing: -0.5px; line-height: 1.2; }
  .card-unit { font-size: 14px; color: rgba(255,255,255,0.4); margin-top: 8px; }
  .card-sub { font-size: 13px; color: rgba(255,255,255,0.35); margin-top: 10px; }

  /* Bar list */
  .bar-list { padding: 4px 0; }
  .bar-row { display: flex; align-items: center; gap: 12px; margin-bottom: 14px; }
  .bar-row:last-child { margin-bottom: 0; }
  .bar-name { width: 80px; font-size: 14px; color: rgba(255,255,255,0.6); }
  .bar-track { flex: 1; height: 6px; background: rgba(255,255,255,0.08); border-radius: 3px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 3px; transition: width 0.6s ease; }
  .bar-fill.red { background: linear-gradient(90deg, #ef4444, #f87171); }
  .bar-fill.yellow { background: linear-gradient(90deg, #f59e0b, #fbbf24); }
  .bar-fill.green { background: linear-gradient(90deg, #22c55e, #4ade80); }
  .bar-val { width: 48px; text-align: right; font-size: 14px; font-weight: 600; }

  /* Positions */
  .positions-card { grid-column: span 2; }
  .pos-item {
    background: #0f0f18;
    border-radius: 14px;
    padding: 16px;
    margin-bottom: 10px;
  }
  .pos-item:last-child { margin-bottom: 0; }
  .pos-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .pos-symbol { font-size: 18px; font-weight: 700; }
  .pos-side { font-size: 12px; padding: 4px 10px; border-radius: 8px; font-weight: 600; }
  .side-long { background: rgba(74,222,128,0.15); color: #4ade80; }
  .side-short { background: rgba(239,68,68,0.15); color: #ef4444; }
  .pos-detail { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
  .pos-detail-item { text-align: center; }
  .pos-detail-label { font-size: 11px; color: rgba(255,255,255,0.35); }
  .pos-detail-value { font-size: 14px; font-weight: 600; margin-top: 2px; }

  .empty-state { text-align: center; padding: 40px 20px; color: rgba(255,255,255,0.3); font-size: 14px; }

  /* Decision cards — 今日决策包卡片 */
  .decision-section { margin-bottom: 14px; }
  .decision-cards { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }
  @media (max-width: 768px) { .decision-cards { grid-template-columns: 1fr; } }
  .dec-card {
    background: #0f0f18; border-radius: 16px; padding: 18px 16px; position: relative;
    border: 1px solid rgba(255,255,255,0.06); overflow: hidden;
  }
  .dec-card-top { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 14px; }
  .dec-rank { font-size: 12px; background: rgba(255,255,255,0.1); padding: 2px 8px; border-radius: 8px; font-weight: 700; }
  .dec-rank-1 { background: rgba(74,222,128,0.15); color: #4ade80; }
  .dec-rank-2 { background: rgba(251,191,36,0.15); color: #fbbf24; }
  .dec-rank-3 { background: rgba(239,68,68,0.15); color: #ef4444; }
  .dec-dir { font-size: 11px; padding: 3px 8px; border-radius: 6px; font-weight: 700; }
  .dec-dir-LONG { background: rgba(74,222,128,0.15); color: #4ade80; }
  .dec-dir-SHORT { background: rgba(239,68,68,0.15); color: #ef4444; }
  .dec-dir-FLAT { background: rgba(251,191,36,0.15); color: #fbbf24; }
  .dec-symbol { font-size: 20px; font-weight: 800; margin-bottom: 2px; }
  .dec-market { font-size: 11px; color: rgba(255,255,255,0.35); margin-bottom: 12px; }
  .dec-scores { display: flex; gap: 16px; margin-bottom: 14px; }
  .dec-score-box { flex: 1; }
  .dec-score-label { font-size: 10px; color: rgba(255,255,255,0.35); }
  .dec-score-val { font-size: 16px; font-weight: 700; margin-top: 2px; }
  .dec-levels { display: flex; flex-direction: column; gap: 8px; }
  .dec-level-row { display: flex; justify-content: space-between; align-items: center; }
  .dec-level-label { font-size: 11px; color: rgba(255,255,255,0.4); white-space: nowrap; }
  .dec-level-val { font-size: 14px; font-weight: 700; text-align: right; }
  .dec-price { color: rgba(255,255,255,0.85); }
  .dec-entry { color: #60a5fa; }
  .dec-sl { color: #ef4444; }
  .dec-tp { color: #4ade80; }
  .dec-tp-group { display: flex; flex-direction: column; gap: 2px; align-items: flex-end; }
  .dec-tp-item { font-size: 13px; font-weight: 700; color: #4ade80; }
  .dec-tp-tag { font-size: 9px; color: rgba(255,255,255,0.3); }

  /* Alerts */
  .alert {
    grid-column: span 2;
    background: linear-gradient(145deg, rgba(239,68,68,0.08), rgba(239,68,68,0.04));
    border: 1px solid rgba(239,68,68,0.3);
    border-radius: 16px;
    padding: 14px 16px;
    font-size: 14px;
    color: #fca5a5;
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .alert .icon { font-size: 18px; }

  /* Action buttons */
  .actions { display: flex; gap: 10px; margin-top: 20px; }
  .action-btn {
    flex: 1;
    padding: 16px;
    border-radius: 16px;
    font-size: 14px;
    font-weight: 600;
    text-align: center;
    cursor: pointer;
    border: none;
    transition: all 0.2s;
  }
  .btn-emergency { background: #ef4444; color: #fff; }
  .btn-reset { background: rgba(251,191,36,0.15); color: #fbbf24; border: 1px solid rgba(251,191,36,0.3); }
  .btn-refresh { background: rgba(255,255,255,0.06); color: rgba(255,255,255,0.6); }

  /* Ring colors by score */
  .ring-red { stroke: #ef4444; }
  .ring-yellow { stroke: #fbbf24; }
  .ring-green { stroke: #4ade80; }

  .disclaimer { text-align: center; font-size: 11px; color: rgba(255,255,255,0.2); margin-top: 20px; }
  .timestamp { text-align: right; font-size: 11px; color: rgba(255,255,255,0.25); margin-top: 8px; }
</style>
</head>
<body>

<div class="nav">
  <div class="nav-item active">📊 总览</div>
  <div class="nav-item">📈 市场</div>
  <div class="nav-item">🎯 信号</div>
  <div class="nav-item">🔍 分析</div>
</div>

<div class="container">

  <!-- Hero / Equity -->
  <div class="hero">
    <div class="hero-top">
      <div class="hero-label">账户权益</div>
      <div class="hero-status" id="statusBadge">初始化</div>
    </div>
    <div class="hero-equity" id="equity">$0.00</div>
    <div class="hero-change" id="pnlChange">--</div>
    <div class="hero-meta">
      <div class="hero-meta-item">
        <div class="hero-meta-label">起始</div>
        <div class="hero-meta-value" id="startEquity">--</div>
      </div>
      <div class="hero-meta-item">
        <div class="hero-meta-label">目标</div>
        <div class="hero-meta-value" id="targetEquity">--</div>
      </div>
      <div class="hero-meta-item">
        <div class="hero-meta-label">进度</div>
        <div class="hero-meta-value" id="progressPct">--</div>
      </div>
      <div class="hero-meta-item">
        <div class="hero-meta-label">剩余</div>
        <div class="hero-meta-value" id="remainingDays">--</div>
      </div>
    </div>
  </div>

  <!-- Decision Pack — 今日决策包确定点位（卡片） -->
  <div class="decision-section">
    <div style="font-size: 15px; color: rgba(255,255,255,0.4); margin-bottom: 12px; letter-spacing: 1px;">🎯 今日决策包 · 确定点位对照</div>
    <div class="decision-cards" id="decisionContainer">
      <div class="empty-state">加载中...</div>
    </div>
  </div>

  <!-- Score Ring -->
  <div class="card" style="margin-top: 14px;">
    <div class="card-label">⚡ 综合评分</div>
    <div class="progress-ring-container">
      <div class="ring-wrap">
        <svg width="140" height="140" viewBox="0 0 160 160">
          <circle cx="80" cy="80" r="68" fill="none" stroke="rgba(255,255,255,0.06)" stroke-width="10"/>
          <circle id="ringFill" cx="80" cy="80" r="68" fill="none" stroke="#fbbf24" stroke-width="10"
                  stroke-linecap="round"
                  transform="rotate(-90 80 80)"
                  stroke-dasharray="427.26" stroke-dashoffset="427.26"/>
        </svg>
        <div class="ring-center">
          <div class="ring-score" id="scoreValue">--</div>
          <div class="ring-label" id="scoreLabel">加载中</div>
        </div>
      </div>
    </div>
    <div class="ring-legend">
      <span><span class="dot dot-red"></span>低 &lt;35</span>
      <span><span class="dot dot-yellow"></span>中 35-65</span>
      <span><span class="dot dot-green"></span>高 &gt;65</span>
    </div>
  </div>

  <!-- Bar list: market factors -->
  <div class="card" style="grid-column: span 2; margin-bottom: 14px;">
    <div class="card-label">🔬 市场因子分布</div>
    <div class="bar-list" id="barList">
      <div style="text-align:center; color: rgba(255,255,255,0.3); padding: 12px;">加载中...</div>
    </div>
  </div>

  <!-- Metric Cards -->
  <div class="cards">
    <div class="card">
      <div class="card-label">📊 市场状态</div>
      <div class="card-value" id="marketRegime">--</div>
      <div class="card-sub" id="fngValue">恐惧贪婪: --</div>
    </div>
    <div class="card">
      <div class="card-label">🛡️ 风险等级</div>
      <div class="card-value" id="riskLevel">--</div>
      <div class="card-sub" id="dailyRisk">日限额: --</div>
    </div>
    <div class="card">
      <div class="card-label">⚡ 今日交易</div>
      <div class="card-value" id="dailyTrades">0/3</div>
      <div class="card-sub" id="cooldownStatus">状态: 就绪</div>
    </div>
    <div class="card">
      <div class="card-label">📉 熔断状态</div>
      <div class="card-value" id="circuitBreaker" style="color: #ef4444;">BLOCKED</div>
      <div class="card-sub" id="marginUsage">保证金: 0.0%</div>
    </div>
  </div>

  <!-- Positions -->
  <div class="card positions-card" style="margin-top: 14px;">
    <div class="card-label">📋 当前持仓 (<span id="posCount">0</span>)</div>
    <div id="positionsContainer">
      <div class="empty-state">暂无持仓 · 系统运行中</div>
    </div>
  </div>

  <!-- Alerts -->
  <div id="alertsWrap"></div>

  <!-- Actions -->
  <div class="actions">
    <button class="action-btn btn-emergency" onclick="emergencyStop()">🛑 紧急停止</button>
    <button class="action-btn btn-reset" onclick="resetCircuitBreaker()">🔓 解除熔断</button>
    <button class="action-btn btn-refresh" onclick="location.reload()">🔄 刷新</button>
  </div>

  <div class="timestamp" id="timestamp"></div>
  <div class="disclaimer">v4.1 · 9部门AI团队 · 仅供交易系统使用</div>
</div>

<script>
const API = '/api/state';
const PROGRESS_CIRC = 2 * Math.PI * 68; // r=68

function fmt(v, d=2) { return (v||0).toLocaleString('en-US', {minimumFractionDigits:d, maximumFractionDigits:d}); }

function getScore(data) {
  let score = 0;
  if (data.equity > 0) score += 20;
  if (data.market_regime === 'BULL') score += 20;
  else if (data.market_regime === 'SIDEWAYS') score += 10;
  if (!data.circuit_breaker_active) score += 15;
  if ((data.fng_value||50) >= 40 && (data.fng_value||50) <= 80) score += 15;
  if (data.risk_level === 'OK') score += 15;
  if ((data.margin_usage_pct||0) < 10) score += 10;
  if (data.position_count === 0) score += 5;
  return Math.min(100, score);
}

function scoreLabel(s) {
  if (s >= 65) return '强势 · 高区间';
  if (s >= 35) return '中性 · 中区间';
  return '防御 · 低区间';
}

function scoreColor(s) {
  if (s >= 65) return '#4ade80';
  if (s >= 35) return '#fbbf24';
  return '#ef4444';
}

function fmtRegime(r) {
  const map = { 'BULL': '📈 BULL', 'BEAR': '📉 BEAR', 'SIDEWAYS': '➡️ SIDEWAYS' };
  return map[r] || r;
}

function riskLabel(l) {
  const m = { 'OK': '✅ OK', 'WARN': '⚠️ WARN', 'CRITICAL': '🚨 CRITICAL', 'CIRCUIT_BREAKER': '💀 CB' };
  return m[l] || l;
}

function riskColor(l) {
  const m = { 'OK': '#4ade80', 'WARN': '#fbbf24', 'CRITICAL': '#f97316', 'CIRCUIT_BREAKER': '#ef4444' };
  return m[l] || '#fff';
}

function barColor(v, low, high) {
  if (v < low) return 'red';
  if (v < high) return 'yellow';
  return 'green';
}

function refresh() {
  fetch(API).then(r => r.json()).then(data => {
    // Equity
    const eq = data.equity || 0;
    document.getElementById('equity').textContent = '$' + fmt(eq);

    const pnl = data.total_pnl || 0;
    const pnlPct = data.total_pnl_pct || 0;
    const ch = document.getElementById('pnlChange');
    ch.textContent = (pnl >= 0 ? '+' : '') + '$' + fmt(pnl) + ' (' + (pnlPct >= 0 ? '+' : '') + pnlPct.toFixed(2) + '%)';
    ch.className = 'hero-change ' + (pnl >= 0 ? 'up' : 'down');

    document.getElementById('startEquity').textContent = '$' + fmt(data.start_equity || 0);
    document.getElementById('targetEquity').textContent = '$' + fmt(data.target_capital || 0);
    const pp = data.progress_pct || 0;
    document.getElementById('progressPct').textContent = pp.toFixed(1) + '%';
    document.getElementById('remainingDays').textContent = (data.remaining_days || 0) + ' 天';

    // Status badge
    const sb = document.getElementById('statusBadge');
    if (data.circuit_breaker_active) { sb.textContent = '⚠️ 熔断中'; sb.className = 'hero-status status-cb'; }
    else if (data.dry_run === false) { sb.textContent = '● 实盘LIVE'; sb.className = 'hero-status status-live'; }
    else { sb.textContent = '○ 模拟DRY'; sb.className = 'hero-status status-dry'; }

    // Score ring
    const score = getScore(data);
    const ring = document.getElementById('ringFill');
    ring.style.strokeDashoffset = PROGRESS_CIRC - (PROGRESS_CIRC * score / 100);
    ring.style.stroke = scoreColor(score);
    document.getElementById('scoreValue').textContent = score;
    document.getElementById('scoreValue').style.color = scoreColor(score);
    document.getElementById('scoreLabel').textContent = scoreLabel(score);

    // Bar list
    const bars = [
      { name: '市场', val: data.fng_value || 0, color: barColor(data.fng_value||0, 35, 65), unit: '' },
      { name: '风险', val: data.risk_level === 'OK' ? 80 : (data.risk_level === 'WARN' ? 50 : 20), color: barColor(data.risk_level === 'CRITICAL' ? 20 : (data.risk_level === 'WARN' ? 50 : 80), 35, 65), unit: '' },
      { name: '进度', val: Math.max(0, Math.min(100, data.progress_pct || 0)), color: barColor(data.progress_pct||0, 10, 40), unit: '%' },
      { name: '保证金', val: data.margin_usage_pct || 0, color: barColor(data.margin_usage_pct||0, 20, 50), unit: '%' },
    ];
    document.getElementById('barList').innerHTML = bars.map(b => `
      <div class="bar-row">
        <div class="bar-name">${b.name}</div>
        <div class="bar-track"><div class="bar-fill ${b.color}" style="width:${b.val}%"></div></div>
        <div class="bar-val" style="color:${b.unit ? '#fff' : b.color === 'red' ? '#ef4444' : b.color === 'yellow' ? '#fbbf24' : '#4ade80'}">${b.val}${b.unit}</div>
      </div>
    `).join('');

    // Market
    const mr = document.getElementById('marketRegime');
    mr.textContent = fmtRegime(data.market_regime || '--');
    mr.style.color = data.market_regime === 'BULL' ? '#4ade80' : data.market_regime === 'BEAR' ? '#ef4444' : '#fbbf24';
    document.getElementById('fngValue').textContent = '恐惧贪婪: ' + (data.fng_value || '--');

    // Risk
    const rl = document.getElementById('riskLevel');
    rl.textContent = riskLabel(data.risk_level || '--');
    rl.style.color = riskColor(data.risk_level);
    document.getElementById('dailyRisk').textContent = '日限额: $' + fmt(data.daily_risk_limit || 0);

    // Trading
    document.getElementById('dailyTrades').textContent = (data.daily_trades || 0) + '/' + (data.max_daily_trades || 3);
    document.getElementById('cooldownStatus').textContent = '状态: ' + (data.in_cooldown ? '冷却中' : '就绪');

    // Circuit breaker
    const cb = document.getElementById('circuitBreaker');
    if (data.circuit_breaker_active) {
      cb.textContent = 'BLOCKED';
      cb.style.color = '#ef4444';
    } else {
      cb.textContent = 'NORMAL';
      cb.style.color = '#4ade80';
    }
    document.getElementById('marginUsage').textContent = '保证金: ' + (data.margin_usage_pct || 0).toFixed(1) + '%';

    // Positions
    document.getElementById('posCount').textContent = data.position_count || 0;
    const pc = document.getElementById('positionsContainer');
    if (data.positions && data.positions.length > 0) {
      pc.innerHTML = data.positions.map(p => {
        const upl = p.upl || 0;
        const uplColor = upl >= 0 ? '#4ade80' : '#ef4444';
        return `
        <div class="pos-item">
          <div class="pos-header">
            <div class="pos-symbol">${p.symbol}</div>
            <div class="pos-side ${p.side === 'long' ? 'side-long' : 'side-short'}">
              ${p.side === 'long' ? '📈 多' : '📉 空'} ${p.leverage || ''}
            </div>
          </div>
          <div class="pos-detail">
            <div class="pos-detail-item"><div class="pos-detail-label">开仓</div><div class="pos-detail-value">${p.entry}</div></div>
            <div class="pos-detail-item"><div class="pos-detail-label">现价</div><div class="pos-detail-value">${p.mark}</div></div>
            <div class="pos-detail-item"><div class="pos-detail-label">保证金</div><div class="pos-detail-value">${fmt(p.margin)}</div></div>
            <div class="pos-detail-item"><div class="pos-detail-label">浮盈</div><div class="pos-detail-value" style="color:${uplColor}">${fmt(upl)}(${p.upl_pct?.toFixed(1)||0}%)</div></div>
          </div>
        </div>`;
      }).join('');
    } else {
      pc.innerHTML = '<div class="empty-state">暂无持仓 · 系统运行中</div>';
    }

    // Decision Pack — 今日决策包确定点位（卡片）
    const dc = document.getElementById('decisionContainer');
    const recs = data.independent_top_recommendations || [];
    if (recs.length > 0) {
      const mktEmoji = { 'us_stocks': '🇺🇸', 'gold': '🥇', 'crypto': '🪙' };
      const mktLabel = { 'us_stocks': '美股', 'gold': '黄金', 'crypto': '加密' };
      dc.innerHTML = recs.map(r => {
        const dir = (r.direction || 'FLAT').toUpperCase();
        const rank = r.rank || '-';
        const rankClass = rank === 1 ? 'dec-rank-1' : (rank === 2 ? 'dec-rank-2' : 'dec-rank-3');
        const mktE = mktEmoji[r.market] || '';
        const mktL = mktLabel[r.market] || (r.market || '');
        const sym = r.symbol || '?';
        const cur = r.current_price != null ? '$' + Number(r.current_price).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}) : '--';
        const entry = r.entry_range_display || (r.entry_price_low != null && r.entry_price_high != null ? '$' + Number(r.entry_price_low).toLocaleString('en-US',{minimumFractionDigits:2}) + ' ~ $' + Number(r.entry_price_high).toLocaleString('en-US',{minimumFractionDigits:2}) : '--');
        const sl = r.sl_display || (r.sl_price != null ? '$' + Number(r.sl_price).toLocaleString('en-US',{minimumFractionDigits:2}) : '--');
        const tp1 = r.tp1_display || (r.tp1_price != null ? '$' + Number(r.tp1_price).toLocaleString('en-US',{minimumFractionDigits:2}) : '--');
        const tp2 = r.tp2_display || (r.tp2_price != null ? '$' + Number(r.tp2_price).toLocaleString('en-US',{minimumFractionDigits:2}) : '--');
        const tp3 = r.tp3_display || (r.tp3_price != null ? '$' + Number(r.tp3_price).toLocaleString('en-US',{minimumFractionDigits:2}) : '--');
        const score = r.score != null ? Number(r.score).toFixed(1) : '--';
        const rr = r.rr != null ? Number(r.rr).toFixed(1) : '--';
        return `
        <div class="dec-card">
          <div class="dec-card-top">
            <div class="dec-rank ${rankClass}">#${rank}</div>
            <div class="dec-dir dec-dir-${dir}">${dir}</div>
          </div>
          <div class="dec-symbol">${sym}</div>
          <div class="dec-market">${mktE} ${mktL}</div>
          <div class="dec-scores">
            <div class="dec-score-box">
              <div class="dec-score-label">评分</div>
              <div class="dec-score-val">${score}/10</div>
            </div>
            <div class="dec-score-box">
              <div class="dec-score-label">盈亏比</div>
              <div class="dec-score-val">${rr}:1</div>
            </div>
          </div>
          <div class="dec-levels">
            <div class="dec-level-row"><span class="dec-level-label">现价</span><span class="dec-level-val dec-price">${cur}</span></div>
            <div class="dec-level-row"><span class="dec-level-label">🎯 入场区间</span><span class="dec-level-val dec-entry">${entry}</span></div>
            <div class="dec-level-row"><span class="dec-level-label">🛑 止损价</span><span class="dec-level-val dec-sl">${sl}</span></div>
            <div class="dec-level-row"><span class="dec-level-label">✅ 止盈1 (3:1)</span><span class="dec-level-val dec-tp">${tp1}</span></div>
            <div class="dec-level-row"><span class="dec-level-label">✅ 止盈2 (5:1)</span><span class="dec-level-val dec-tp">${tp2}</span></div>
            <div class="dec-level-row"><span class="dec-level-label">✅ 止盈3 (7:1)</span><span class="dec-level-val dec-tp">${tp3}</span></div>
          </div>
        </div>`;
      }).join('');
    } else {
      dc.innerHTML = '<div class="empty-state">暂无推荐 · 独立分析未运行或无信号</div>';
    }

    // Alerts
    const aw = document.getElementById('alertsWrap');
    if (data.alerts && data.alerts.length > 0) {
      aw.innerHTML = data.alerts.map(a => `<div class="alert" style="margin-bottom:10px;"><span class="icon">🚨</span>${a}</div>`).join('');
    } else {
      aw.innerHTML = '';
    }

    // Timestamp
    document.getElementById('timestamp').textContent = '更新: ' + new Date().toLocaleTimeString('zh-CN');
  }).catch(e => console.error('Refresh error:', e));
}

function emergencyStop() {
  if (!confirm('⚠️ 确认执行紧急停止？这将平掉所有仓位！')) return;
  fetch('/api/emergency-stop', {method:'POST'}).then(r => r.json()).then(d => {
    alert('紧急停止已执行: ' + d.status);
    refresh();
  });
}

function resetCircuitBreaker() {
  if (!confirm('⚠️ 确认手动解除熔断？这将允许重新开仓！')) return;
  fetch('/api/reset-circuit-breaker', {
    method:'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({confirm:'YES_I_UNDERSTAND'})
  }).then(r => r.json()).then(d => {
    alert('熔断已解除: ' + d.status);
    refresh();
  });
}

refresh();
setInterval(refresh, 5000);

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
</script>
</body>
</html>"""


@app.route("/")
def index():
    """监控面板主页"""
    return render_template_string(DASHBOARD_HTML)


@app.route("/manifest.json")
def manifest():
    """PWA manifest"""
    return jsonify({
        "name": "v4.1 交易系统",
        "short_name": "交易系统",
        "description": "智能化交易系统 · 实时监控面板",
        "start_url": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0a0a0a",
        "theme_color": "#0a0a0a",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}
        ]
    })


@app.route("/sw.js")
def service_worker():
    """Service Worker - offline cache strategy"""
    sw_code = """
const CACHE = 'trading-v1';
const ASSETS = ['/', '/manifest.json'];

self.addEventListener('install', e => {
    e.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS)));
    self.skipWaiting();
});

self.addEventListener('activate', e => {
    e.waitUntil(caches.keys().then(keys =>
        Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
    ));
    self.clients.claim();
});

self.addEventListener('fetch', e => {
    const url = e.request.url;
    if (url.includes('/api/')) {
        e.respondWith(
            fetch(e.request).catch(() =>
                caches.match(e.request).then(r => r || new Response('{}', {headers:{'Content-Type':'application/json'}}))
            )
        );
    } else {
        e.respondWith(
            caches.match(e.request).then(cached => cached ||
                fetch(e.request).then(resp => {
                    const clone = resp.clone();
                    caches.open(CACHE).then(c => c.put(e.request, clone)).catch(() => {});
                    return resp;
                }).catch(() => cached)
            )
        );
    }
});
"""
    return sw_code, 200, {"Content-Type": "application/javascript"}


@app.route("/icon-192.png")
def icon_192():
    """PWA icon 192x192"""
    import struct, zlib
    def make_png(width, height, color, emoji_text=None):
        """生成简单PNG图标"""
        # 纯背景色
        r, g, b = color
        raw = b''
        for y in range(height):
            raw += b'\x00'  # filter none
            for x in range(width):
                raw += bytes([r, g, b])
        def chunk(ctype, data):
            c = ctype + data
            return struct.pack('>I', len(data)) + c + struct.pack('>I', zlib.crc32(c) & 0xffffffff)
        sig = b'\x89PNG\r\n\x1a\n'
        ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
        return sig + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')
        # NOTE: simplified, actual icon is generated below
    # 生成渐变背景图标
    import io
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new('RGB', (192, 192), (10, 10, 10))
        draw = ImageDraw.Draw(img)
        # 渐变效果
        for i in range(192):
            ratio = i / 192
            r = int(10 + (59 - 10) * ratio)
            g = int(10 + (130 - 10) * ratio)
            b = int(10 + (246 - 10) * ratio)
            draw.line([(0, i), (192, i)], fill=(r, g, b))
        # 画交易图表K线
        # 背景圆
        draw.ellipse([36, 36, 156, 156], fill=(0, 0, 0, 180) if hasattr(draw, '_image') else (15, 15, 25))
        # 上升K线
        points = [(60, 130), (75, 110), (90, 115), (105, 85), (120, 95), (135, 60)]
        for i in range(len(points) - 1):
            draw.line([points[i], points[i+1]], fill=(74, 222, 128), width=4)
        # 标题文字
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 28)
        except Exception:
            font = ImageFont.load_default()
        draw.text((60, 140), "V", fill=(96, 165, 250), font=font)
        buf = io.BytesIO()
        img.save(buf, 'PNG')
        buf.seek(0)
        return buf.read(), 200, {"Content-Type": "image/png"}
    except ImportError:
        # fallback: 纯深色PNG
        png = make_png(192, 192, (10, 10, 10))
        return png, 200, {"Content-Type": "image/png"}


@app.route("/icon-512.png")
def icon_512():
    """PWA icon 512x512"""
    import io
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new('RGB', (512, 512), (10, 10, 10))
        draw = ImageDraw.Draw(img)
        # 渐变
        for i in range(512):
            ratio = i / 512
            r = int(10 + (59 - 10) * ratio)
            g = int(10 + (130 - 10) * ratio)
            b = int(10 + (246 - 10) * ratio)
            draw.line([(0, i), (512, i)], fill=(r, g, b))
        # 圆形背景
        draw.ellipse([96, 96, 416, 416], fill=(15, 15, 25))
        # K线图
        points = [(150, 360), (200, 300), (260, 320), (310, 230), (370, 260), (420, 170)]
        for i in range(len(points) - 1):
            draw.line([points[i], points[i+1]], fill=(74, 222, 128), width=8)
        # 圆点标记
        for p in points:
            draw.ellipse([p[0]-6, p[1]-6, p[0]+6, p[1]+6], fill=(96, 165, 250))
        # V4.1 文字
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 48)
        except Exception:
            font = ImageFont.load_default()
        draw.text((180, 380), "v4.1", fill=(96, 165, 250), font=font)
        buf = io.BytesIO()
        img.save(buf, 'PNG')
        buf.seek(0)
        return buf.read(), 200, {"Content-Type": "image/png"}
    except ImportError:
        return icon_192()


# ============================================================
# 启动函数
# ============================================================

def start_web(host: str = "0.0.0.0", port: int = 8090, debug: bool = False,
              executor: BitgetExecutor = None, dry_run: bool = True):
    """启动 Web 监控面板"""
    init_web(executor=executor, dry_run=dry_run)

    # 启动后台风控
    if _risk_controller:
        _risk_controller.start_monitoring()

    print(f"\n{'='*60}")
    print(f"智能化交易系统 v1.0 — Web 监控面板")
    print(f"{'='*60}")
    print(f"地址: http://localhost:{port}")
    print(f"API:  http://localhost:{port}/api/state")
    print(f"SSE:  http://localhost:{port}/api/stream")
    print(f"模式: {'DRY RUN (模拟)' if dry_run else 'LIVE (实盘)'}")
    print(f"{'='*60}\n")

    app.run(host=host, port=port, debug=debug, threaded=True)


if __name__ == "__main__":
    start_web(port=8090, dry_run=True)
