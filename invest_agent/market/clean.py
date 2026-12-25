"""行情清洗。

Yahoo 的 A 股 ETF 历史有两个已知问题：份额拆分后不做复权（历史价看起来是现在的两三倍），
以及个别日子出现孤立的错误报价。不清洗的话，回撤线会被这些假高点污染。
"""
from __future__ import annotations

from dataclasses import replace

from .yahoo import Series

SPIKE = 0.35  # 孤立 K 线相对前后邻居的偏离超过这个比例
CONTINUOUS = 0.25  # 前后两根 K 线差异小于这个比例，才算"连续"，中间那根才是异常
SPLIT = 0.25  # A 股 ETF 单日涨跌幅有 10% / 20% 的限制，超过它只可能是拆分


def is_cny_etf(symbol: str) -> bool:
    """A 股上市基金的代码：沪市 5 开头，深市 1 开头。"""
    return symbol.endswith((".SS", ".SZ")) and symbol[:1] in ("1", "5")


def isolated_spikes(closes: list[float]) -> list[int]:
    """前后两根 K 线连续、自己却偏离很远的那些位置（最后一根没法验证后一根，不判断）。

    每轮只剔除偏离最大的一根再重新判断，否则紧挨着的两根会互相把对方判成异常。
    """
    out = list(closes)
    origin = list(range(len(closes)))
    removed: list[int] = []
    while True:
        worst, deviation = None, 1.0
        for i in range(1, len(out) - 1):
            low, high = sorted((out[i - 1], out[i + 1]))
            if high / low >= 1 + CONTINUOUS:
                continue
            current = max(out[i] / high, low / out[i])
            if current > 1 + SPIKE and current > deviation:
                worst, deviation = i, current
        if worst is None:
            return sorted(removed)
        removed.append(origin[worst])
        del out[worst]
        del origin[worst]


def adjust_splits(closes: list[float]) -> tuple[list[float], list[int]]:
    """向后复权：发现台阶式跳变时，把之前的 K 线乘上 跳变后/跳变前，缩放到新价位。

    返回 (新序列, 发生拆分的位置)。
    """
    out = list(closes)
    events = []
    for i in range(1, len(out)):
        ratio = out[i] / out[i - 1] if out[i - 1] else 1.0
        if ratio > 1 + SPLIT or ratio < 1 - SPLIT:
            for j in range(i):
                out[j] *= ratio
            events.append(i)
    return out, events


def clean_series(series: Series, *, adjust: bool) -> tuple[Series, list[int], list[int]]:
    """返回 (清洗后的序列, 被剔除的孤立异常 K 线位置, 拆分复权位置)；位置都指原始序列。"""
    spikes = set(isolated_spikes(series.close))
    keep = [i for i in range(len(series.close)) if i not in spikes]
    closes = [series.close[i] for i in keep]
    splits: list[int] = []
    if adjust:
        closes, split_at = adjust_splits(closes)
        splits = [keep[i] for i in split_at]
    return replace(series, times=[series.times[i] for i in keep], close=closes), sorted(spikes), splits
