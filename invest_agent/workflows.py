"""三个每日流程的编排。

代码先算（行情快照、指标、规则），专家再解读，顾问综合。模型环节任何失败都回退到模板版，
保证收盘前建议在截止时间前一定出得来。
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from time import monotonic
from typing import Any

from agents import Model, Runner

from .clock import CN, is_trading_day, now_cn
from .config import Job, Portfolio, Settings
from .experts import ANALYSTS, Action, Advice, Comment, DayPlan, Implication, PlanItem, ReviewSummary, ReviewView, ScoutOut, agent
from .journal import latest, record
from .market.metrics import Analysis, DirectionState, analyze
from .market.snapshot import collect_instruments
from .render import bullets, h2, pct, price, share, table
from .rules import (
    LEVEL_LABEL,
    RULE_NAMES,
    TRIGGERED,
    TRIGGER_ACTION,
    TRIGGER_COUNTER,
    TRIGGER_NAMES,
    WARN,
    RuleResult,
    evaluate,
)

TITLES = {"morning_brief": "早盘简报", "preclose_advice": "收盘前建议", "after_close_review": "盘后复盘"}
MARKET_NAMES = {"CN": "A 股", "HK": "港股", "US": "美股"}
SECTION = {
    "overseas": "隔夜美股解读",
    "tape": "盘面解读",
    "themes": "方向强弱",
    "trend": "趋势提示",
    "risk": "风险提示",
    "reviewer": "复盘",
    "scout": "持仓之外（瞭望员）",
}
ADVISOR_SECTION = {"morning_brief": "今日计划", "preclose_advice": "收盘前建议", "after_close_review": "结论"}
ACTION_LABEL = {"hold": "持有", "buy": "买入", "reduce": "减仓", "exit": "退出"}
HOLD_ACTION = {"ok": "hold", "review": "hold", "halve": "reduce", "exit": "exit"}
SIZE = {"hold": "", "reduce": "减到当前的一半", "exit": "先减一半；余下 3 个交易日收盘未收回复核线再清仓"}

US_INDEX = ["^GSPC", "^IXIC", "^DJI", "^RUT", "^SOX"]
SEMI = ["NVDA", "AMD", "TSM", "ASML", "AVGO", "MU", "SMH"]
BIG_TECH = ["AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "BOTZ"]
CHINA_ETF = ["FXI", "MCHI"]
MACRO = ["^TNX", "^IRX", "DX-Y.NYB", "CNY=X", "HKD=X", "GC=F", "^VIX", "NQ=F", "ES=F"]
TAPE = ["000001.SS", "399001.SZ", "399006.SZ", "000688.SS", "000300.SS", "000905.SS", "000852.SS", "^HSI", "^HSCE"]


@dataclass
class RunResult:
    job_id: str
    markdown: str
    headline: str
    llm_used: bool
    notes: list[str] = field(default_factory=list)
    payload: dict = field(default_factory=dict)


# ---------- 代码渲染的数据表 ----------


def _display(metric) -> str:
    if metric.stale and metric.as_of:
        return f"{metric.name}（数据到 {metric.as_of:%m-%d}）"
    return metric.name


YIELDS = {"^TNX", "^IRX"}


def _change_cell(metric) -> str:
    """收益率按百分点变动显示，涨跌百分比会误导。"""
    if metric.symbol in YIELDS and metric.chg1 is not None and metric.price:
        return f"{metric.price - metric.price / (1 + metric.chg1):+.2f} 个百分点"
    return pct(metric.chg1)


def _rows(an: Analysis, symbols: list[str], *, short: bool = False) -> list[list[str]]:
    rows = []
    for symbol in symbols:
        metric = an.metrics.get(symbol)
        if not metric:
            continue
        when = metric.as_of.strftime("%m-%d %H:%M") if metric.as_of else "—"
        if short:
            rows.append([_display(metric), price(metric.price), _change_cell(metric), when])
            continue
        rows.append([_display(metric), price(metric.price), pct(metric.chg1), pct(metric.chg5), pct(metric.chg20), metric.trend, when])
    return rows


def overseas_table(an: Analysis) -> str:
    groups = [
        ("美股指数", US_INDEX, False),
        ("半导体链", SEMI, False),
        ("大型科技与机器人", BIG_TECH, False),
        ("中国资产（美股上市）", CHINA_ETF, False),
        ("利率、汇率、波动与期货", MACRO, True),
    ]
    parts = []
    for title, symbols, short in groups:
        rows = _rows(an, symbols, short=short)
        if rows:
            headers = ["名称", "最新", "当日", "数据时间"] if short else ["名称", "最新", "当日", "5日", "20日", "趋势", "数据时间"]
            parts.append(f"**{title}**\n\n{table(headers, rows)}")
    return "\n\n".join(parts) or "没有取到美股数据。"


def tape_table(an: Analysis) -> str:
    headers = ["名称", "最新", "当日", "5日", "20日", "趋势", "数据时间"]
    note = (
        "创业板指、科创50、沪深300、中证500、中证1000 的 5 日/20 日涨跌和趋势按对应 ETF 计算"
        "（Yahoo 没有这些指数的历史 K 线）。Yahoo 的 A 股成交量不可靠，本版本不算量能。"
    )
    prefix = ""
    if an.regime:
        prefix = f"**大盘状态：{an.regime.regime}**（{'、'.join(an.regime.components)}）——同样的涨跌按此区别对待。\n\n"
    return f"{prefix}{table(headers, _rows(an, TAPE))}\n\n{note}"


def _gap_text(gap: float | None) -> str:
    if gap is None:
        return "—"
    return "已触发" if gap <= 0 else f"再跌 {gap:.1%}"


def _trigger_status(trigger: str) -> str:
    return "正常" if trigger == "ok" else f"{TRIGGER_NAMES[trigger]}线已触发"


def _nav_chg_note(state: DirectionState, today: date) -> str:
    """持仓口径的"当日"其实是净值涨跌；净值不是今天确认的（场外 T+1、QDII 再晚一天），要标出确认日。"""
    if state.basis != "持仓" or state.chg1 is None:
        return ""
    dates = sorted({m.as_of.date() for m in state.members if m.as_of and m.as_of.date() < today})
    return "（净值 " + "、".join(f"{d:%m-%d}" for d in dates) + "）" if dates else ""


def _member_chg(metric, today: date) -> str:
    note = ""
    if (
        len(metric.symbol) == 6  # 场外基金：当日列是净值口径
        and metric.chg1 is not None
        and metric.as_of
        and metric.as_of.date() < today
    ):
        note = f"（净值 {metric.as_of:%m-%d}）"
    return pct(metric.chg1) + note


def direction_table(an: Analysis, settings: Settings) -> str:
    lookback = settings.risk_policy.direction_rules.trailing_lookback_days
    headers = ["方向", "依据", "当日", "5日", "20日", f"距{lookback}日高点", "趋势", "回撤线", "减半线", "破退出线成员", "当前仓位", "上限"]
    rows = []
    for state in an.states:
        rows.append([
            state.direction.name,
            state.basis,
            pct(state.chg1) + _nav_chg_note(state, an.now.date()),
            pct(state.chg5),
            pct(state.chg20),
            pct(state.dd60),
            state.trend,
            _trigger_status(state.trigger),
            _gap_text(state.dist.get("halve")),
            f"{state.members_past_exit}/{len(state.members)}",
            share(state.weight) if state.weight is not None else "未录入",
            share(state.direction.max_weight),
        ])
    return table(headers, rows)


def member_table(an: Analysis, settings: Settings) -> str:
    rules = settings.risk_policy.direction_rules
    headers = ["成员", "方向", "最新", "当日", f"{rules.trailing_lookback_days}日高点", "距高点", "复核线", "减半线", "退出线"]

    def line(metric, threshold: float) -> str:
        return price(metric.high60 * (1 + threshold)) if metric.high60 else "—"

    rows = [
        [
            _display(m), state.direction.name, price(m.price), _member_chg(m, an.now.date()), price(m.high60), pct(m.dd60),
            line(m, rules.trailing_review), line(m, rules.trailing_halve), line(m, rules.trailing_exit),
        ]
        for state in an.states for m in state.members
    ]
    return table(headers, rows)


def direction_section(an: Analysis, settings: Settings) -> str:
    lookback = settings.risk_policy.direction_rules.trailing_lookback_days
    note = f"各方向成员。触发线 = 近 {lookback} 日收盘最高点 × (1 + 阈值)，按收盘价口径。"
    return f"{direction_table(an, settings)}\n\n{note}\n\n{member_table(an, settings)}"


def rules_table(rules: list[RuleResult]) -> str:
    headers = ["规则", "状态", "对象", "说明", "建议动作"]
    rows = [
        [RULE_NAMES.get(r.rule_id, r.rule_id), LEVEL_LABEL.get(r.level, r.level), r.subject, r.message, r.action or "—"]
        for r in rules
    ]
    return table(headers, rows)


def context_block(settings: Settings, portfolio: Portfolio, an: Analysis) -> str:
    """给专家看的背景：你的情况、持仓、关注的方向。"""
    policy = settings.risk_policy
    view = an.portfolio
    lines = [
        "【你的情况】",
        f"- 市场：{'、'.join(settings.profile.markets)}；只做辅助建议，不自动下单。",
        f"- 总仓位：{share(view.invested_ratio) if view.invested_ratio is not None else '未填'}",
    ]
    if an.regime:
        lines.append(
            f"- 大盘状态：{an.regime.regime}（{'、'.join(an.regime.components)}）。"
            "同样的涨跌按大盘状态区别对待：弱市中对回撤要更早行动、对贴着高点的强势方向警惕追涨；强市中回踩更常见、容忍度更高。"
        )
    if view.offensive_weight is not None:
        floor = f"（下限 {share(policy.defensive_floor)}）" if policy.defensive_floor > 0 else "（不设下限）"
        lines.append(
            f"- 进攻型方向合计 {share(view.offensive_weight)}（上限 {share(policy.offensive_cap)}），"
            f"防御型 {share(view.defensive_weight)}{floor}"
        )
    else:
        lines.append("- 持仓明细未录入或占比不全，下面按各方向的代理标的分析。")
    for holding in portfolio.holdings:
        kind = "场外基金" if holding.type == "otc" else "场内 ETF"
        direction = settings.direction(holding.direction)
        label = direction.name if direction else (holding.direction or "未归类")
        short = holding.alias or holding.name or holding.ticker
        mid = f"{holding.name}，{kind}" if holding.alias and holding.name else kind
        lines.append(f"- 持仓：{short}（{mid}，方向 {label}）")
    lines.append("- 关注的方向（由持仓决定，只分析这些）：" if portfolio.holdings else "- 关注的方向：")
    for state in an.states:
        direction = state.direction
        style = "进攻" if direction.style == "offensive" else "防御"
        points = "；".join(direction.watchpoints) if direction.watchpoints else "—"
        lines.append(f"  - {direction.name}（{style}）：{points}")
    if portfolio.holdings:
        held = {h.direction for h in portfolio.holdings if h.direction}
        parked = [d for d in settings.directions if d.id not in held and d.status != "inactive"]
        if parked:
            lines.append(f"- 轮换候选（零持仓，不参与日常分析）：{'、'.join(d.name for d in parked)}")
    return "\n".join(lines)


def holdings_overview(portfolio: Portfolio | None, settings: Settings) -> str:
    """报告开头的持仓一览：每只基金属于哪个方向（别名在前、全名括注，按方向分组排序）。

    没录持仓时返回空——此时方向按代理标的分析，看方向状态表即可。
    """
    if not portfolio or not portfolio.holdings:
        return ""
    rows = []
    for holding in portfolio.holdings:
        direction = settings.direction(holding.direction)
        label = direction.name if direction else (holding.direction or "未归类")
        short = holding.alias or holding.name or holding.ticker
        full = f"{short}（{holding.name}）" if holding.alias and holding.name else short
        rows.append([full, label])
    rows.sort(key=lambda row: (row[1], row[0]))  # 按方向分组，同方向内按名称
    return h2("持仓一览", table(["基金", "方向"], rows))


# ---------- 白话版：给不看术语的读者（初学者）。数据缺哪段就跳哪段，互不拖累 ----------

PLAIN_TRIGGERS = {
    "exit": "跌破了退出线——事先说好的“该走”的线。纪律：先卖一半，剩下的 3 个交易日内收不回复核线就全卖",
    "halve": "跌到了减半线——事先说好的“卖一半”的线，尽快执行，弱市不拖",
    "review": "跌到了复核线——到了“重新检查买入理由”的深度，先备好减仓方案，还不必动手",
    "ok": "没碰任何纪律线，按兵不动就是动作",
}

REGIME_PLAIN = {
    "弱势": "整体趋势向下，这种日子里反弹多半是用来减仓的机会，不是加仓的机会",
    "中性": "没有明确方向，涨跌都别追",
    "强势": "整体趋势向上，回调通常是正常喘息，不是逃跑信号",
}

GLOSSARY = (
    "**小词典**：复核线 / 减半线 / 退出线 = 方向从近期高点跌约 10% / 15% / 20% 时依次触发的纪律线，"
    "跌得越多、动作越重（重新检查 → 卖一半 → 清仓）；空头排列 = 价格走在几条均线之下，趋势向下，多头排列相反；"
    "放量 / 缩量 = 今天成交比近 20 日平均明显多 / 少；主力资金 = 大单买卖的净额，看方向别抠绝对数。"
)


def related_flows(an: Analysis, flows) -> list[str]:
    """资金榜里和持仓方向对得上的条目，写成"方向（对应板块：xx 亿）"。"""
    from .market.flow import DIRECTION_KEYWORDS, fmt_amount

    inflow, outflow = flows
    out = []
    for state in an.states:
        words = DIRECTION_KEYWORDS.get(state.direction.id, [])
        matched = [f for f in (*inflow, *outflow) if any(w in f.name for w in words)]
        if matched:
            joined = "、".join(f"{f.name} {fmt_amount(f.net)}" for f in matched)
            out.append(f"{state.direction.name}（对应板块今天：{joined}）")
    return out


OVERNIGHT_KEY = ["^GSPC", "^IXIC", "^SOX"]  # 标普 / 纳指 / 费城半导体：与持仓最相关的三个


def overnight_line(an: Analysis) -> str:
    """早盘白话版的隔夜句：三个指数一句话。SOX 与 A 股半导体方向的联动最直接。"""
    parts = []
    for symbol in OVERNIGHT_KEY:
        metric = an.metrics.get(symbol)
        if metric and metric.chg1 is not None:
            parts.append(f"{_display(metric)} {pct(metric.chg1)}")
    return "、".join(parts)


def plain_section(an: Analysis, rules: list[RuleResult], settings: Settings, flows, turnover, job_id: str = "after_close_review") -> str:
    """报告最前面的白话版：三个流程各输出自己该关注的内容。

    早盘 = 隔夜美股 + 方向 + 纪律动作 + 词典；收盘前 / 盘后 = 市场量能 + 资金流向
    + 方向 + 纪律动作 + 词典。flows 是 (流入榜, 流出榜) 或 None；turnover 是
    flow.Turnover 或 None——缺哪段跳哪段，持仓和词典两段纯本地数据，始终能出。
    """
    from .market.flow import fmt_amount

    lines: list[str] = []
    if job_id == "morning_brief":
        overnight = overnight_line(an)
        if overnight:
            lines.append(f"**隔夜美股**：{overnight}。其中费城半导体（SOX）和你的半导体方向关系最直接。")
    market_bits = []
    if an.regime:
        market_bits.append(f"大盘{an.regime.regime}：{REGIME_PLAIN.get(an.regime.regime, an.regime.regime)}")
    if turnover:
        if turnover.avg20 and turnover.ratio is not None:
            word = "放量" if turnover.ratio > 0.10 else "缩量" if turnover.ratio < -0.10 else "量能持平"
            direction_word = "多" if turnover.ratio >= 0 else "少"
            market_bits.append(
                f"今天两市成交 {fmt_amount(turnover.today)}，比近 {turnover.history_days} 天平均{direction_word} {abs(turnover.ratio):.0%}（{word}）"
            )
        else:
            market_bits.append(
                f"今天两市成交 {fmt_amount(turnover.today)}（20 日均量还在积累，已有 {turnover.history_days} 天，攒够 5 天开始给放量/缩量结论）"
            )
    if market_bits:
        lines.append("**市场**：" + "。".join(market_bits) + "。")
    if flows and (flows[0] or flows[1]):
        inflow, outflow = flows
        if outflow:
            lines.append("**资金正在卖出**（主力净流出）：" + "、".join(f"{f.name} {fmt_amount(f.net)}" for f in outflow) + "。")
        if inflow:
            lines.append("**资金正在买入**（主力净流入）：" + "、".join(f"{f.name} {fmt_amount(f.net)}" for f in inflow) + "。")
        hits = related_flows(an, flows)
        if hits:
            lines.append("**和你持仓有关的板块**：" + "；".join(hits) + "。")
    if an.states:
        held = [
            f"- **{s.direction.name}**：今天 {pct(s.chg1)}{_nav_chg_note(s, an.now.date())}。{PLAIN_TRIGGERS.get(s.trigger, s.trigger)}"
            for s in an.states
        ]
        lines.append("**你的方向**：\n" + "\n".join(held))
    actions = [r for r in rules if r.level == TRIGGERED and r.action and r.action != "—"]
    if actions:
        lines.append(
            "**接下来按纪律要做的事**（正式报告“规则检查”的人话版）：\n"
            + "\n".join(f"- {r.subject}：{r.action}" for r in actions[:5])
        )
    lines.append(GLOSSARY)
    return h2("今天怎么说（白话版）", "\n\n".join(lines))


def compare_section(settings: Settings, an: Analysis, now: datetime) -> str:
    """今天的早盘计划、收盘前建议 vs. 现在的实际走势。盘后补跑的记录要标出来，否则会高估计划的有效性。"""
    day = now.strftime("%Y-%m-%d")
    parts = []
    preclose = latest(settings.root, day, "preclose_advice")
    for record, label in ((latest(settings.root, day, "morning_brief"), "早盘计划"), (preclose, "收盘前建议")):
        if not record:
            continue
        stamp = record.get("generated_at", "")
        note = ""
        if stamp and stamp[11:16] > "15:00":
            note = f"（{stamp[11:16]} 盘后补跑，对照只做回看，不代表当时的信息）"
        parts.append(f"**{label}**（{stamp[11:16]}）：{record.get('headline', '')}{note}")
    if not parts:
        parts.append("今天还没有更早的早盘计划或收盘前建议记录。")
    before = {s["direction"]: s for s in (preclose or {}).get("states", [])}
    rows = []
    for state in an.states:
        old = before.get(state.direction.id)
        if old:
            rows.append([
                state.direction.name, pct(old.get("chg1")), pct(state.chg1),
                _trigger_status(old.get("trigger", "ok")), _trigger_status(state.trigger),
            ])
    if rows:
        parts.append(table(["方向", "收盘前涨跌", "现在涨跌", "收盘前状态", "现在状态"], rows))
    return "\n\n".join(parts)


# ---------- 模板版（不依赖模型） ----------


def _basis(state: DirectionState, rules) -> str:
    if state.dd60 is None:
        return "历史数据不足，无法判断回撤线"
    if state.trigger == "ok":
        return f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}，未触及任何回撤线"
    threshold = getattr(rules, f"trailing_{state.trigger}")
    return f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}，已触及{TRIGGER_NAMES[state.trigger]}线（{threshold:.0%}）"


def _is_high_zone(state: DirectionState, rules) -> bool:
    """高位区（追涨拦截条件）：贴着 60 日高点且 20 日过热。"""
    return (
        state.dd60 is not None
        and state.chg20 is not None
        and state.dd60 >= rules.near_high
        and state.chg20 >= rules.hot_20d
    )


def template_action(state: DirectionState, rules) -> Action:
    action = HOLD_ACTION[state.trigger]
    basis = _basis(state, rules)
    if action == "hold" and _is_high_zone(state, rules):
        basis += f"；处于高位区（20 日已涨 {state.chg20:+.1%}），不追加"
    return Action(
        target=state.direction.name,
        action=action,
        size=SIZE[action],
        basis=basis,
        counter_view=TRIGGER_COUNTER[state.trigger],
    )


def template_advice(an: Analysis, settings: Settings) -> Advice:
    rules = settings.risk_policy.direction_rules
    policy = settings.risk_policy
    view = an.portfolio
    # 压舱石不做动量止损：回撤线动作只给进攻型方向（防御型只随 defensive_floor 再平衡）
    actions = [
        template_action(state, rules)
        for state in an.states
        if state.direction.style != "defensive"
    ]
    if view.invested_ratio is not None and view.invested_ratio > policy.invested_band[1]:
        cap = policy.invested_band[1]
        actions.append(
            Action(
                target="整体仓位", action="reduce", size=f"降到 {cap:.0%} 以内",
                basis=f"总仓位 {view.invested_ratio:.0%}，高于区间上限 {cap:.0%}",
                counter_view="刚加仓且逻辑没变的话，可以先设一个明确的止损位再持有",
            )
        )
    if not actions:
        actions.append(
            Action(
                target="组合", action="hold", size="",
                basis="没有进攻型方向触发回撤线" if an.states else "没有取到方向数据",
                counter_view="—",
            )
        )
    triggered = [s for s in an.states if s.trigger in ("halve", "exit") and s.direction.style != "defensive"]
    headline = (
        f"{len(triggered)} 个方向触发回撤线：{'、'.join(s.direction.name for s in triggered)}"
        if triggered else "没有方向触发回撤线，建议持有"
    )
    return Advice(headline=headline, actions=actions, watch=[])


LEVELS = ("review", "halve", "exit")


def template_plan(an: Analysis, settings: Settings) -> list[PlanItem]:
    """每个方向：先写当前已经触发的那一档（如果有），再写之后每一档的触发条件。

    防御型方向不适用回撤线，不出现在条件计划里（按目标仓位再平衡）。
    """
    rules = settings.risk_policy.direction_rules
    items = []
    for state in an.states:
        if state.direction.style == "defensive":
            continue
        name = state.direction.name
        if state.dd60 is None:
            items.append(PlanItem(target=name, condition="历史数据不足", then="暂不给条件，先补数据", basis="—"))
            continue
        if _is_high_zone(state, rules):
            items.append(PlanItem(
                target=name,
                condition=f"当前处于高位区（距 60 日高点 {state.dd60:.1%}，20 日已涨 {state.chg20:+.1%}）",
                then="不追加，等回踩复核线企稳后再评估",
                basis="追涨拦截",
            ))
        pending = LEVELS
        if state.trigger != "ok":
            current = state.trigger
            items.append(PlanItem(
                target=name, condition=f"当前已触及{TRIGGER_NAMES[current]}线（回撤 {state.dd60:.1%}）",
                then=TRIGGER_ACTION[current], basis=f"风控规则 trailing_{current}",
            ))
            pending = LEVELS[LEVELS.index(current) + 1:]
        for key in pending:
            threshold = getattr(rules, f"trailing_{key}")
            items.append(PlanItem(
                target=name,
                condition=f"收盘前较现价再跌 {state.dist[key]:.1%}（自 {rules.trailing_lookback_days} 日高点回撤到 {threshold:.0%}）",
                then=TRIGGER_ACTION[key], basis=f"风控规则 trailing_{key}",
            ))
        items.append(PlanItem(target=name, condition="以上都没有发生", then="持有，不按回撤线操作", basis="无触发不动"))
    return items or [PlanItem(target="无方向数据", condition="—", then="先确认行情取数", basis="没有取到方向数据")]


def template_summary(an: Analysis, rules: list[RuleResult]) -> ReviewSummary:
    ranked = sorted((s for s in an.states if s.chg1 is not None), key=lambda s: s.chg1, reverse=True)
    if ranked:
        headline = f"今日 {ranked[0].direction.name} 最强（{pct(ranked[0].chg1)}），{ranked[-1].direction.name} 最弱（{pct(ranked[-1].chg1)}）。"
    else:
        headline = "今日没有取到方向数据。"
    flagged = [r for r in rules if r.level == TRIGGERED]
    headline += f"规则检查有 {len(flagged)} 条已触发。"
    tomorrow = [f"{r.subject}：{r.action}" for r in flagged if r.action][:3] or ["没有已触发的规则，继续按计划持有"]
    return ReviewSummary(headline=headline, tomorrow=tomorrow)


# ---------- 模型输出的渲染与校验 ----------


def render_view(key: str, view) -> str:
    if key == "overseas":
        parts = [view.summary]
        if view.drivers:
            parts.append("**驱动因素**\n\n" + bullets(view.drivers))
        if view.implications:
            parts.append(table(["方向", "影响", "理由"], [[i.direction, i.effect, i.reason] for i in view.implications]))
        return "\n\n".join(parts)
    if key == "themes":
        parts = [view.summary]
        if view.per_direction:
            parts.append(table(["方向", "观察"], [[c.target, c.view] for c in view.per_direction]))
        return "\n\n".join(parts)
    if key == "trend":
        return table(["方向", "解读"], [[c.target, c.view] for c in view.per_direction])
    if key == "tape":
        return "\n\n".join([f"**{view.summary}**", bullets(view.points)] if view.points else [view.summary])
    if key == "risk":
        return bullets(view.concerns)
    return json.dumps(view.model_dump(), ensure_ascii=False)


def render_plan(plan: DayPlan) -> str:
    parts = [
        f"> **{plan.headline}**",  # blockquote = 结论提示框（HTML 里琥珀底加粗）
        table(["方向", "如果", "则", "依据"], [[i.target, i.condition, i.then, i.basis or "—"] for i in plan.items]),
    ]
    if plan.watch_tonight:
        parts.append("**今晚关注**\n\n" + bullets(plan.watch_tonight))
    return "\n\n".join(parts)


def render_advice(advice: Advice) -> str:
    parts = [
        f"> **{advice.headline}**",  # blockquote = 结论提示框（HTML 里琥珀底加粗）
        table(
            ["目标", "动作", "幅度", "依据", "反方观点"],
            [[a.target, ACTION_LABEL[a.action], a.size or "—", a.basis or "—", a.counter_view or "—"] for a in advice.actions],
        ),
    ]
    if advice.watch:
        parts.append("**今晚 / 明早关注**\n\n" + bullets(advice.watch))
    return "\n\n".join(parts)


def render_review(view: ReviewView) -> str:
    groups = (("说对的", view.hits), ("出入较大的", view.misses), ("要记住的", view.lessons))
    return "\n\n".join(f"**{title}**\n\n{bullets(items)}" for title, items in groups if items) or "没有结论。"


VERDICT_LABEL = {"candidate": "值得候选", "duplicate": "与持仓一回事", "watch": "继续观察"}


@dataclass
class ScoutResult:
    """瞭望员一次扫描的完整结果：模型判断 + 同源的数据表。

    表在跑模型的同一个 scout_scan 里生成，渲染和 journal 都用它，不再二次扫描
    （两遍扫描会因净值增量刷新出现两个版本的数据）。
    """

    output: ScoutOut
    table: str

    def model_dump(self) -> dict:  # 进 journal 和顾问上下文；表是字符串，别嵌 markdown 进结构化输出
        return {"summary": self.output.summary, "comments": [c.model_dump() for c in self.output.comments], "table": self.table}


def render_scout(scout: ScoutResult) -> str:
    """瞭望员段落：候选数据表（代码算）+ 模型的定性判断。"""
    output = scout.output
    parts = [f"> **{output.summary}**", "候选池数据（与当前持仓的相关性由代码按 60 日日收益计算）：", "", scout.table, "", "**判断**"]
    rows = [[VERDICT_LABEL.get(c.verdict, c.verdict), c.bucket, c.reason] for c in output.comments]
    if rows:
        parts.append(table_rows(["结论", "类别", "理由"], rows))
    hinted = [c for c in output.comments if c.verdict == "candidate"]
    if hinted:
        names = "、".join(c.bucket for c in hinted)
        parts.append(f"\n要把哪个类别加进 `config.toml` 的轮换候选（`status = \"watchlist\"`），说一声我来改：{names}")
    return "\n".join(parts)


def table_rows(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join([" --- "] * len(headers)) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def render_summary(summary: ReviewSummary) -> str:
    text = f"> **{summary.headline}**"  # blockquote = 结论提示框（HTML 里琥珀底加粗）
    if summary.tomorrow:
        text += "\n\n**明天盯**\n\n" + bullets(summary.tomorrow)
    return text


def validate_output(job_id: str, output, an: Analysis, settings: Settings) -> list[str]:
    """模型输出不合格就抛错（由上层回退模板）；合格但有遗漏的，在这里补上并说明。"""
    notes: list[str] = []
    if isinstance(output, DayPlan):
        if not output.items:
            raise ValueError("模型没有给出任何计划条目")
        for item in output.items:
            if not item.condition.strip() or not item.then.strip():
                raise ValueError(f"「{item.target}」的计划条目缺少条件或动作")
    elif isinstance(output, Advice):
        if not output.actions:
            raise ValueError("模型没有给出任何建议")
        for action in output.actions:
            if action.action != "hold" and (not action.basis.strip() or not action.counter_view.strip()):
                raise ValueError(f"「{action.target}」的建议缺少依据或反方观点")
        # 风控的权力在代码里：触发了减半/退出线的进攻型方向必须有对应动作（防御型豁免）
        for state in an.states:
            if state.trigger not in ("halve", "exit") or state.direction.style == "defensive":
                continue
            if not any(name in a.target for a in output.actions for name in (state.direction.name, state.direction.id)):
                output.actions.append(template_action(state, settings.risk_policy.direction_rules))
                notes.append(f"「{state.direction.name}」已触发{TRIGGER_NAMES[state.trigger]}线，但模型没有给出动作，已按规则补上")
    elif isinstance(output, ReviewSummary):
        if not output.headline.strip():
            raise ValueError("模型没有给出结论")
    return notes


# ---------- 编排 ----------


def _parse_hm(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def _budget(job: Job, now: datetime, default: float) -> float:
    """收盘前建议有截止时间：模型最多用到截止前 20 秒，超时就回退模板。"""
    try:
        if not (job.schedule and job.deadline) or not is_trading_day(now.date()):
            return default
        start, deadline = _parse_hm(job.schedule), _parse_hm(job.deadline)
    except ValueError:
        return default
    if start <= now.time() < deadline:
        left = (datetime.combine(now.date(), deadline, tzinfo=CN) - now).total_seconds() - 20
        return max(20.0, min(default, left))
    return default


async def _call(agent, prompt: str):
    result = await Runner.run(agent, prompt, max_turns=2)
    usage = result.context_wrapper.usage
    if usage:
        _USAGE.update({
            "input_tokens": _USAGE.get("input_tokens", 0) + (getattr(usage, "input_tokens", 0) or 0),
            "output_tokens": _USAGE.get("output_tokens", 0) + (getattr(usage, "output_tokens", 0) or 0),
            "requests": _USAGE.get("requests", 0) + 1,
        })
    return result.final_output


_JUNK = re.compile(r"\}\s*,?\s*\{")  # 结构化输出里偶尔夹带的 JSON 残片
_USAGE: dict[str, int] = {}  # 本次运行的 token 用量（SDK usage 汇总），进 journal 和耗时备注


def _tidy_views(views: dict[str, Any], an: Analysis, notes: list[str], aliases: list[str] | None = None) -> None:
    """模型偶尔会把几个方向并成一条、带上 JSON 残片，或者编造数据里没有的内容。

    只保留能对上方向名的条目（方向名来自本次实际分析的方向，零持仓的方向不在其列），
    正文截到第一个残片之前；对不上的丢掉并说明。
    复盘官的每条内容必须提到数据里真实存在的方向、标的或规则名，否则视为幻觉丢掉。
    aliases 是持仓简称（大摩、嘉实这类），提它们也算接地。
    """
    names = [s.direction.name for s in an.states]

    def match(text: str) -> str | None:
        return next((name for name in names if name in text), None)

    for key in ("themes", "trend"):
        view = views.get(key)
        if view is None:
            continue
        kept = []
        for comment in view.per_direction:
            name = match(comment.target)
            text = _JUNK.split(comment.view)[0].strip(" ，,；;")
            if name and text:
                kept.append(Comment(target=name, view=text))
        if len(kept) != len(view.per_direction):
            notes.append(f"{SECTION[key]}：有 {len(view.per_direction) - len(kept)} 条对不上具体方向，已去掉")
        view.per_direction = kept

    overseas = views.get("overseas")
    if overseas is not None:
        kept = []
        for item in overseas.implications:
            name = match(item.direction)
            if name:
                kept.append(Implication(direction=name, effect=item.effect, reason=item.reason))
        if len(kept) != len(overseas.implications):
            notes.append(f"{SECTION['overseas']}：有 {len(overseas.implications) - len(kept)} 条影响判断对不上具体方向，已去掉")
        overseas.implications = kept

    reviewer = views.get("reviewer")
    if reviewer is not None:
        _tidy_reviewer(views, an, notes, aliases)


def _tidy_reviewer(views: dict[str, Any], an: Analysis, notes: list[str], aliases: list[str] | None = None) -> None:
    """复盘官的每条内容必须提到数据里真实存在的方向、标的或规则名，否则视为幻觉丢掉。

    模型偶尔会把整篇报告塞进一个字符串（带 markdown 标题）或漏出无关的残片，这类条目也一并丢弃。
    """
    reviewer = views.get("reviewer")
    if reviewer is None:
        return
    names = [s.direction.name for s in an.states]
    entities = names + (aliases or []) + ["组合", "仓位"] + list(RULE_NAMES.values()) + sorted({m.name for m in an.metrics.values() if m.name})

    def grounded(point: str) -> bool:
        if len(point) > 400 or "\n#" in point or point.strip().startswith("#"):
            return False
        return any(entity in point for entity in entities)

    dropped = 0
    for field_name in ("hits", "misses", "lessons"):
        points = getattr(reviewer, field_name)
        kept = [point for point in points if grounded(point)]
        dropped += len(points) - len(kept)
        setattr(reviewer, field_name, kept)
    if dropped:
        notes.append(f"复盘：有 {dropped} 条内容对不上行情数据、过长或夹带残片，已去掉")
        if not (reviewer.hits or reviewer.misses or reviewer.lessons):
            del views["reviewer"]


def _fmt_seconds(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    return f"{int(seconds // 60)} 分 {int(seconds % 60):02d} 秒"


async def _scout_coro(job: Job, settings: Settings, portfolio: Portfolio, model, context: str, now: datetime):
    """瞭望员：代码先扫候选池（动量/回撤/与持仓的相关性），模型再做定性解读。"""
    from .scout import scout_scan, scout_table

    views = scout_scan(settings, portfolio, settings.root)
    table = scout_table(views, settings.scout.correlation_threshold)
    prompt = (
        f"{context}\n\n【候选池数据表】（与当前持仓的相关性由代码按 60 日日收益计算，标（重叠）的超过阈值）\n{table}\n\n"
        "结合大盘状态和你的持仓集中度，判断每个类别值不值得进入轮换候选。"
    )
    scout_agent = agent("scout", settings, job.id, model)
    output = await _call(scout_agent, prompt)
    # 接地校验：bucket 必须对得上候选池里的类别；对不上的丢弃并说明
    buckets = {v.bucket for v in views}
    kept = [c for c in output.comments if c.bucket in buckets]
    if len(kept) != len(output.comments):
        dropped = len(output.comments) - len(kept)
        output.comments = kept
        output.summary += f"（{dropped} 条类别名对不上候选池，已丢弃）"
    return ScoutResult(output=output, table=table)  # 表格与模型判断同源同版：渲染时不再重扫


async def _run_experts(
    job: Job,
    settings: Settings,
    portfolio: Portfolio,
    an: Analysis,
    rules: list[RuleResult],
    model,
    now: datetime,
    deadline: float,
) -> tuple[dict[str, Any], list[str]]:
    """按环节跑专家。哪个环节没跑完就记下来并停下，前面已经完成的结果保留给报告用。"""
    context = context_block(settings, portfolio, an)
    direction = direction_section(an, settings)
    tape = tape_table(an)
    data = {
        "overseas": f"{overseas_table(an)}\n\n{direction}",
        "tape": tape,
        "themes": direction,
        "trend": direction,
        "risk": f"{direction}\n\n{rules_table(rules)}",
    }
    wanted = [e for e in job.experts if e == "advisor" or e in ANALYSTS or e == "reviewer"]
    views: dict[str, Any] = {}
    timings: dict[str, float] = {}
    notes: list[str] = []
    started = monotonic()

    async def call(key: str, target, prompt: str):
        began = monotonic()
        output = await _call(target, prompt)
        timings[key] = monotonic() - began
        return output

    async def stage(name: str, coro):
        """在截止时间前等一个环节。失败或超时就记下来并返回 None。"""
        try:
            return await asyncio.wait_for(coro, timeout=max(1.0, deadline - monotonic()))
        except Exception as exc:
            notes.append(f"{name}环节没有完成（{type(exc).__name__}: {str(exc)[:200]}），这部分改用模板")
            if name == "瞭望员":
                views["scout_failed_note"] = f"瞭望员模型判断未完成（{type(exc).__name__}），数据表仍由代码给出"
            return None

    analysts = [e for e in wanted if e in ANALYSTS]
    results = await stage(
        "分析师",
        asyncio.gather(*(call(e, agent(e, settings, job.id, model), f"{context}\n\n【行情数据】\n{data[e]}") for e in analysts)),
    )
    if results is None:
        return {}, notes
    views.update(zip(analysts, results))
    aliases = [h.alias for h in portfolio.holdings if h.alias]
    _tidy_views(views, an, notes, aliases)

    if "reviewer" in wanted:
        prompt = (
            f"{context}\n\n【今天的预期与结果】\n{compare_section(settings, an, now)}"
            f"\n\n【行情数据】\n{tape}\n\n{direction}\n\n{rules_table(rules)}"
        )
        review = await stage("复盘官", call("reviewer", agent("reviewer", settings, job.id, model), prompt))
        if review is not None:
            views["reviewer"] = review
            _tidy_reviewer(views, an, notes, aliases)

    # 瞭望员：每 N 个交易日看一次持仓之外的世界，防止过度集中
    if job.id == "after_close_review" and settings.scout.enabled:
        from .scout import trading_days_since_last_scan

        if trading_days_since_last_scan(settings.root, now.strftime("%Y-%m-%d")) >= settings.scout.every_n_trading_days:
            # 独立预算：5 个交易日才跑一次，模型还要读 12 行候选表，给足时间（glm-5.4 单次约 1–2 分钟）

            async def run_scout():
                scan = await asyncio.wait_for(_scout_coro(job, settings, portfolio, model, context, now), timeout=420.0)
                views["scout"] = scan

            await stage("瞭望员", run_scout())
        else:
            views["scout_skipped"] = f"距上次扫描不足 {settings.scout.every_n_trading_days} 个交易日，本次跳过"

    if "advisor" in wanted:
        advisor_data = {
            "morning_brief": data["overseas"],
            "preclose_advice": f"{tape}\n\n{direction}",
            "after_close_review": f"{tape}\n\n{direction}\n\n【今天的预期与结果】\n{compare_section(settings, an, now)}",
        }[job.id]
        # 只打包模型输出对象；views 里可能混着 scout_skipped 之类的说明字符串
        opinions = {key: value.model_dump() for key, value in views.items() if hasattr(value, "model_dump")}
        prompt = (
            f"{context}\n\n【行情数据】\n{advisor_data}\n\n【规则检查】\n{rules_table(rules)}"
            f"\n\n【分析师意见】\n{json.dumps(opinions, ensure_ascii=False, indent=1)}"
        )
        advice = await stage("顾问", call("advisor", agent("advisor", settings, job.id, model), prompt))
        if advice is not None:
            try:
                notes.extend(validate_output(job.id, advice, an, settings))
                views["advisor"] = advice
            except ValueError as exc:
                notes.append(f"顾问的输出不合格（{exc}），结论部分改用模板")
    if timings:
        labels = {e.id: e.name for e in settings.experts}
        labels.setdefault("advisor", "顾问")
        tokens = ""
        if _USAGE.get("requests"):
            tokens = f"；token {sum(v for k, v in _USAGE.items() if k != 'requests'):,}（入 {_USAGE.get('input_tokens', 0):,} / 出 {_USAGE.get('output_tokens', 0):,}，{_USAGE['requests']} 次调用）"
        notes.append(f"模型耗时：{'、'.join(f'{labels.get(k, k)} {_fmt_seconds(v)}' for k, v in timings.items())}；合计 {_fmt_seconds(monotonic() - started)}{tokens}")
    return views, notes


def _version_label(views: dict[str, Any], llm_used: bool) -> str:
    if not llm_used:
        return "模板版"
    if "advisor" in views:
        return "模型版"
    return "模型版（结论为模板）"  # 分析师跑完了，顾问环节超时或失败


def _header(job_id: str, job: Job, an: Analysis, now: datetime, views: dict[str, Any]) -> str:
    sessions = "｜".join(f"{MARKET_NAMES[m]} {an.sessions.get(m, '—')}，数据 {an.data_as_of.get(m, '—')}" for m in ("CN", "HK", "US"))
    return "\n".join([
        f"# {TITLES.get(job_id, job.name or job_id)} · {now:%Y-%m-%d %H:%M}",
        "",
        f"{sessions}　｜　版本：{_version_label(views, bool(views))}",
        "",
        "",
    ])


def _footer(settings: Settings, notes: list[str]) -> str:
    lines = ["---"]
    if notes:
        lines += ["**备注**", "", bullets(notes), ""]
    if settings.risk_policy.status == "draft":
        lines.append('风控数值还是建议初始值（`risk_policy.status = "draft"`），确认后请改成 `confirmed`。')
    lines.append("以上是辅助建议，不构成投资建议。完整报告保存在 `reports/` 目录。")
    return "\n".join(lines)


def _assemble(
    job_id: str,
    job: Job,
    settings: Settings,
    an: Analysis,
    rules: list[RuleResult],
    views: dict[str, Any],
    llm_used: bool,
    notes: list[str],
    now: datetime,
    portfolio: Portfolio | None = None,
    flows=None,
    turnover=None,
) -> RunResult:
    advisor = views.get("advisor")
    version = _version_label(views, llm_used)
    body: list[str] = []
    # 白话版放最前面：先看人话，再看术语。三个流程各输出自己该关注的内容
    # （早盘是隔夜+方向，收盘前/盘后是量能+资金+方向），不是同一模板缺哪段少哪段
    body.append(plain_section(an, rules, settings, flows, turnover, job_id))
    overview = holdings_overview(portfolio, settings)
    if overview:
        body.append(overview)  # 持仓一览放在白话版之后：每只基金属于哪个方向
    dca_items: list = []  # 收盘前建议里的今日定投（其他流程为空）
    if job_id == "morning_brief":
        plan = advisor if isinstance(advisor, DayPlan) else DayPlan(
            headline="按风控规则生成的条件计划（模板版）",
            items=template_plan(an, settings),
            watch_tonight=["美股期货和港股开盘的表现", "今晚美国有没有重要数据、会议或财报"],
        )
        body += [h2("隔夜美股", overseas_table(an)), h2("方向状态", direction_section(an, settings))]
        for key in ("overseas", "trend", "risk"):
            if key in views:
                body.append(h2(SECTION[key], render_view(key, views[key])))
        body.append(h2(ADVISOR_SECTION[job_id], render_plan(plan)))
        headline, items = plan.headline, [item.model_dump() for item in plan.items]
    elif job_id == "preclose_advice":
        advice = advisor if isinstance(advisor, Advice) else template_advice(an, settings)
        body += [
            h2("A 股与港股盘面", tape_table(an)),
            h2("方向状态", direction_section(an, settings)),
            h2("规则检查", rules_table(rules)),
        ]
        for key in ("tape", "themes"):
            if key in views:
                body.append(h2(SECTION[key], render_view(key, views[key])))
        body.append(h2(ADVISOR_SECTION[job_id], render_advice(advice)))
        if portfolio is not None:
            from .dca import dca_suggestions, dca_table

            dca_items = dca_suggestions(portfolio, an, now)
            if dca_items:
                body.append(h2("今日定投", dca_table(dca_items, portfolio)))
        cutoff = settings.risk_policy.entry_exit.otc_order_cutoff
        body.append(f"场外基金：{cutoff} 前提交，按当日净值成交。")
        headline, items = advice.headline, [a.model_dump() for a in advice.actions]
    else:
        summary = advisor if isinstance(advisor, ReviewSummary) else template_summary(an, rules)
        body += [
            h2("A 股与港股盘面", tape_table(an)),
            h2("方向状态", direction_section(an, settings)),
            h2("规则检查", rules_table(rules)),
            h2("预期对照", compare_section(settings, an, now)),
        ]
        if "reviewer" in views:
            body.append(h2(SECTION["reviewer"], render_review(views["reviewer"])))
        if "scout" in views:
            body.append(h2(SECTION["scout"], render_scout(views["scout"])))
        elif isinstance(views.get("scout_skipped"), str):
            body.append(h2(SECTION["scout"], f"_{views['scout_skipped']}_"))
        elif settings.scout.enabled and job_id == "after_close_review" and portfolio is not None:
            # 瞭望员已触发但模型环节没完成：数据表照给（数字由代码算），只是没有定性判断
            from .scout import scout_scan, scout_table

            scan = scout_scan(settings, portfolio, settings.root)
            if scan:
                note = views.get("scout_failed_note")
                prefix = f"_{note}_\n\n" if note else "_模型判断未完成，以下为代码计算的候选数据。_\n\n"
                body.append(h2(SECTION["scout"], prefix + scout_table(scan, settings.scout.correlation_threshold)))
        body.append(h2(ADVISOR_SECTION[job_id], render_summary(summary)))
        headline, items = summary.headline, [{"tomorrow": t} for t in summary.tomorrow]

    markdown = _header(job_id, job, an, now, views) + "\n".join(body) + "\n" + _footer(settings, notes)
    payload = {
        "job": job_id,
        "title": TITLES.get(job_id, job.name or job_id),
        "date": now.strftime("%Y-%m-%d"),
        "generated_at": now.isoformat(timespec="seconds"),
        "version": version,
        "llm_used": llm_used,
        "model_usage": dict(_USAGE) if _USAGE.get("requests") else None,  # 本次运行的 token 用量（成本观测）
        "otc_cutoff": settings.risk_policy.entry_exit.otc_order_cutoff,
        "dca": [asdict(item) for item in dca_items] if job_id == "preclose_advice" else [],
        "headline": headline,
        "items": items,
        "advisor": advisor.model_dump() if advisor is not None else None,
        "views": {key: value.model_dump() for key, value in views.items() if key != "advisor" and hasattr(value, "model_dump")},
        "scout_ran": "scout" in views or "scout_failed_note" in views,
        "regime": {"label": an.regime.regime, "components": an.regime.components} if an.regime else None,
        "states": [
            {
                "direction": s.direction.id, "name": s.direction.name,
                "chg1": s.chg1, "chg1_note": _nav_chg_note(s, an.now.date()),
                "dd60": s.dd60, "trigger": s.trigger,
            }
            for s in an.states
        ],
        "rules": [asdict(r) for r in rules if r.level in (WARN, TRIGGERED)],
        "notes": notes,
    }
    return RunResult(job_id=job_id, markdown=markdown, headline=headline, llm_used=llm_used, notes=notes, payload=payload)


async def run_job(
    job_id: str,
    settings: Settings,
    portfolio: Portfolio,
    snapshot,
    *,
    use_llm: bool = True,
    model: str | Model | None = None,
    now: datetime | None = None,
    timeout_s: float = 300.0,
    ignore_deadline: bool = False,
) -> RunResult:
    now = now or now_cn()
    _USAGE.clear()  # 模块级计数器按"每次运行"归零：schedule 常驻进程里多次运行不能互相累计
    job = settings.job(job_id)
    if job is None:
        raise ValueError(f"config.toml 里没有流程 {job_id!r}")
    instruments = collect_instruments(settings, portfolio)
    an = analyze(settings, portfolio, snapshot, now, instruments)
    rules = evaluate(settings, portfolio, an, now)
    notes = list(an.notes)
    views: dict[str, Any] = {}
    if use_llm:
        if "advisor" not in job.experts:
            notes.append(f"流程 {job.name or job_id} 没有配置顾问，结论部分使用模板。")
        try:
            # 截止时间由 _budget 决定：收盘前建议最晚用到 14:55 前 20 秒，其余流程用 timeout_s；
            # 手动补跑（ignore_deadline）不做压缩，模型用满预算
            budget = timeout_s if ignore_deadline else _budget(job, now, timeout_s)
            views, model_notes = await _run_experts(
                job, settings, portfolio, an, rules, model, now, monotonic() + budget
            )
            notes.extend(model_notes)
        except Exception as exc:  # 模型环节失败不该让报告发不出去
            notes.append(f"模型环节没有完成，这部分回退到模板版：{type(exc).__name__}: {exc}")
    llm_used = bool(views)
    flows = turnover = None
    if job_id in ("preclose_advice", "after_close_review"):
        from .market import flow as _flow

        flows = _flow.fetch_sector_flows()
        # 只有复盘沉淀量能历史；盘中报告只读，免得半日量污染均量
        turnover = _flow.market_turnover(settings.root, persist=job_id == "after_close_review")
    result = _assemble(job_id, job, settings, an, rules, views, llm_used, notes, now, portfolio, flows, turnover)
    record(settings.root, result.payload)
    return result
