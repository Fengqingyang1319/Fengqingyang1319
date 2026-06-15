import time
import json
import os
import random
from brain import HunterBrain

HISTORY_PATH = "trade_history.json"

class MarketScanner:
    def __init__(self, config):
        self.config = config

    def scan_hot_tokens(self):
        """
        模拟调用 DexScreener / DEXTools API 寻找 BNB Chain 上的热门代币
        """
        print("[Scanner] 正在扫描 BNB Chain 的链上热点...")
        time.sleep(1) # 模拟网络请求
        
        # 伪造几个市场标的
        candidates = [
            {"symbol": "AI_DOGE", "liquidity_u": 100000, "buy_tax": 2, "sell_tax": 2, "is_honeypot": False},
            {"symbol": "SCAM_COIN", "liquidity_u": 20000, "buy_tax": 20, "sell_tax": 99, "is_honeypot": True},
            {"symbol": "NEW_DEFI", "liquidity_u": 500000, "buy_tax": 0, "sell_tax": 0, "is_honeypot": False}
        ]
        
        # 过滤掉不符合 config 规则的代币（如流动性太低、税太高、貔貅）
        valid_tokens = []
        rules = self.config["risk_rules"]
        for t in candidates:
            if t["is_honeypot"]:
                print(f"  [Scanner] 剔除 {t['symbol']} (风险: 疑似貔貅 Honeypot)")
                continue
            if t["liquidity_u"] < rules["min_liquidity_u"]:
                print(f"  [Scanner] 剔除 {t['symbol']} (风险: 流动性 {t['liquidity_u']}U 太低)")
                continue
            if t["buy_tax"] > rules["max_buy_tax_pct"] or t["sell_tax"] > rules["max_sell_tax_pct"]:
                print(f"  [Scanner] 剔除 {t['symbol']} (风险: 交易税过高)")
                continue
                
            valid_tokens.append(t)
            
        return valid_tokens

class TradingExecution:
    def __init__(self, config):
        self.config = config
        self.history = []
        if os.path.exists(HISTORY_PATH):
            with open(HISTORY_PATH, 'r') as f:
                self.history = json.load(f)

    def execute_trade(self, token):
        """
        模拟 Web3.py 的合约交互（买入并监控卖出条件）
        """
        trade_size = self.config["capital_management"]["max_position_size_u"]
        print(f"\n[Execution] 发现猎物 {token['symbol']}，准备扣动扳机。投入资金: {trade_size}U")
        
        # 模拟交易过程
        time.sleep(1)
        
        # 模拟市场涨跌随机结果
        outcome_rand = random.random()
        if outcome_rand < 0.4:
            # 触发止损
            pnl_pct = -self.config["risk_rules"]["stop_loss_pct"]
            reason = "stop_loss_triggered"
        elif outcome_rand > 0.8:
            # 触发止盈
            pnl_pct = self.config["risk_rules"]["take_profit_pct"]
            reason = "take_profit_triggered"
        else:
            # 小幅波动平仓
            pnl_pct = round(random.uniform(-0.05, 0.05), 2)
            reason = "time_exit"
            
        pnl_u = trade_size * pnl_pct
        
        trade_record = {
            "timestamp": time.time(),
            "token": token["symbol"],
            "trade_size_u": trade_size,
            "pnl_pct": pnl_pct,
            "pnl_u": pnl_u,
            "reason": reason
        }
        
        print(f"[Execution] 交易结束 -> 结果: {reason}, 盈亏: {pnl_u:.2f}U ({pnl_pct*100:.1f}%)")
        
        self.history.append(trade_record)
        with open(HISTORY_PATH, 'w') as f:
            json.dump(self.history, f, indent=2)
            
        return trade_record

def run_hunter_bot():
    print("="*50)
    print(" BNB Chain Hunter Bot - 初始化启动 ")
    print("="*50)
    
    brain = HunterBrain()
    scanner = MarketScanner(brain.config)
    trader = TradingExecution(brain.config)
    
    trade_count = 0
    max_loops = 3 # 演示用，只跑3个循环
    
    for i in range(max_loops):
        print(f"\n--- 第 {i+1} 次巡逻 ---")
        
        # 1. 扫描市场
        targets = scanner.scan_hot_tokens()
        
        if not targets:
            print("[Main] 没有符合规则的安全猎物，继续等待...")
            time.sleep(2)
            continue
            
        # 2. 选择最好的一个执行
        best_target = targets[0] 
        trader.execute_trade(best_target)
        trade_count += 1
        
        # 3. 检查是否需要大脑进行反思和自我进化
        if trade_count % brain.config["ai_learning"]["reflection_interval_trades"] == 0:
            print("\n[Main] 触发 AI 神经中枢反思机制...")
            brain.reflect_and_upgrade()
            # 更新 scanner 和 trader 的配置
            scanner.config = brain.config
            trader.config = brain.config
            
        time.sleep(2)

if __name__ == "__main__":
    run_hunter_bot()
