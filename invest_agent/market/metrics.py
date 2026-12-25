"""指标计算：全部是确定性代码，模型不碰算术。"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import mean, stdev

from ..clock import CN, is_trading_day, now_cn, session_info
from ..config import Direction, Portfolio, Settings, active_directions
from .clean import clean_series, is_cny_etf
from .universe import UNIVERSE, Instrument, market_of
from .yahoo import Series

PROXY = {inst.symbol: inst.proxy for inst in UNIVERSE if inst.proxy}
BENCHMARK = {"CN": "510300.SS", "HK": "^HSI", "US": "^GSPC"}


def sma(values: list[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def ret_n(values: list[float], n: int) -> float | None:
    if len(values) <= n or not values[-1 - n]:
        return None
    return values[-1] / values[-1 - n] - 1


def dd_from_high(values: list[float], n: int | None) -> float | None:
    """当前值相对近 n 根 K 线最高点的回撤；n 为 None 取全部。"""
    if not values:
        return None
    window = values[-n:] if n else values
    high = max(window)
    return values[-1] / high - 1 if high else None


def max_drawdown(levels: list[float]) -> float | None:
    if not levels:
        return None
    peak, worst = levels[0], 0.0
    for level in levels:
        peak = max(peak, level)
        worst = min(worst, level / peak - 1)
    return worst


def ann_vol(values: list[float], n: int = 20) -> float | None:
    if len(values) < n + 1:
        return None
    window = values[-n - 1:]
    returns = [window[i] / window[i - 1] - 1 for i in range(1, len(window))]
    return stdev(returns) * math.sqrt(252)


def trend_state(last: float, ma20: float | None, ma60: float | None) -> str:
    if ma20 is None:
        return "数据不足"
    if ma60 is None:
        return "均线上方" if last >= ma20 else "均线下方"
    if last >= ma20 >= ma60:
        return "多头排列"
    if last < ma20 < ma60:
        return "空头排列"
    return "震荡"


def _average(values) -> float | None:
    items = [v for v in values if v is not None]
    return mean(items) if items else None


def _date(stamp: int) -> date:
    return datetime.fromtimestamp(stamp, CN).date()


def _day_key(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, CN).strftime("%Y-%m-%d")


def consecutive(prev: int, cur: int) -> bool:
    """两根 K 线是否相邻交易日：中间不能夹着别的开市日（认法定节假日，长假后首日也接得上）。"""
    start, end = _date(prev), _date(cur)
    if start >= end:
        return False
    day = start + timedelta(days=1)
    while day < end:
        if is_trading_day(day):
            return False
        day += timedelta(days=1)
    return True


def daily_change(series: Series) -> float | None:
    """当日涨跌：Yahoo 给了非零值就用它；给 0 多半是缺昨日收盘，只在两根 K 线相邻时才自己算。"""
    if series.chg1 is not None and abs(series.chg1) > 1e-9:
        return series.chg1
    if len(series.close) >= 2 and consecutive(series.times[-2], series.times[-1]):
        return series.close[-1] / series.close[-2] - 1
    return None


@dataclass
class Metric:
    symbol: str
    name: str = ""
    market: str = ""
    currency: str | None = None
    price: float | None = None
    chg1: float | None = None
    chg5: float | None = None
    chg20: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    trend: str = "数据不足"
    high60: float | None = None
    dd60: float | None = None
    dd250: float | None = None
    rel20: float | None = None  # 20 日相对基准的超额涨跌
    vol20: float | None = None  # 20 日年化波动
    as_of: datetime | None = None
    hist_source: str = ""  # 趋势指标实际用的序列；与 symbol 不同说明走了 ETF 代理
    bars: int = 0
    macro: bool = False  # 利率、汇率、期货、波动率
    stale: bool = False  # 最新报价明显落后于同市场其他标的
    lag_hours: float = 0.0
    dd60_15d_min: float | None = None  # 近 15 个交易日里最深的"距 60 日高点"回撤


def compute_metric(series: Series, *, hist: Series | None = None, bench: Series | None = None, lookback: int = 60) -> Metric:
    metric = Metric(
        symbol=series.symbol,
        name=series.name,
        market=market_of(series.symbol),
        currency=series.currency,
        bars=len(series.close),
    )
    metric.price = series.price if series.price is not None else (series.close[-1] if series.close else None)
    metric.chg1 = daily_change(series)

    closes = series.close
    if len(closes) < lookback + 5 and hist is not None and len(hist.close) >= lookback + 5:
        closes = hist.close
        metric.hist_source = hist.symbol
    if closes:
        metric.ma20 = sma(closes, 20)
        metric.ma60 = sma(closes, 60)
        metric.chg5 = ret_n(closes, 5)
        metric.chg20 = ret_n(closes, 20)
        metric.dd60 = dd_from_high(closes, lookback)
        metric.dd250 = dd_from_high(closes, 250)
        metric.high60 = max(closes[-lookback:])
        # 近 15 个交易日内经历过的最深回撤：识别"曾破退出线、现已收复"的回补情形
        if len(closes) >= lookback + 1:
            metric.dd60_15d_min = min(
                closes[i] / max(closes[i - lookback:i]) - 1
                for i in range(max(lookback, len(closes) - 15), len(closes))
            )
        metric.vol20 = ann_vol(closes)
        metric.trend = trend_state(closes[-1], metric.ma20, metric.ma60)
    if bench is not None and metric.chg20 is not None:
        bench_chg = ret_n(bench.close, 20)
        if bench_chg is not None:
            metric.rel20 = metric.chg20 - bench_chg

    if series.market_time:
        metric.as_of = datetime.fromtimestamp(series.market_time, CN)
    return metric


@dataclass
class DirectionState:
    direction: Direction
    members: list[Metric] = field(default_factory=list)
    basis: str = ""  # 持仓 / 代理标的
    chg1: float | None = None
    chg5: float | None = None
    chg20: float | None = None
    dd60: float | None = None
    dd250: float | None = None
    trend: str = "数据不足"
    trigger: str = "ok"  # ok / review / halve / exit
    weight: float | None = None
    members_past_exit: int = 0  # 已跌破各自退出线的成员数；方向平均会被强势成员稀释，这个数把弱势暴露出来
    recent_deep_dd: float | None = None  # 成员在近 15 个交易日内经历过的最深回撤（取最深者）
    dist: dict[str, float] = field(default_factory=dict)  # 还要再跌多少才碰到某条触发线；<=0 表示已触发


@dataclass
class PortfolioView:
    invested_ratio: float | None = None
    cash_ratio: float | None = None
    detail_known: bool = False  # 每只持仓的占比是否都算得出来
    weights: dict[str, float] = field(default_factory=dict)  # 方向 id → 占总资产比例
    offensive_weight: float | None = None
    defensive_weight: float | None = None
    unassigned_weight: float | None = None
    proxy_dd: float | None = None  # 估算的组合自高点回撤
    proxy_dd_note: str = ""


# 大盘状态：趋势用代理 ETF 判断（大盘股 + 小盘股各一票），宽度用我们自己的标的池
MARKET_TREND_PROXIES = (("沪深300ETF", "510300.SS"), ("中证1000ETF", "512100.SS"))


@dataclass
class MarketRegime:
    regime: str  # 强势 / 中性 / 弱势
    score: int = 0
    components: list[str] = field(default_factory=list)  # 人类可读的投票明细
    breadth20: float | None = None  # 站在 20 日线上的标的占比

    @property
    def label(self) -> str:
        return self.regime


def compute_regime(metrics: dict[str, Metric]) -> MarketRegime:
    """合成大盘状态。量能（成交额）因数据源不可靠不参与，见 README 的数据限制说明。"""
    score = 0
    components: list[str] = []
    for label, symbol in MARKET_TREND_PROXIES:
        metric = metrics.get(symbol)
        if not metric or metric.trend not in ("多头排列", "空头排列"):
            continue
        score += 1 if metric.trend == "多头排列" else -1
        components.append(f"{label} {metric.trend}")
    cn = [m for m in metrics.values() if m.market == "CN" and not m.macro and m.ma20 is not None and m.price is not None]
    breadth = None
    if cn:
        breadth = sum(1 for m in cn if m.price >= m.ma20) / len(cn)
        if breadth >= 0.6:
            score += 1
        elif breadth <= 0.4:
            score -= 1
        components.append(f"{breadth:.0%} 的标的价格在 20 日线上方")
    regime = "强势" if score >= 2 else "弱势" if score <= -2 else "中性"
    return MarketRegime(regime=regime, score=score, components=components, breadth20=breadth)


@dataclass
class Analysis:
    now: datetime
    metrics: dict[str, Metric]
    states: list[DirectionState]
    portfolio: PortfolioView
    sessions: dict[str, str]
    data_as_of: dict[str, str]  # 市场 → 最新数据时间
    data_times: dict[str, datetime]
    regime: MarketRegime | None = None  # 大盘状态：同样的涨跌按它区别对待
    notes: list[str] = field(default_factory=list)


def holding_weights(portfolio: Portfolio, metrics: dict[str, Metric]) -> dict[str, float | None]:
    """每只持仓占总资产的比例：优先用填写的 weight，否则按 市值 × 汇率 / 总资产 算。"""
    usd_rates = {"USD": 1.0}
    for symbol, code in (("CNY=X", "CNY"), ("HKD=X", "HKD")):
        if symbol in metrics and metrics[symbol].price:
            usd_rates[code] = metrics[symbol].price
    base = portfolio.account.base_currency

    def to_base(currency: str | None) -> float | None:
        if not currency or currency == base:
            return 1.0
        if currency in usd_rates and base in usd_rates:
            return usd_rates[base] / usd_rates[currency]
        return None

    total = portfolio.account.total_equity
    weights: dict[str, float | None] = {}
    for holding in portfolio.holdings:
        if holding.weight is not None:
            weights[holding.ticker] = holding.weight
            continue
        metric = metrics.get(holding.ticker)
        rate = to_base(metric.currency) if metric else None
        if metric and metric.price and holding.shares and total and rate:
            weights[holding.ticker] = holding.shares * metric.price * rate / total
        else:
            weights[holding.ticker] = None
    return weights


def _direction_states(
    settings: Settings,
    portfolio: Portfolio,
    metrics: dict[str, Metric],
    weights: dict[str, float | None],
) -> list[DirectionState]:
    rules = settings.risk_policy.direction_rules
    thresholds = (
        ("exit", rules.trailing_exit),
        ("halve", rules.trailing_halve),
        ("review", rules.trailing_review),
    )
    states: list[DirectionState] = []
    for direction in active_directions(settings, portfolio):
        held = [h for h in portfolio.holdings if h.direction == direction.id and h.ticker in metrics]
        if held:
            members, basis = [metrics[h.ticker] for h in held], "持仓"
        else:
            markets = [m for m in settings.profile.markets if m in direction.proxies] or list(direction.proxies)
            members = [metrics[s] for m in markets for s in direction.proxies.get(m, []) if s in metrics]
            basis = "代理标的"
        if not members:
            continue
        state = DirectionState(direction=direction, members=members, basis=basis)
        # 当日涨跌只用数据是最新的成员；数据滞后一天的那个当日涨跌说的不是今天
        fresh = [m for m in members if not m.stale] or members
        state.chg1 = _average(m.chg1 for m in fresh)
        state.chg5 = _average(m.chg5 for m in members)
        state.chg20 = _average(m.chg20 for m in members)
        state.dd60 = _average(m.dd60 for m in members)
        state.dd250 = _average(m.dd250 for m in members)
        state.trend = Counter(m.trend for m in members).most_common(1)[0][0]
        if held and all(weights.get(h.ticker) is not None for h in held):
            state.weight = sum(weights[h.ticker] for h in held)
        state.trigger = next((key for key, thr in thresholds if state.dd60 is not None and state.dd60 <= thr), "ok")
        state.members_past_exit = sum(
            1 for m in members if m.high60 and m.price and m.price <= m.high60 * (1 + rules.trailing_exit)
        )
        deep = [m.dd60_15d_min for m in members if m.dd60_15d_min is not None]
        state.recent_deep_dd = min(deep) if deep else None
        if state.dd60 is not None:
            state.dist = {key: 1 - (1 + thr) / (1 + state.dd60) for key, thr in thresholds}
        states.append(state)
    return states


def portfolio_drawdown_est(
    series_by_direction: dict[str, list[Series]],
    weights: dict[str, float] | None,
    invested_ratio: float | None,
) -> tuple[float | None, str]:
    """用各方向成员的历史收盘拼一条"组合走势"，算自高点的最大回撤。

    权重未知时按方向等权，并用总仓位折算。这是估算值，没有计入手续费和调仓。
    """
    items: list[tuple[float, dict[str, float]]] = []
    count = max(1, len(series_by_direction))
    for direction_id, members in series_by_direction.items():
        if not members:
            continue
        share = weights.get(direction_id, 0.0) / len(members) if weights is not None else 1.0 / count / len(members)
        items.extend((share, {_day_key(t): c for t, c in zip(s.times, s.close)}) for s in members)
    if not items:
        return None, "没有可用的历史数据"
    common = set(items[0][1])
    for _, curve in items[1:]:
        common &= set(curve)
    days = sorted(common)
    if len(days) < 2:
        return None, "各方向的共同交易日太少"

    base_day = days[-1]
    # 持仓权重本身已经是占总资产的比例，只有等权估算时才需要再乘总仓位
    scale = 1.0 if weights is not None else (invested_ratio if invested_ratio is not None else 1.0)

    def level(points) -> float:
        return 1.0 + scale * sum(share * (curve[day] / curve[base_day] - 1.0) for share, curve, day in points)

    levels = [level([(share, curve, day) for share, curve in items]) for day in days]
    levels.append(level([(share, curve, max(curve)) for share, curve in items]))  # 最新一根，各市场日期可能不同
    basis = "当前持仓权重" if weights is not None else "各方向等权"
    return max_drawdown(levels), f"按{basis}持有各方向代理标的估算（仓位 {scale:.0%}）"


def _is_macro(symbol: str, instruments: dict[str, Instrument]) -> bool:
    inst = instruments.get(symbol)
    return bool(inst and inst.group == "macro")


def analyze(
    settings: Settings,
    portfolio: Portfolio,
    snapshot,
    now: datetime | None = None,
    instruments: dict[str, Instrument] | None = None,
) -> Analysis:
    now = now or now_cn()
    instruments = instruments or {}
    lookback = settings.risk_policy.direction_rules.trailing_lookback_days
    notes: list[str] = []
    # 别名只用于显示（报告/对话用简称）；内部一切以 ticker 为唯一键，别名不参与任何匹配
    alias_of = {h.ticker: h.alias for h in portfolio.holdings if h.alias}

    # 清洗：A 股基金按拆分复权并剔除孤立异常报价；利率、汇率、期货不动
    series: dict[str, Series] = {}
    for symbol, raw in snapshot.series.items():
        if _is_macro(symbol, instruments):
            series[symbol] = raw
            continue
        cleaned, spikes, splits = clean_series(raw, adjust=is_cny_etf(symbol))
        series[symbol] = cleaned
        shown = alias_of.get(symbol) or raw.name or symbol
        if spikes:
            notes.append(f"{shown} 剔除了 {len(spikes)} 根孤立的异常报价")
        if splits:
            days = "、".join(datetime.fromtimestamp(raw.times[i], CN).strftime("%m-%d") for i in splits)
            notes.append(f"{shown} 按份额拆分做了复权（{days}）")

    # 各市场最新的报价时间，只看股票类标的（期货和汇率几乎全天交易，会污染）
    latest: dict[str, datetime] = {}
    for symbol, s in series.items():
        if _is_macro(symbol, instruments) or not s.market_time:
            continue
        market = market_of(symbol)
        stamp = datetime.fromtimestamp(s.market_time, CN)
        latest[market] = max(latest.get(market, stamp), stamp)

    metrics: dict[str, Metric] = {}
    for symbol, s in series.items():
        market = market_of(symbol)
        proxy = PROXY.get(symbol)
        hist = series.get(proxy) if proxy and len(s.close) < lookback + 5 else None
        metric = compute_metric(s, hist=hist, bench=series.get(BENCHMARK[market]), lookback=lookback)
        metric.macro = _is_macro(symbol, instruments)
        inst = instruments.get(symbol)
        is_fund_nav = bool(inst and inst.group == "holding" and len(symbol) == 6)  # 场外基金净值序列
        if metric.as_of and not metric.macro and market in latest:
            # 看报价时间而不是最后一根日线：Yahoo 常缺当天那根日线，但报价是新的
            metric.lag_hours = (latest[market] - metric.as_of).total_seconds() / 3600
            # 场外基金净值 T+1 确认（QDII 再晚一天），滞后 2 天以内都算正常
            metric.stale = metric.lag_hours > (48 if is_fund_nav else 12)
        metrics[symbol] = metric
    # 持仓有别名就用别名当显示名（ticker 仍是键）：成员表、备注、瞭望员上下文都读 metric.name
    for symbol, alias in alias_of.items():
        if symbol in metrics:
            metrics[symbol].name = alias

    weights = holding_weights(portfolio, metrics)
    states = _direction_states(settings, portfolio, metrics, weights)
    view = PortfolioView(invested_ratio=portfolio.account.invested_ratio)
    if view.invested_ratio is not None:
        view.cash_ratio = max(0.0, 1.0 - view.invested_ratio)
    if portfolio.holdings:
        known = [h for h in portfolio.holdings if weights.get(h.ticker) is not None]
        view.detail_known = len(known) == len(portfolio.holdings)
        for holding in known:
            key = holding.direction if settings.direction(holding.direction) else "unassigned"
            view.weights[key] = view.weights.get(key, 0.0) + weights[holding.ticker]
        if view.detail_known:
            view.unassigned_weight = view.weights.get("unassigned", 0.0)
            for direction_id, weight in view.weights.items():
                direction = settings.direction(direction_id)
                if direction and direction.style == "offensive":
                    view.offensive_weight = (view.offensive_weight or 0.0) + weight
                elif direction:
                    view.defensive_weight = (view.defensive_weight or 0.0) + weight
    by_direction = {s.direction.id: [series[m.symbol] for m in s.members if m.symbol in series] for s in states}
    view.proxy_dd, view.proxy_dd_note = portfolio_drawdown_est(
        by_direction, view.weights if view.detail_known else None, view.invested_ratio
    )

    sessions = {market: session_info(market, now)[0] for market in BENCHMARK}
    data_times: dict[str, datetime] = {}
    for metric in metrics.values():
        if metric.as_of and not metric.macro:
            market = metric.market if metric.market in BENCHMARK else "US"
            data_times[market] = max(data_times.get(market, metric.as_of), metric.as_of)
    data_as_of = {market: t.strftime("%m-%d %H:%M") for market, t in data_times.items()}

    missing = [d.name for d in active_directions(settings, portfolio) if d.id not in {s.direction.id for s in states}]
    if missing:
        notes.append(f"这些方向本次没有取到可用的行情数据，无法分析：{'、'.join(missing)}")
    # 持仓驱动：零持仓的方向不再进日常分析，只在这里点名，防止误以为数据丢了
    if portfolio.holdings:
        held_ids = {h.direction for h in portfolio.holdings if h.direction}
        parked = [d for d in settings.directions if d.id not in held_ids and d.status != "inactive"]
        if parked:
            names = "、".join(d.name for d in parked)
            notes.append(f"零持仓方向未纳入日常分析（买入后自动恢复）：{names}")
        unknown = sorted({h.direction for h in portfolio.holdings if h.direction and not settings.direction(h.direction)})
        if unknown:
            notes.append(f"持仓指向 config.toml 里没有定义的方向：{'、'.join(unknown)}；这部分仓位不计入任何方向的占比")
        # 有持仓却退回代理标的：多半是净值接口当天没取到
        for state in states:
            if state.basis == "代理标的" and state.direction.id in held_ids:
                notes.append(f"{state.direction.name} 的持仓净值没有取到，本方向回退用代理标的估算")
    # 防御型破线只说明、不给动作（压舱石不做动量止损，见 rules.py）
    for state in states:
        if state.direction.style == "defensive" and state.trigger != "ok" and state.dd60 is not None:
            label = {"review": "复核", "halve": "减半", "exit": "退出"}[state.trigger]
            notes.append(
                f"{state.direction.name} 自 {lookback} 日高点回撤 {state.dd60:.1%}，破了{label}线；"
                "防御型是压舱石，不适用回撤线（按目标仓位再平衡），所以没有减仓建议"
            )
    lagging = sorted({m.name for m in metrics.values() if m.stale and not m.macro})
    if lagging:
        notes.append(f"这些标的的最新 K 线落后于同市场其他标的，当日涨跌不计入方向平均：{'、'.join(lagging)}")
    if getattr(snapshot, "errors", None):
        notes.append(f"{len(snapshot.errors)} 个标的取数失败：{', '.join(sorted(snapshot.errors))}")
    return Analysis(
        now=now,
        metrics=metrics,
        states=states,
        portfolio=view,
        sessions=sessions,
        data_as_of=data_as_of,
        data_times=data_times,
        regime=compute_regime(metrics),
        notes=notes,
    )
