#!/usr/bin/env python3
"""v4.1 高频复利版 每日自动化工作流

★ 2026-08 三市场独立分析同步：
   - 新增：步骤1.5 `independent_3market_analysis.py` 作为美股/黄金/加密 三市场行情 + 打分 + 推荐的事实源
   - 禁止：后续步骤（2评分 / 3报告 / 对话层分析）直接使用 system_config.json / v35_config.json 中
     旧扫描结果当作美股或黄金行情事实
   - 保留：Bitget scan/score 作为加密交易所级别的深度数据（订单簿、持仓、资金费率），
     但输出最终报告时须优先引用独立分析结论。

执行顺序（含黑名单+熔断+归因）：
  0. bitget_account.py          → 账户实盘数据同步 + 熔断检查
  1. bitget_scan.py             → Bitget 全市场扫描（加密深度数据，非行情事实源）
  1.5 independent_3market_analysis.py → ★ 三市场独立行情+10分评分+Top3推荐（美股/黄金/加密）
  2. bitget_v41_score.py        → 10分制评分（最终决策须引用独立分析结果）
  3. v41_daily_report.py        → 生成 v4.1 完整每日报告（市场章节须用独立分析输出）
  4. trade_attribution.py       → 交易归因 + 黑名单生成
  5. backtest_strategy.py       → 策略回测（可选）
"""

import subprocess
import sys
import os
import time
import glob
import traceback
from datetime import datetime

WORK_DIR = "/Users/elonemusk/Desktop/自动化交易系统"
LOG_DIR = os.path.join(WORK_DIR, "logs")

PIPELINE = [
    {
        "name": "步骤0：Bitget账户实盘数据同步",
        "script": "bitget_account.py",
        "output": "bitget_account_snapshot.json",
        "optional": False,
    },
    {
        "name": "步骤1：Bitget全市场扫描（加密深度数据）",
        "script": "bitget_scan.py",
        "output": "bitget_scan_result.json",
        "optional": False,
    },
    {
        "name": "步骤1.5：★ 三市场独立分析（美股/黄金/加密 · 行情事实源）",
        "script": "independent_3market_analysis.py",
        "output_pattern": "logs/independent_3market_result_%Y%m%d.json",
        "optional": False,  # 非可选；失败允许用旧文件兜底
    },
    {
        "name": "步骤2：v4.1完整10分制评分（最终决策以独立分析为基准）",
        "script": "bitget_v41_score.py",
        "output": "bitget_v35_scored.json",
    },
    {
        "name": "步骤3：生成完整每日报告（市场章节来自独立分析输出）",
        "script": "v41_daily_report.py",
        "output": None,
    },
    {
        "name": "步骤4：交易亏损归因与策略调整",
        "script": "trade_attribution.py",
        "output": "trade_attribution_%Y%m%d.json",
        "optional": True,
    },
    {
        "name": "步骤5：策略回测与自迭代验证",
        "script": "backtest_strategy.py",
        "output": "backtest_%Y%m%d.json",
        "optional": True,
    },
]


