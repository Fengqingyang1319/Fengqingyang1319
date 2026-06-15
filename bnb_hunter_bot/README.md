# BNB Chain Hunter Bot

这是一个基于“极小本金博取非对称收益”理念的自动化链上交易框架，内置 AI 自我反思与参数升级逻辑。

## 核心机制
1. **感知 (Scanner)**: 通过模拟 DexScreener/DEXTools 的 API，筛选 BNB Chain 上的热门代币，并利用配置参数自动剔除貔貅、低流动性和高税率的陷阱。
2. **执行 (Execution)**: 严格执行资金管理，单笔最大投入 15U，带有硬性的止损（如 10%）和止盈（如 25%）。
3. **进化 (Brain)**: AI 大脑每经过 N 笔交易，会自动读取 `trade_history.json`，分析胜率和亏损原因，并动态重写 `config.json`（例如在连续亏损时自动收紧止损并提高对池子流动性的要求）。

## 文件说明
- `config.json`: 动态交易参数，AI 进化会直接修改此文件。
- `brain.py`: 核心 AI 逻辑，包含了如何读取历史并更新参数的代码（可接入真实的 OpenAI API）。
- `main.py`: 主循环入口，整合扫描、交易与反思的执行流。

## 运行
```bash
python main.py
```