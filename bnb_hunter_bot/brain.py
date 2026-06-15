import json
import os
from datetime import datetime

# 在实际运行中，你需要安装 openai 库：pip install openai
# import openai

CONFIG_PATH = "config.json"
HISTORY_PATH = "trade_history.json"

class HunterBrain:
    def __init__(self, api_key=None):
        self.api_key = api_key
        # openai.api_key = self.api_key
        self.load_config()

    def load_config(self):
        with open(CONFIG_PATH, 'r') as f:
            self.config = json.load(f)

    def load_history(self):
        if not os.path.exists(HISTORY_PATH):
            return []
        with open(HISTORY_PATH, 'r') as f:
            return json.load(f)

    def save_config(self, new_config):
        new_config["last_updated"] = datetime.utcnow().isoformat()
        new_config["version"] = self.config.get("version", 1.0) + 0.1
        with open(CONFIG_PATH, 'w') as f:
            json.dump(new_config, f, indent=2)
        print(f"[Brain] 配置已升级！新版本: {new_config['version']}")
        self.config = new_config

    def reflect_and_upgrade(self):
        """
        核心逻辑：大模型根据历史交易记录，自我反思并动态修改交易参数。
        """
        history = self.load_history()
        if not history:
            print("[Brain] 暂无交易记录，无需反思。")
            return

        recent_trades = history[-self.config["ai_learning"]["reflection_interval_trades"]:]
        
        print(f"[Brain] 正在分析最近 {len(recent_trades)} 笔交易，准备进行策略进化...")

        # 构建给大模型的 Prompt
        prompt = f"""
        你是一个顶尖的链上价值捕捉猎人，擅长极小本金(100U)的非对称风险交易。
        你当前的交易参数是：
        {json.dumps(self.config['risk_rules'], indent=2)}
        
        你最近的交易记录如下：
        {json.dumps(recent_trades, indent=2)}

        任务要求：
        1. 总结这几笔交易的胜率、亏损原因（如滑点过高、止损太宽/太窄）。
        2. 基于总结，动态调整你的 risk_rules 参数。
        3. 你的目标是：保护本金，严格止损，让利润奔跑。
        4. 请严格输出合法的 JSON 格式，不要有任何多余的文本，JSON 结构必须与提供的 risk_rules 一致。
        """

        # 模拟大模型调用（实际中解除注释并使用真正的 OpenAI API）
        """
        response = openai.ChatCompletion.create(
            model="gpt-4",
            messages=[
                {"role": "system", "content": "你是一个只输出合法 JSON 的参数优化 AI。"},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2
        )
        new_rules_json = response.choices[0].message.content.strip()
        """

        # 这里使用模拟的进化逻辑替代真实的 LLM 返回
        print("[Brain] (模拟) 请求大模型进行多维度分析...")
        # 简单模拟：如果连续亏损，收紧止损；如果总是触发止损后上涨，可能放宽一点点。
        losses = [t for t in recent_trades if t.get('pnl_pct', 0) < 0]
        new_rules = self.config['risk_rules'].copy()
        
        if len(losses) > len(recent_trades) / 2:
            print("[Brain] 发现近期胜率较低，AI 决定收紧止损并提高对池子流动性的要求。")
            new_rules["stop_loss_pct"] = max(0.05, new_rules["stop_loss_pct"] - 0.02)
            new_rules["min_liquidity_u"] += 10000
        else:
            print("[Brain] 发现近期交易顺畅，AI 决定保持当前进攻态势，略微放大止盈空间。")
            new_rules["take_profit_pct"] += 0.05

        # 组合新配置并保存
        new_config = self.config.copy()
        new_config["risk_rules"] = new_rules
        self.save_config(new_config)

if __name__ == "__main__":
    # 测试一下大脑的进化功能
    brain = HunterBrain()
    
    # 伪造一点历史数据供其反思
    mock_history = [
        {"token": "MEME1", "buy_price": 1.0, "sell_price": 0.85, "pnl_pct": -0.15, "reason": "stop_loss_triggered"},
        {"token": "DOGE2", "buy_price": 0.1, "sell_price": 0.09, "pnl_pct": -0.10, "reason": "stop_loss_triggered"},
        {"token": "AI_TOKEN", "buy_price": 2.0, "sell_price": 2.5, "pnl_pct": 0.25, "reason": "take_profit_triggered"}
    ]
    with open(HISTORY_PATH, 'w') as f:
        json.dump(mock_history, f)
        
    brain.reflect_and_upgrade()
