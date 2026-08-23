"""
涅克萨斯融合交易系统 - 参数优化器
蒙特卡洛模拟 + 网格搜索参数优化
"""

import logging
from dataclasses import dataclass
from itertools import product
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class OptimizationResult:
    """优化结果"""
    best_params: dict
    best_score: float
    all_results: list[dict]
    param_importance: dict


class Optimizer:
    """参数优化器"""

    def __init__(self):
        pass

    def grid_search(self, param_grid: dict, evaluate_fn: Callable,
                    maximize: bool = True) -> OptimizationResult:
        """
        网格搜索

        Args:
            param_grid: {param_name: [values]}
            evaluate_fn: 评估函数，接收参数dict，返回分数
            maximize: True=最大化分数，False=最小化

        Returns:
            OptimizationResult
        """
        keys = list(param_grid.keys())
        values = list(param_grid.values())

        all_results = []
        best_score = -float("inf") if maximize else float("inf")
        best_params = None

        for combo in product(*values):
            params = dict(zip(keys, combo))
            try:
                score = evaluate_fn(params)
                all_results.append({"params": params, "score": score})

                if (maximize and score > best_score) or (not maximize and score < best_score):
                    best_score = score
                    best_params = params
            except Exception as e:
                logger.error(f"参数组合 {params} 评估失败: {e}")

        # 参数重要性分析
        importance = self._analyze_importance(all_results, keys)

        return OptimizationResult(
            best_params=best_params,
            best_score=best_score,
            all_results=sorted(all_results, key=lambda x: x["score"], reverse=maximize),
            param_importance=importance,
        )

    def monte_carlo(self, base_params: dict, param_ranges: dict, evaluate_fn: Callable,
                    n_iterations: int = 1000, maximize: bool = True) -> OptimizationResult:
        """
        蒙特卡洛模拟

        Args:
            base_params: 基础参数
            param_ranges: {param_name: (min, max, std)}
            evaluate_fn: 评估函数
            n_iterations: 迭代次数
            maximize: True=最大化

        Returns:
            OptimizationResult
        """
        all_results = []
        best_score = -float("inf") if maximize else float("inf")
        best_params = None

        for _ in range(n_iterations):
            params = {}
            for key, (min_val, max_val, std) in param_ranges.items():
                base = base_params.get(key, (min_val + max_val) / 2)
                noise = np.random.normal(0, std)
                val = np.clip(base + noise, min_val, max_val)
                params[key] = val

            try:
                score = evaluate_fn(params)
                all_results.append({"params": params, "score": score})

                if (maximize and score > best_score) or (not maximize and score < best_score):
                    best_score = score
                    best_params = params
            except Exception as e:
                logger.error(f"蒙特卡洛迭代失败: {e}")

        return OptimizationResult(
            best_params=best_params,
            best_score=best_score,
            all_results=sorted(all_results, key=lambda x: x["score"], reverse=maximize),
            param_importance={},
        )

    def _analyze_importance(self, results: list[dict], param_names: list[str]) -> dict:
        """分析参数重要性"""
        if len(results) < 5:
            return {}

        importance = {}
        for param in param_names:
            values = [r["params"][param] for r in results]
            scores = [r["score"] for r in results]

            # 参数与分数的相关性
            if len(set(values)) > 1:
                corr = np.corrcoef(values, scores)[0, 1]
                importance[param] = abs(corr) if not np.isnan(corr) else 0
            else:
                importance[param] = 0

        return importance