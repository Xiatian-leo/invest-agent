"""风控规则引擎。

全部是确定性判断：触发了什么、建议做什么，由这里说了算，模型只负责解释。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .config import Portfolio, Settings
from .market.metrics import Analysis

OK, INFO, WARN, TRIGGERED = "ok", "info", "warn", "triggered"
LEVEL_LABEL = {OK: "正常", INFO: "提示", WARN: "注意", TRIGGERED: "已触发"}
SEVERITY = {TRIGGERED: 0, WARN: 1, OK: 2, INFO: 3}
RULE_NAMES = {
    "position_band": "仓位区间",
    "offensive_cap": "进攻型上限",
    "defensive_floor": "防御型下限",
    "portfolio_drawdown": "组合回撤阶梯",
    "market_regime": "大盘状态",
    "direction_trailing": "方向回撤线",
    "direction_overheat": "追涨拦截",
    "re_entry": "回补信号",
    "direction_cap": "方向仓位上限",
    "rotation_cooldown": "轮换冷却",
    "otc_fee": "场外基金赎回费",
    "data_freshness": "行情新鲜度",
    "rule_conflict": "规则冲突",
}
MARKET_NAMES = {"CN": "A 股", "HK": "港股", "US": "美股"}
TRIGGER_NAMES = {"ok": "", "review": "复核", "halve": "减半", "exit": "退出"}
TRIGGER_ACTION = {
    "review": "持有，收盘前复核方向逻辑",
    "halve": "建议减半，分 2 批执行",
    # 分批退出：先减一半，给反弹 3 个交易日的自证窗口，直接回应"深踩后卖飞"的担心
    "exit": "先减一半；剩余 3 个交易日内收盘未收回复核线则清仓，收复则保留",
}
TRIGGER_COUNTER = {
    "ok": "—",
    "review": "回撤线是滞后指标；方向逻辑没变的话，回撤本身不是卖出理由",
    "halve": "可能正好卖在反弹前一天，所以分批减；逻辑没变可以只减一半",
    "exit": "先只卖一半、留 3 天窗口，卖飞的代价就从'全仓在最低点'变成'最多回补成本几个点'",
}


@dataclass
class RuleResult:
    rule_id: str
    level: str  # ok / info / warn / triggered
    subject: str
    message: str
    action: str = ""


def _status_label(trigger: str) -> str:
    return "正常" if trigger == "ok" else f"{TRIGGER_NAMES[trigger]}线已触发"


def evaluate(
    settings: Settings,
    portfolio: Portfolio,
    an: Analysis,
    now: datetime | None = None,
) -> list[RuleResult]:
    policy = settings.risk_policy
    view = an.portfolio
    out: list[RuleResult] = []
    now = now or an.now

    # 仓位区间
    low, high = policy.invested_band
    ratio = view.invested_ratio
    if ratio is None:
        out.append(RuleResult("position_band", INFO, "组合", "portfolio.toml 没有填 invested_ratio，无法检查仓位区间"))
    elif ratio > high:
        out.append(RuleResult("position_band", WARN, "组合", f"总仓位 {ratio:.0%}，高于区间上限 {high:.0%}", f"建议降到 {high:.0%} 以内"))
    elif ratio < low:
        out.append(RuleResult("position_band", WARN, "组合", f"总仓位 {ratio:.0%}，低于区间下限 {low:.0%}", f"没有特别理由的话，可分批加到 {low:.0%} 以上"))
    else:
        out.append(RuleResult("position_band", OK, "组合", f"总仓位 {ratio:.0%}，在区间 {low:.0%}–{high:.0%} 内"))

    # 进攻型合计上限
    if view.offensive_weight is None:
        out.append(RuleResult("offensive_cap", INFO, "组合", "持仓明细未录入或占比不全，进攻型占比无法计算"))
    elif view.offensive_weight > policy.offensive_cap + 1e-9:
        out.append(
            RuleResult(
                "offensive_cap", TRIGGERED, "组合",
                f"进攻型方向合计 {view.offensive_weight:.0%}，超过上限 {policy.offensive_cap:.0%}",
                "优先减持进攻型方向",
            )
        )
    else:
        out.append(RuleResult("offensive_cap", OK, "组合", f"进攻型方向合计 {view.offensive_weight:.0%}，未超上限 {policy.offensive_cap:.0%}"))

    # 防御型合计下限：defensive_floor = 0 表示不设要求（2026-12-25 用户定的），整条规则不出现
    if policy.defensive_floor > 0 and view.defensive_weight is not None:
        if view.defensive_weight < policy.defensive_floor - 1e-9:
            out.append(
                RuleResult(
                    "defensive_floor", WARN, "组合",
                    f"防御型持仓合计 {view.defensive_weight:.0%}，低于下限 {policy.defensive_floor:.0%}",
                    f"考虑补到 {policy.defensive_floor:.0%} 以上",
                )
            )
        else:
            out.append(RuleResult("defensive_floor", OK, "组合", f"防御型持仓合计 {view.defensive_weight:.0%}，不低于下限 {policy.defensive_floor:.0%}"))

    # 组合回撤阶梯：从最深的一档开始比，命中的就是最严格的那一档
    steps = sorted(policy.portfolio_drawdown_ladder, key=lambda s: s.drawdown)
    drawdown = view.proxy_dd
    ladder_hit = next((s for s in steps if drawdown is not None and drawdown <= s.drawdown), None)
    if drawdown is None:
        out.append(RuleResult("portfolio_drawdown", INFO, "组合", f"组合回撤无法估算：{view.proxy_dd_note}"))
    elif not steps:
        out.append(RuleResult("portfolio_drawdown", INFO, "组合", "config.toml 里没有配置回撤阶梯"))
    elif ladder_hit is None:
        out.append(
            RuleResult("portfolio_drawdown", OK, "组合", f"估算组合自高点回撤 {drawdown:.1%}，未触及任何一档（最宽一档 {steps[-1].drawdown:.0%}）")
        )
    elif ladder_hit.action == "review":
        out.append(
            RuleResult(
                "portfolio_drawdown", WARN, "组合",
                f"估算组合自高点回撤 {drawdown:.1%}，触及 {ladder_hit.drawdown:.0%} 复核线",
                "复核持仓逻辑，暂不减仓",
            )
        )
    else:
        out.append(
            RuleResult(
                "portfolio_drawdown", TRIGGERED, "组合",
                f"估算组合自高点回撤 {drawdown:.1%}，触及 {ladder_hit.drawdown:.0%} 档",
                f"建议把总仓位降到 {ladder_hit.max_invested:.0%}",
            )
        )
        # 阶梯给的仓位低于区间下限时，两条规则会给出矛盾的建议，要说清楚以哪个为准
        low, _ = policy.invested_band
        if ladder_hit.max_invested < low - 1e-9:
            out.append(
                RuleResult(
                    "rule_conflict", WARN, "组合",
                    f"回撤阶梯建议的总仓位 {ladder_hit.max_invested:.0%} 低于仓位区间下限 {low:.0%}",
                    f"深回撤期间以阶梯为准（先降到 {ladder_hit.max_invested:.0%}）；回撤修复后，仓位区间恢复适用",
                )
            )

    # 大盘状态：同样的涨跌按它区别对待；弱势市对回撤的容忍度更低
    regime = an.regime.regime if an.regime else "中性"
    if an.regime:
        if regime == "弱势":
            out.append(
                RuleResult(
                    "market_regime", WARN, "大盘",
                    f"{regime}：{'、'.join(an.regime.components)}",
                    "整体防守：控制总仓位，减少新增买入，反弹优先用来减仓",
                )
            )
        else:
            out.append(RuleResult("market_regime", OK, "大盘", f"{regime}：{'、'.join(an.regime.components)}"))

    # 单方向回撤线：动作按大盘状态加权
    rules = policy.direction_rules
    review_action = {
        "弱势": "弱市中回撤延续概率高：尽快复核方向逻辑，并准备第一批减仓",
        "中性": "持有，收盘前复核方向逻辑",
        "强势": "强市中回踩常见：倾向持有观察，但要确认方向逻辑未被破坏",
    }[regime]
    halve_action = {
        "弱势": "尽快减半：当日执行第一批，弱市不拖延",
        "中性": "建议减半，分 2 批执行",
        "强势": "减半可放缓：分 2 批，第二批等反弹再出",
    }[regime]
    for state in an.states:
        name = state.direction.name
        review_thr, halve_thr, exit_thr = rules.lines_for(state.direction)
        if state.direction.style == "defensive":
            # 压舱石不做动量止损：回撤线是给风险方向的；防御型按目标仓位再平衡，
            # 否则会出现"黄金 -15% 建议减半"和"防御型下限建议补仓"自相矛盾
            if state.dd60 is not None and state.dd60 <= review_thr:
                out.append(
                    RuleResult(
                        "direction_trailing", INFO, name,
                        f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}；防御型是压舱石，不适用回撤线，按目标仓位再平衡",
                    )
                )
            continue
        if state.dd60 is None:
            out.append(RuleResult("direction_trailing", INFO, name, "历史数据不足，无法计算回撤"))
        elif state.trigger == "ok":
            out.append(
                RuleResult(
                    "direction_trailing", OK, name,
                    f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}，再跌 {state.dist['review']:.1%} 触及复核线",
                )
            )
        elif state.trigger == "review":
            out.append(
                RuleResult(
                    "direction_trailing", WARN, name,
                    f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}，已触及复核线（{review_thr:.0%}）",
                    review_action,
                )
            )
        else:
            threshold = {"halve": halve_thr, "exit": exit_thr}[state.trigger]
            out.append(
                RuleResult(
                    "direction_trailing", TRIGGERED, name,
                    f"自 {rules.trailing_lookback_days} 日高点回撤 {state.dd60:.1%}，已触及{TRIGGER_NAMES[state.trigger]}线（{threshold:.0%}）",
                    halve_action if state.trigger == "halve" else TRIGGER_ACTION["exit"],
                )
            )

    # 追涨拦截：同样的"贴近 60 日高点"，强势市里是动量延续，弱势市里是题材脉冲
    for state in an.states:
        if state.direction.style == "defensive":
            continue  # 压舱石按纪律定投/再平衡，不看动量
        name = state.direction.name
        if state.dd60 is None or state.chg20 is None:
            continue
        if state.dd60 >= rules.near_high and state.chg20 >= rules.hot_20d:
            review_thr = rules.lines_for(state.direction)[0]
            action = {
                "弱势": f"高位区：不追加，等回踩复核线（{review_thr:.0%}）企稳后再评估",
                "中性": "高位区：持有不动，暂不新增买入",
                "强势": "高位区：持有；要加仓须分批（单笔不超过上限），跌破复核线立即停手",
            }[regime]
            out.append(
                RuleResult(
                    "direction_overheat", WARN, name,
                    f"距 60 日高点 {state.dd60:.1%}，20 日已涨 {state.chg20:+.1%}，处于高位区",
                    action,
                )
            )
        else:
            out.append(RuleResult("direction_overheat", OK, name, "未处于高位区"))

    # 回补信号：曾深破退出线、现已收回复核线上方 → 提示可回补第一批
    for state in an.states:
        if state.direction.style == "defensive":
            continue
        name = state.direction.name
        if (
            state.recent_deep_dd is not None
            and state.dd60 is not None
            and state.trigger == "ok"
            and state.recent_deep_dd <= rules.trailing_exit
            and state.dd60 >= rules.trailing_review
        ):
            out.append(
                RuleResult(
                    "re_entry", INFO, name,
                    f"近 15 个交易日最深曾距高点 {state.recent_deep_dd:.1%}（破过退出线），现已收复到 {state.dd60:.1%}",
                    "回补信号：可评估回补第一批，仍需分批、遵守单笔上限",
                )
            )

    # 单方向仓位上限
    for state in an.states:
        cap = state.direction.max_weight
        if state.weight is None or cap is None:
            continue
        if state.weight > cap + 1e-9:
            out.append(RuleResult("direction_cap", WARN, state.direction.name, f"占 {state.weight:.0%}，超过上限 {cap:.0%}", "建议降到上限以内"))
        else:
            out.append(RuleResult("direction_cap", OK, state.direction.name, f"占 {state.weight:.0%}，未超上限 {cap:.0%}"))

    # 轮换冷却
    trades = sorted(portfolio.trades, key=lambda t: t.date)
    cooldown = policy.rotation.min_days_between
    if not trades:
        out.append(RuleResult("rotation_cooldown", INFO, "组合", "没有交易记录，轮换冷却不生效"))
    else:
        days = (now.date() - trades[-1].date).days
        if days < cooldown:
            out.append(RuleResult("rotation_cooldown", INFO, "组合", f"距最近一次交易 {days} 天，还在 {cooldown} 天冷却期内", "冷却期内不建议轮换方向"))
        else:
            out.append(RuleResult("rotation_cooldown", OK, "组合", f"距最近一次交易 {days} 天，已过 {cooldown} 天冷却期"))

    # 场外基金：持有不满 7 天赎回费 1.5%
    entry_exit = policy.entry_exit
    short_days = entry_exit.otc_min_holding_days
    first_buy: dict[str, datetime] = {}
    for trade in trades:
        if trade.side == "buy":
            first_buy.setdefault(trade.ticker, trade.date)
    for holding in portfolio.holdings:
        if holding.type != "otc":
            continue
        label = holding.name or holding.ticker
        bought = holding.purchase_date or first_buy.get(holding.ticker)
        if bought is None:
            out.append(RuleResult("otc_fee", INFO, label, "没有记录买入日期，无法判断是否收短期赎回费"))
            continue
        held = (now.date() - bought).days
        if held < short_days:
            out.append(
                RuleResult(
                    "otc_fee", WARN, label,
                    f"场外基金持有 {held} 天，不满 {short_days} 天，赎回费 1.5%",
                    f"没有更强理由的话，满 {short_days} 天后再赎回；当天 {entry_exit.otc_order_cutoff} 前提交按当日净值成交",
                )
            )
        else:
            out.append(RuleResult("otc_fee", OK, label, f"场外基金已持有 {held} 天，没有短期赎回费"))

    # 行情新鲜度：要么太旧，要么显示交易中但报价已经不动了（半日市、数据延迟）
    stale = [
        f"{MARKET_NAMES[m]}行情停在 {t:%m-%d %H:%M}（约 {(now - t).total_seconds() / 3600:.0f} 小时前）"
        for m, t in an.data_times.items()
        if (now - t).days >= 3 or (an.sessions.get(m) == "交易中" and (now - t).total_seconds() > 3600)
    ]
    if stale:
        out.append(RuleResult("data_freshness", WARN, "行情", "、".join(stale) + "，可能已过期或延迟", "先确认数据，再按建议操作"))
    elif an.data_times:
        # 报每个市场各自的数据年龄；半日市或已收盘的市场数据自然偏旧，不算异常
        ages = "、".join(
            f"{MARKET_NAMES[m]} {(now - t).total_seconds() / 3600:.1f} 小时前（{an.sessions.get(m, '—')}）"
            for m, t in sorted(an.data_times.items())
        )
        out.append(RuleResult("data_freshness", OK, "行情", f"数据年龄：{ages}"))

    return sorted(out, key=lambda r: SEVERITY.get(r.level, 9))
