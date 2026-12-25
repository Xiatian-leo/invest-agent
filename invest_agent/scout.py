"""瞭望员（scout）：定期看持仓之外的世界，防止持仓过度集中而错过其他方向的利好。

数字全部由代码算（净值接口拉候选池历史，和当前持仓算相关性），
LLM 只做定性解读——和整个体系"数字归代码"的原则一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import Portfolio, Settings
from .market.funds import load_nav_history, series_from_nav
from .market.metrics import dd_from_high, ret_n


@dataclass
class ScoutView:
    code: str
    name: str
    bucket: str
    chg20: float | None = None
    chg60: float | None = None
    dd60: float | None = None  # 距 60 日高点回撤（负值）
    corr: float | None = None  # 与当前组合日收益的相关系数
    corr_with: str = ""  # 相关性最高的那只持仓


def _daily_returns(closes: list[float]) -> list[float]:
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1]]


def _pearson(a: list[float], b: list[float]) -> float | None:
    """皮尔逊相关。取尾部对齐；窗口不同步（QDII 隔日）时按较短的对齐到尾部。"""
    n = min(len(a), len(b))
    if n < 20:
        return None
    a, b = a[-n:], b[-n:]
    ma, mb = sum(a) / n, sum(b) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return None
    return cov / (va * vb) ** 0.5


def scout_scan(settings: Settings, portfolio: Portfolio, root: Path) -> list[ScoutView]:
    """扫描候选池：动量、回撤、与每只持仓的相关性（取绝对值最高的那个报告）。"""
    if not settings.scout.candidates:
        return []
    codes = [c.code for c in settings.scout.candidates] + [h.ticker for h in portfolio.holdings]
    history = load_nav_history(root, codes)
    lookback = settings.scout.lookback_days

    holding_returns: dict[str, list[float]] = {}
    for holding in portfolio.holdings:
        rows = history.get(holding.ticker) or []
        closes = [value for _, value in reversed(rows)]  # 行情约定时间升序、末尾最新（缓存是最新在前）
        if len(closes) >= lookback:
            holding_returns[holding.name or holding.ticker] = _daily_returns(closes[-lookback - 1 :])

    views: list[ScoutView] = []
    for candidate in settings.scout.candidates:
        rows = history.get(candidate.code) or []
        closes = [value for _, value in reversed(rows)]
        if len(closes) < lookback // 2:  # 历史太短的候选直接跳过
            continue
        view = ScoutView(code=candidate.code, name=candidate.name, bucket=candidate.bucket)
        view.chg20 = ret_n(closes, 20)
        view.chg60 = ret_n(closes, lookback)
        view.dd60 = dd_from_high(closes, lookback)
        candidate_returns = _daily_returns(closes[-lookback - 1 :])
        best_name, best_abs = "", None
        for name, returns in holding_returns.items():
            corr = _pearson(candidate_returns, returns)
            if corr is not None and (best_abs is None or abs(corr) > best_abs):
                best_name, best_abs = name, abs(corr)
                view.corr = corr
        if best_name:
            view.corr_with = best_name
        views.append(view)

    # 高相关的排前面：先看"其实是一回事"的，再看真正的新方向
    return sorted(views, key=lambda v: -(abs(v.corr) if v.corr is not None else -1))


def scout_table(views: list[ScoutView], threshold: float) -> str:
    """候选池数据表：数字归代码，模型和读者都看这一张。"""
    if not views:
        return "候选池为空或净值历史不足。"
    lines = [
        "| 候选 | 类别 | 20日 | 60日 | 距60日高点 | 与持仓最高相关 | 相关对象 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for view in views:
        chg20 = f"{view.chg20:+.1%}" if view.chg20 is not None else "—"
        chg60 = f"{view.chg60:+.1%}" if view.chg60 is not None else "—"
        dd = f"{view.dd60:.1%}" if view.dd60 is not None else "—"
        corr = "—" if view.corr is None else f"{view.corr:+.2f}" + ("（重叠）" if abs(view.corr) >= threshold else "")
        lines.append(f"| {view.name or view.code} | {view.bucket} | {chg20} | {chg60} | {dd} | {corr} | {view.corr_with} |")
    return "\n".join(lines)


def trading_days_since_last_scan(root: Path, today: str) -> int:
    """从决策日志里数自上次瞭望以来的交易日数（journal 按日存，周末不计）。

    从今天往回数：今天之后的记录忽略；每跨过一个盘后复盘记录 +1，
    遇到带 scout_ran 标记的那天停止。没有任何标记时返回大数 → 立即触发。
    """
    from .journal import latest

    folder = root / "journal"
    if not folder.exists():
        return 10**6  # 从没跑过：立即触发
    days = sorted({path.parent.name for path in folder.glob("*/after_close_review-*.json")}, reverse=True)
    count = 0
    for day in days:
        if day >= today:
            continue
        count += 1
        record = latest(root, day, "after_close_review")
        if record and record.get("scout_ran"):
            return count
    return 10**6
