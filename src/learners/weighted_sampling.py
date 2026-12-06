from typing import Dict, List, Tuple

import heapq
import random


def _compute_weights(population: List[Dict]) -> List[float]:
    """
    根据表达的count计算权重，范围限定在1~5之间。
    count越高，权重越高，但最多为基础权重的5倍。
    """
    if not population:
        return []

    counts = []
    for item in population:
        count = item.get("count", 1)
        try:
            count_value = float(count)
        except (TypeError, ValueError):
            count_value = 1.0
        counts.append(max(count_value, 0.0))

    min_count = min(counts)
    max_count = max(counts)

    if max_count == min_count:
        weights = [1.0 for _ in counts]
    else:
        weights = []
        for count_value in counts:
            # 线性映射到[1,5]区间
            normalized = (count_value - min_count) / (max_count - min_count)
            weights.append(1.0 + normalized * 4.0)  # 1~5

    return weights


def weighted_sample(population: List[Dict], k: int) -> List[Dict]:
    """
    随机抽样函数

    Args:
        population: 总体数据列表
        k: 需要抽取的数量

    Returns:
        List[Dict]: 抽取的数据列表
    """
    if not population or k <= 0:
        return []

    if len(population) <= k:
        return population.copy()

    weights = _compute_weights(population)
    # Efraimidis–Spirakis：键越大越优先，heapq 只保留 Top-K。
    keyed: List[Tuple[float, Dict]] = []
    for item, weight in zip(population, weights, strict=True):
        if weight <= 0:
            key = random.random()
        else:
            key = random.random() ** (1.0 / weight)
        keyed.append((key, item))
    return [item for _key, item in heapq.nlargest(k, keyed, key=lambda pair: pair[0])]
