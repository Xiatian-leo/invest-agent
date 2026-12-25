"""大盘状态、追涨拦截、回补信号、分批退出。"""
from dataclasses import replace

from invest_agent.market.metrics import analyze
from invest_agent.market.snapshot import collect_instruments
from invest_agent.market.universe import market_of
from invest_agent.rules import INFO, OK, TRIGGERED, WARN, evaluate
from tests.conftest import NOW, _weekday_times, fake_snapshot, make_series
from datetime import date


def _run_analysis(settings, portfolio, snapshot):
    return analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))


def _index(rules):
    return {(r.rule_id, r.subject): r for r in rules}


def test_regime_computed_and_reasonable(analysis):
    assert analysis.regime is not None
    assert analysis.regime.regime in ("强势", "中性", "弱势")
    assert analysis.regime.components


def test_all_cn_falling_gives_weak_regime(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    for symbol, series in list(snapshot.series.items()):
        if market_of(symbol) == "CN":
            snapshot.series[symbol] = make_series(symbol, falling=True)
    an = _run_analysis(settings, portfolio, snapshot)
    assert an.regime.regime == "弱势"
    rules = _index(evaluate(settings, portfolio, an, NOW))
    assert rules["market_regime", "大盘"].level == WARN
    assert "整体防守" in rules["market_regime", "大盘"].action
    # 弱势市里，触发线的动作措辞都带紧迫感
    assert "尽快" in rules["direction_trailing", "人形机器人"].action


def _spiked(symbol: str, pct: float = 0.25):
    """先横盘、最后 20 根直线拉起的序列：高位区的典型形态。方向指标是成员平均，测试里把成员都拉起。"""
    closes = [10.0] * 280 + [10.0 * (1 + pct * (i + 1) / 20) for i in range(20)]
    return replace(make_series(symbol), close=closes, price=closes[-1], chg1=0.02)


ROBOT_MEMBERS = ("562500.SS", "159770.SZ", "9880.HK", "BOTZ")


def test_overheat_rule_fires_near_high(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    for symbol in ROBOT_MEMBERS:
        snapshot.series[symbol] = _spiked(symbol)
    an = _run_analysis(settings, portfolio, snapshot)
    assert an.regime.regime == "中性"
    rules = _index(evaluate(settings, portfolio, an, NOW))
    rule = rules["direction_overheat", "人形机器人"]
    assert rule.level == WARN and "高位区" in rule.message
    assert "不新增买入" in rule.action  # 中性市：持有不动，不新增
    assert rules["direction_overheat", "半导体"].level == OK  # 深回撤方向不误报


def test_overheat_stricter_in_weak_regime(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    for symbol, series in list(snapshot.series.items()):
        if market_of(symbol) == "CN":
            snapshot.series[symbol] = make_series(symbol, falling=True)
    for symbol in ROBOT_MEMBERS:  # 弱势市里该方向仍独立冲高：题材脉冲，拦截更严
        snapshot.series[symbol] = _spiked(symbol)
    an = _run_analysis(settings, portfolio, snapshot)
    assert an.regime.regime == "弱势"
    rules = _index(evaluate(settings, portfolio, an, NOW))
    assert "不追加" in rules["direction_overheat", "人形机器人"].action


def _recovered(symbol="562500.SS"):
    """逐日缓跌 28% 后收复到距高点 -5%：曾破退出线、现已收复的回补情形。

    必须缓跌：单日 -28% 会被清洗逻辑判成份额拆分（这正是它的职责）。
    低点要落在最后 15 根内，recent_deep_dd 的观察窗只看最近 15 个交易日。
    """
    flat = [10.0] * 260
    fall = [10.0 * (0.72 ** ((i + 1) / 10)) for i in range(10)]
    rise = [7.2 + (9.5 - 7.2) * (i + 1) / 14 for i in range(14)]
    closes = flat + fall + rise
    return replace(make_series(symbol), close=closes, price=closes[-1], chg1=0.01)


def test_reentry_signal_after_recovery(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    snapshot.series["562500.SS"] = _recovered()
    an = _run_analysis(settings, portfolio, snapshot)
    state = next(s for s in an.states if s.direction.id == "humanoid_robotics")
    assert state.recent_deep_dd <= -0.20 and state.dd60 >= -0.10 and state.trigger == "ok"
    rules = _index(evaluate(settings, portfolio, an, NOW))
    rule = rules["re_entry", "人形机器人"]
    assert rule.level == INFO and "破过退出线" in rule.message and "回补第一批" in rule.action


def test_exit_action_is_staged(analysis, settings, portfolio):
    rules = _index(evaluate(settings, portfolio, analysis, NOW))
    rule = rules["direction_trailing", "半导体"]
    assert rule.level == TRIGGERED
    assert "先减一半" in rule.action and "3 个交易日" in rule.action