def ensure_log_dir():
    os.makedirs(LOG_DIR, exist_ok=True)
    return os.path.join(
        LOG_DIR,
        f"v41_daily_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    )


class Logger:
    def __init__(self, log_file):
        self.log_file = log_file
        self.f = open(log_file, 'w', encoding='utf-8')

    def log(self, msg, level="INFO"):
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        line = f"[{ts}] [{level}] {msg}"
        print(line)
        self.f.write(line + "\n")
        self.f.flush()

    def close(self):
        self.f.close()


def _check_independent_analysis_exists(logger):
    today = datetime.now().strftime("%Y%m%d")
    path = os.path.join(LOG_DIR, f"independent_3market_result_{today}.json")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        logger.log(f"   已存在独立分析结果：{os.path.basename(path)} ({os.path.getsize(path)/1024:.1f}KB)")
        return True
    candidates = sorted(glob.glob(os.path.join(LOG_DIR, "independent_3market_result_*.json")), reverse=True)
    for cand in candidates[:3]:
        try:
            age = (time.time() - os.path.getmtime(cand)) / 3600
            if age <= 6 and os.path.getsize(cand) > 0:
                logger.log(f"   使用近期独立分析结果：{os.path.basename(cand)} (age={age:.1f}h)")
                return True
        except OSError:
            continue
    return False


def run_step(step, logger):
    logger.log("=" * 60)
    logger.log(f"▶ 开始：{step['name']}")
    logger.log(f"   脚本：{step['script']}")

    start = time.time()
    script_path = os.path.join(WORK_DIR, step['script'])
    is_independent = "independent_3market_analysis" in step['script']
    is_after_independent = step['script'] in ('bitget_v41_score.py', 'v41_daily_report.py')

    # ★ 独立分析输出路径注入：若存在今日 independent_3market_result_{date}.json，
    #   通过环境变量 INDEPENDENT_3MARKET_JSON 传给评分/报告脚本，
    #   确保评分/报告与流水线使用完全同一份行情事实文件（避免多次网络请求不一致）。
    extra_env = os.environ.copy()
    if is_after_independent:
        today = datetime.now().strftime("%Y%m%d")
        forced = os.path.join(LOG_DIR, f"independent_3market_result_{today}.json")
        if not (os.path.exists(forced) and os.path.getsize(forced) > 0):
            cands = sorted(glob.glob(os.path.join(LOG_DIR, "independent_3market_result_*.json")), reverse=True)
            for cand in cands[:2]:
                try:
                    age = (time.time() - os.path.getmtime(cand)) / 3600
                    if age <= 12 and os.path.getsize(cand) > 0:
                        forced = cand
                        break
                except OSError:
                    continue
        if os.path.exists(forced) and os.path.getsize(forced) > 0:
            extra_env["INDEPENDENT_3MARKET_JSON"] = forced
            logger.log(f"   📡 注入INDEPENDENT_3MARKET_JSON={os.path.basename(forced)}")

    try:
        result = subprocess.run(
            [sys.executable, script_path],
            cwd=WORK_DIR,
            capture_output=True,
            text=True,
            timeout=300,
            env=extra_env,
        )
        elapsed = time.time() - start

        if result.stdout:
            for line in result.stdout.strip().split('\n'):
                logger.log(f"   {line}")

        if result.returncode == 0:
            logger.log(f"✅ {step['name']} 完成（耗时 {elapsed:.1f}s）", "SUCCESS")
            if step.get("output"):
                out_path = os.path.join(WORK_DIR, step['output'])
                if os.path.exists(out_path):
                    size = os.path.getsize(out_path)
                    logger.log(f"   输出：{step['output']} ({size/1024:.1f}KB)")
                else:
                    logger.log(f"   ⚠️ 输出文件不存在：{step['output']}", "WARN")
            elif is_independent:
                _check_independent_analysis_exists(logger)
            return True, elapsed

        if step.get('optional'):
            logger.log(f"⚠️ {step['name']} 跳过（可选步骤，退出码 {result.returncode}）", "WARN")
            if result.stderr:
                logger.log(f"   错误输出：{result.stderr[:2000]}", "ERROR")
            return True, elapsed
        if is_independent and _check_independent_analysis_exists(logger):
            logger.log(f"⚠️ {step['name']} 执行失败，但有旧分析文件兜底（退出码 {result.returncode}）", "WARN")
            if result.stderr:
                logger.log(f"   错误输出：{result.stderr[:2000]}", "ERROR")
            return True, elapsed
        logger.log(f"❌ {step['name']} 失败（退出码 {result.returncode}）", "ERROR")
        if result.stderr:
            logger.log(f"   错误输出：{result.stderr[:2000]}", "ERROR")
        return False, elapsed

    except subprocess.TimeoutExpired:
        elapsed = time.time() - start
        if step.get('optional'):
            logger.log(f"⚠️ {step['name']} 超时跳过（可选步骤）", "WARN")
            return True, elapsed
        if is_independent and _check_independent_analysis_exists(logger):
            logger.log(f"⚠️ {step['name']} 超时，但有旧分析文件兜底", "WARN")
            return True, elapsed
        logger.log(f"❌ {step['name']} 超时（>300s）", "ERROR")
        return False, elapsed

    except Exception as e:
        elapsed = time.time() - start
        if step.get('optional'):
            logger.log(f"⚠️ {step['name']} 异常跳过（可选步骤）：{e}", "WARN")
            return True, elapsed
        if is_independent and _check_independent_analysis_exists(logger):
            logger.log(f"⚠️ {step['name']} 异常，但有旧分析文件兜底：{e}", "WARN")
            return True, elapsed
        logger.log(f"❌ {step['name']} 异常：{e}", "ERROR")
        logger.log(traceback.format_exc(), "ERROR")
        return False, elapsed


def main():
    log_file = ensure_log_dir()
    logger = Logger(log_file)

    logger.log("v4.1 每日自动化工作流 启动（★ 三市场独立分析模式：美股/黄金/加密行情直接来自公开API独立抓取）")
    logger.log(f"工作目录：{WORK_DIR}")
    logger.log(f"日志文件：{log_file}")
    logger.log(f"Python版本：{sys.version.split()[0]}")

    total_start = time.time()
    success_count = 0
    fail_count = 0

    for i, step in enumerate(PIPELINE, 1):
        ok, elapsed = run_step(step, logger)
        if ok:
            success_count += 1
        else:
            fail_count += 1
            if i == 1:
                logger.log("⚠️ 步骤0（账户实盘同步）失败，终止后续步骤（避免报告读取旧 snapshot）", "WARN")
                break
            if i == 2:
                logger.log("⚠️ 步骤1（市场扫描）失败，终止后续步骤", "WARN")
                break

    total_elapsed = time.time() - total_start

    logger.log("")
    logger.log("=" * 60)
    logger.log("📊 工作流执行摘要（三市场独立分析模式）")
    logger.log("=" * 60)
    logger.log(f"  成功步骤：{success_count}/{len(PIPELINE)}")
    logger.log(f"  失败步骤：{fail_count}")
    logger.log(f"  总耗时：{total_elapsed:.1f}s")
    logger.log(f"  日志：{log_file}")
    logger.log("=" * 60)

    if fail_count == 0:
        logger.log("🎉 全部完成！", "SUCCESS")
        ana_files = sorted([
            os.path.join(LOG_DIR, f) for f in os.listdir(LOG_DIR)
            if f.startswith('independent_3market_result_') and f.endswith('.json')
        ]) if os.path.isdir(LOG_DIR) else []
        if ana_files:
            try:
                import json as _j
                d = _j.load(open(ana_files[-1]))
                markets = d.get('markets') or {}
                scores = [f"{k}:{(v or {}).get('score_10','?')}/10" for k, v in markets.items()]
                logger.log(f"📈 独立分析：{os.path.basename(ana_files[-1])} · 市场分数: {', '.join(scores)}")
            except Exception:
                logger.log(f"📄 独立分析：{os.path.basename(ana_files[-1])}")
        reports = sorted([
            f for f in os.listdir(WORK_DIR)
            if f.startswith('v41_daily_report_') and f.endswith('.md')
        ])
        if reports:
            logger.log(f"📄 最新报告：{reports[-1]}")
    else:
        logger.log(f"⚠️ 有 {fail_count} 个步骤失败，请检查日志", "WARN")

    logger.close()
    return 0 if fail_count == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
