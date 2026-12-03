"""MACD 计算（缠论力度比较的辅助代理指标）。

缠师原文立场：MACD 不是缠论本体，只是力度比较的便利工具。
「判断是否背驰均参考黄白线及红绿柱子高度，比较绿柱子面积。」
默认参数 (12, 26, 9)。
"""

from typing import Sequence


def ema(values: Sequence[float], period: int) -> list:
    """指数移动平均。首值以首元素为种子。"""
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(out[-1] + k * (float(v) - out[-1]))
    return out


def macd(closes: Sequence[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> dict:
    """返回 {'dif': [...], 'dea': [...], 'hist': [...]}。

    hist 采用国内常用的「柱高 = (DIF - DEA) × 2」口径，与通达信/同花顺一致，
    便于直接对照看盘软件上的红绿柱面积。
    """
    if not closes:
        return {"dif": [], "dea": [], "hist": []}
    ef, es = ema(closes, fast), ema(closes, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema(dif, signal)
    hist = [(d - s) * 2.0 for d, s in zip(dif, dea)]
    return {"dif": dif, "dea": dea, "hist": hist}
