"""定投计划建议：数字全部由代码算（最新净值 vs 成本价），模型不碰。

smart（涨跌幅模式）口径：低于成本多投、高于成本少投——每偏离成本 1% 调 0.1 倍，
0.5–2.0 封顶/保底（低于成本 10% → 2 倍；高于成本 5% → 0.5 倍）。
2026-12-25 用户确认这就是其本意（12-24 的"高于成本多投"是口误说反）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .clock import CN, is_trading_day
from .config import Portfolio
from .market.metrics import Analysis


@dataclass
class DcaSuggestion:
    ticker: str
    name: str
    schedule: str  # daily / friday
    kind: str  # fixed / smart
    base: float  # 约定基准金额（元）
    due: bool  # 今天是否到期
    amount: int | None = None  # 今日建议投入（元）；未到期为 None
    multiplier: float | None = None  # smart 的实际倍率
    nav: float | None = None
    cost: float | None = None
    dev: float | None = None  # 最新净值相对成本价（正 = 高于成本）
    note: str = ""  # 数据缺失、与风控规则相反等说明


def smart_multiplier(dev: float) -> float:
    """低于成本多投、高于成本少投：每偏离 1% 调 0.1 倍，0.5–2.0 封顶。"""
    return max(0.5, min(2.0, 1.0 - dev * 10.0))


def is_due(schedule: str, now: datetime) -> bool:
    """到期认 A 股交易日（日期按北京时间取）：daily 每个开市日；friday 每个开市的周五（休市的周五那周不投）。"""
    local = now.astimezone(CN)
    if schedule == "daily":
        return is_trading_day(local.date())
    return schedule == "friday" and local.weekday() == 4 and is_trading_day(local.date())


def dca_suggestions(portfolio: Portfolio, an: Analysis, now: datetime) -> list[DcaSuggestion]:
    """所有定投计划的今日建议。净值用指标层的最新价（场外基金 = 最新净值，T+1 口径）。"""
    trigger_of = {s.direction.id: s.trigger for s in an.states}
    style_of = {s.direction.id: s.direction.style for s in an.states}
    out: list[DcaSuggestion] = []
    for holding in portfolio.holdings:
        plan = holding.dca
        if plan is None or plan.amount <= 0:
            continue
        metric = an.metrics.get(holding.ticker)
        item = DcaSuggestion(
            ticker=holding.ticker,
            name=holding.alias or holding.name or holding.ticker,
            schedule=plan.schedule,
            kind=plan.kind,
            base=plan.amount,
            due=is_due(plan.schedule, now),
            nav=metric.price if metric else None,
            cost=holding.cost,
        )
        if not item.due:
            out.append(item)
            continue
        if plan.kind == "fixed":
            item.amount = int(plan.amount)
        elif item.nav is None:
            item.note = "最新净值缺失，按基准金额投"
            item.amount = int(plan.amount)
        elif holding.cost is None:
            item.note = "缺成本价（portfolio.toml 的 cost），按基准金额投"
            item.amount = int(plan.amount)
        else:
            item.dev = item.nav / holding.cost - 1
            item.multiplier = smart_multiplier(item.dev)
            item.amount = int(round(plan.amount * item.multiplier))
        trigger = trigger_of.get(holding.direction)
        if trigger in ("halve", "exit") and style_of.get(holding.direction) != "defensive":
            label = "减半" if trigger == "halve" else "退出"
            item.note = (item.note + "；" if item.note else "") + f"该方向已触发{label}线，继续定投与风控建议相反，由你定"
        out.append(item)
    return out


def dca_table(items: list[DcaSuggestion], portfolio: Portfolio) -> str:
    """定投建议表 + 合计与可用现金对照。"""
    lines = [
        "| 基金 | 计划 | 今日 | 建议投入 | 净值 vs 成本 | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    schedule_label = {"daily": "每日", "friday": "每周五"}
    for item in items:
        plan_text = f"{schedule_label.get(item.schedule, item.schedule)}·{'涨跌幅' if item.kind == 'smart' else '固定'} 基准 {item.base:g} 元"
        due_text = "应投" if item.due else "未到期"
        amount = f"{item.amount} 元" if item.amount is not None else "—"
        if item.dev is not None:
            vs_cost = f"{item.dev:+.1%}（{item.nav:.4f} / {item.cost:.4f}）"
        else:
            vs_cost = "—" if item.cost is None else f"成本 {item.cost:.4f}"
        lines.append(f"| {item.name} | {plan_text} | {due_text} | {amount} | {vs_cost} | {item.note or '—'} |")
    total = sum(item.amount for item in items if item.due)
    cash = portfolio.account.cash
    lines.append(f"\n今日合计 {total:,} 元" + (f"；可用现金 {cash:,.0f} 元" if cash is not None else "") + "。")
    lines.append("涨跌幅模式：低于成本多投、高于成本少投（每偏离 1% 调 0.1 倍，0.5–2 倍封顶）；净值按 T+1 口径。")
    return "\n".join(lines)
