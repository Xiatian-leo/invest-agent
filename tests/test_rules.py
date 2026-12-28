from datetime import date

import pytest

from invest_agent.config import Account, Holding, Portfolio, Trade
from invest_agent.market.metrics import analyze
from invest_agent.market.snapshot import collect_instruments
from invest_agent.rules import INFO, OK, TRIGGERED, WARN, evaluate
from tests.conftest import NOW, fake_snapshot, make_series


def _index(rules):
    return {(r.rule_id, r.subject): r for r in rules}


def test_rules_without_holdings(analysis, settings, portfolio):
    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    assert rules["position_band", "组合"].level == OK  # 80% 在 50%–90% 内
    assert rules["offensive_cap", "组合"].level == INFO  # 没录持仓，算不出来
    assert rules["direction_trailing", "半导体"].level == TRIGGERED
    assert "退出线" in rules["direction_trailing", "半导体"].message
    assert rules["direction_trailing", "人形机器人"].level == OK
    assert rules["rotation_cooldown", "组合"].level == INFO
    # 等权估算下只有半导体下跌（占四分之一权重）：估算组合自高点回撤约 -10%，落在 -8% 复核档
    assert rules["portfolio_drawdown", "组合"].level == WARN
    assert "-8%" in rules["portfolio_drawdown", "组合"].message and "复核" in rules["portfolio_drawdown", "组合"].action
    assert rules["data_freshness", "行情"].level == OK


def test_direction_trailing_override_changes_trigger(settings, portfolio):
    """高波动方向把线放宽到 [-0.20, -0.30, -0.40] 后，同样的深跌从退出线降为减半线——分档真的生效。"""
    directions = [
        d.model_copy(update={"trailing": [-0.20, -0.30, -0.40]}) if d.id == "semiconductor" else d
        for d in settings.directions
    ]
    widened = settings.model_copy(update={"directions": directions})
    analysis = analyze(widened, portfolio, fake_snapshot(widened, portfolio), NOW, collect_instruments(widened, portfolio))
    rule = _index(evaluate(widened, portfolio, analysis, NOW))["direction_trailing", "半导体"]
    assert rule.level == TRIGGERED and "减半线（-30%）" in rule.message


def test_ladder_middle_step(settings, portfolio):
    """半导体和 A 股算力制造里各有一些成员下跌（等权合计约一半权重）：落在 -12% 档。"""
    snapshot = fake_snapshot(settings, portfolio)
    for symbol in ("515880.SS", "512720.SS"):  # A 股算力制造的两个成员跟着半导体一起跌
        snapshot.series[symbol] = make_series(symbol, falling=True)
    analysis = analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))
    rule = _index(evaluate(settings, portfolio, analysis, NOW))["portfolio_drawdown", "组合"]
    assert rule.level == TRIGGERED
    assert "-12%" in rule.message and "60%" in rule.action


def test_deepest_ladder_step_wins(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    for symbol in ("562500.SS", "159770.SZ", "9880.HK", "BOTZ", "515880.SS", "512720.SS", "QQQ"):
        snapshot.series[symbol] = make_series(symbol, falling=True)
    analysis = analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))
    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    rule = rules["portfolio_drawdown", "组合"]
    assert rule.level == TRIGGERED  # 四个方向都深跌，命中最深的 -18% 档，而不是 -8% 的复核档
    assert "-18%" in rule.message and "40%" in rule.action
    # 阶梯建议 40% 低于仓位区间下限 50%：要明确指出冲突和以哪条为准
    conflict = rules["rule_conflict", "组合"]
    assert conflict.level == WARN and "低于仓位区间下限 50%" in conflict.message


def test_position_outside_band(settings, portfolio):
    portfolio.account.invested_ratio = 0.95
    analysis = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    rule = _index(evaluate(settings, portfolio, analysis, NOW))["position_band", "组合"]
    assert rule.level == WARN and "90%" in rule.action


def test_rules_with_holdings(settings):
    portfolio = Portfolio(
        account=Account(invested_ratio=0.82, base_currency="CNY"),
        holdings=[
            Holding(ticker="512480.SS", name="半导体ETF", direction="semiconductor", type="otc", weight=0.42, purchase_date=date(2026, 12, 20)),
            Holding(ticker="562500.SS", name="机器人ETF", direction="humanoid_robotics", type="etf", weight=0.30),
            Holding(ticker="511260.SS", name="十年国债ETF", direction="defensive_funds", type="otc", weight=0.10),
        ],
    )
    analysis = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    view = analysis.portfolio
    assert view.detail_known
    assert view.offensive_weight == pytest.approx(0.72)
    assert view.defensive_weight == pytest.approx(0.10)
    # 有持仓的方向改用持仓本身算，不再用代理；零持仓的方向（A 股算力制造等）静音
    states = {s.direction.id: s for s in analysis.states}
    assert set(states) == {"semiconductor", "humanoid_robotics", "defensive_funds"}
    assert states["semiconductor"].basis == "持仓" and [m.symbol for m in states["semiconductor"].members] == ["512480.SS"]
    assert states["humanoid_robotics"].weight == pytest.approx(0.30)

    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    assert rules["offensive_cap", "组合"].level == TRIGGERED  # 72% > 60%
    # 2026-12-25 用户定的：防御型不作要求（defensive_floor = 0），整条规则不出现
    assert ("defensive_floor", "组合") not in rules
    settings.risk_policy.defensive_floor = 0.15  # 想设下限时规则恢复工作
    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    assert rules["defensive_floor", "组合"].level == WARN and "补到" in rules["defensive_floor", "组合"].action
    assert rules["direction_cap", "半导体"].level == WARN  # 42% > 30%
    assert rules["otc_fee", "半导体ETF"].level == WARN  # 场外，持有 4 天
    assert rules["otc_fee", "十年国债ETF"].level == INFO  # 没填买入日期
    assert rules["direction_trailing", "半导体"].level == TRIGGERED


def test_otc_fee_uses_first_trade_when_purchase_date_missing(settings, portfolio):
    portfolio.holdings = [Holding(ticker="511260.SS", name="十年国债ETF", direction="defensive_funds", type="otc", weight=0.1)]
    portfolio.trades = [Trade(date=date(2026, 12, 22), ticker="511260.SS", side="buy", shares=100, price=1.0)]
    analysis = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    assert rules["otc_fee", "十年国债ETF"].level == WARN
    assert rules["rotation_cooldown", "组合"].level == INFO  # 2 天前交易过，还在冷却期


def test_defensive_direction_is_exempt_from_momentum_rules(settings, portfolio):
    """压舱石不做动量止损：破线只提示（INFO），不给减仓动作，否则会和防御型下限自相矛盾。"""
    portfolio.holdings = [Holding(ticker="511260.SS", name="十年国债ETF", direction="defensive_funds", type="otc", weight=0.1)]
    snapshot = fake_snapshot(settings, portfolio)
    snapshot.series["511260.SS"] = make_series("511260.SS", falling=True)  # 深跌破退出线
    analysis = analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))
    assert analysis.states[0].trigger == "exit"  # 状态照实计算……

    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    rule = rules["direction_trailing", "保守型基金"]
    assert rule.level == INFO and "压舱石" in rule.message and not rule.action
    assert ("direction_overheat", "保守型基金") not in rules  # 高位区拦截同样豁免
    assert any("没有减仓建议" in note for note in analysis.notes)

    from invest_agent.workflows import template_advice

    advice = template_advice(analysis, settings)  # ……但动作只给进攻型方向
    assert all(a.target != "保守型基金" for a in advice.actions)
    assert advice.headline == "没有方向触发回撤线，建议持有"
