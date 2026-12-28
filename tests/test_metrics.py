from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from invest_agent.clock import CN, session_info
from invest_agent.market.clean import clean_series, is_cny_etf
from invest_agent.market.metrics import (
    PROXY,
    analyze,
    ann_vol,
    compute_metric,
    daily_change,
    dd_from_high,
    max_drawdown,
    portfolio_drawdown_est,
    ret_n,
    sma,
    trend_state,
)
from invest_agent.market.snapshot import collect_instruments
from invest_agent.market.universe import market_of
from invest_agent.market.yahoo import Series
from tests.conftest import FALLING, NOW, _weekday_times, fake_snapshot, make_series


def test_basic_indicators():
    assert sma([1, 2, 3, 4], 2) == 3.5
    assert sma([1], 2) is None
    assert ret_n([100, 110, 121], 1) == pytest.approx(0.1)
    assert dd_from_high([100, 120, 90], None) == pytest.approx(-0.25)
    assert dd_from_high([100, 120, 90], 1) == pytest.approx(0.0)
    assert max_drawdown([1, 1.2, 0.9, 1.1]) == pytest.approx(-0.25)
    assert trend_state(130, 120, 110) == "多头排列"
    assert trend_state(100, 110, 120) == "空头排列"
    assert trend_state(115, 120, 110) == "震荡"
    assert trend_state(105, 100, None) == "均线上方"
    assert ann_vol([100] * 30) == 0.0


def test_index_without_history_uses_proxy_etf():
    index = make_series("000300.SS", bars=1)
    metric = compute_metric(index, hist=make_series("510300.SS"), lookback=60)
    assert PROXY["000300.SS"] == "510300.SS"
    assert metric.bars == 1
    assert metric.hist_source == "510300.SS"
    assert metric.ma60 is not None and metric.dd60 is not None


def test_falling_series_triggers_exit_line():
    metric = compute_metric(make_series("512480.SS", falling=True), lookback=60)
    assert metric.dd60 < -0.25


def test_daily_change_fallback_needs_adjacent_bars():
    times = _weekday_times(3, date(2026, 12, 24))  # 12-22、12-23、12-24
    assert daily_change(Series(symbol="X", times=times, close=[1.0, 1.1, 1.21], chg1=0.05)) == pytest.approx(0.05)
    assert daily_change(Series(symbol="X", times=times, close=[1.0, 1.1, 1.21], chg1=0.0)) == pytest.approx(0.1)
    # Yahoo 给 0 且中间缺了一天：不能拿两天前的收盘当昨日收盘
    assert daily_change(Series(symbol="X", times=[times[0], times[2]], close=[1.0, 1.21], chg1=0.0)) is None


def test_clean_series_removes_spikes_and_adjusts_splits():
    assert is_cny_etf("512480.SS") and is_cny_etf("159995.SZ") and not is_cny_etf("NVDA")
    # 下标 2 是孤立的错误报价；下标 5 起价格减半是 1:2 拆分，之前的 K 线要按同样比例缩到新价位
    closes = [2.0, 2.2, 4.8, 2.0, 2.1, 1.05, 1.0, 1.1]
    series = Series(symbol="510000.SS", times=_weekday_times(8, date(2026, 12, 24)), close=closes)
    cleaned, spikes, splits = clean_series(series, adjust=True)
    assert spikes == [2] and splits == [5]
    assert cleaned.close == pytest.approx([1.0, 1.1, 1.0, 1.05, 1.05, 1.0, 1.1])
    assert len(cleaned.times) == 7 and series.close == closes  # 原序列不被改动
    # 不复权时只剔除异常报价
    _, spikes, splits = clean_series(series, adjust=False)
    assert spikes == [2] and splits == []
    assert market_of("^HSI") == "HK" and market_of("CNY=X") == "US" and market_of("159995.SZ") == "CN"


def test_portfolio_drawdown_scales_by_invested_ratio():
    falling = make_series("512480.SS", falling=True)
    flat = make_series("562500.SS")
    full, _ = portfolio_drawdown_est({"a": [falling], "b": [flat]}, None, 1.0)
    eighty, note = portfolio_drawdown_est({"a": [falling], "b": [flat]}, None, 0.8)
    assert full < -0.1
    assert eighty == pytest.approx(0.8 * full, abs=0.01)
    assert "等权" in note


def test_analysis_states_and_sessions(analysis):
    states = {s.direction.id: s for s in analysis.states}
    # 没录持仓 → 按 tracked（active + watchlist）的代理标的分析；defensive_funds 没有代理数据不出现
    # 2026-12-25 二次拆分后：先进制造（有代理标的）单独成桶；电力无代理、无持仓，不进 states
    assert set(states) == {"semiconductor", "humanoid_robotics", "a_share_compute", "adv_manufacturing", "overseas_tech"}
    assert states["semiconductor"].trigger == "exit"
    assert states["humanoid_robotics"].trigger == "ok"
    assert all(s.basis == "代理标的" for s in states.values())
    # dist：还要再跌多少才碰到触发线，已触发的是负数（机器人配了高波动档覆盖，从自身线推导期望值）
    robot = states["humanoid_robotics"]
    review_thr = (robot.direction.trailing or [-0.10])[0]
    assert robot.dist["review"] > 0 and robot.dist["review"] == pytest.approx(1 - (1 + review_thr) / (1 + robot.dd60))
    assert states["semiconductor"].dist["halve"] < 0
    assert analysis.sessions["CN"] == "交易中"
    assert analysis.sessions["HK"] == "已收盘"  # 12-24 港股半日市
    assert analysis.portfolio.invested_ratio == 0.8 and not analysis.portfolio.detail_known
    assert analysis.portfolio.offensive_weight is None


def test_stale_member_is_flagged_and_left_out_of_todays_average(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    # 报价停在 30 小时前 → 确实滞后
    snapshot.series["BOTZ"] = replace(make_series("BOTZ"), market_time=int((NOW - timedelta(hours=30)).timestamp()))
    # 只是缺了当天那根日线、报价是新的 → 不算滞后（Yahoo 对美股 ETF 经常这样）
    meta = make_series("META")
    snapshot.series["META"] = replace(meta, times=meta.times[:-1], close=meta.close[:-1])
    an = analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))
    assert an.metrics["BOTZ"].stale and an.metrics["BOTZ"].lag_hours > 12
    assert not an.metrics["META"].stale and not an.metrics["QQQ"].stale
    state = next(s for s in an.states if s.direction.id == "humanoid_robotics")
    others = [an.metrics[s].chg1 for s in ("562500.SS", "159770.SZ", "9880.HK")]
    assert state.chg1 == pytest.approx(sum(others) / 3)
    assert any("BOTZ" in note and "落后" in note for note in an.notes)


def test_every_direction_proxy_is_collected(settings, portfolio):
    symbols = set(collect_instruments(settings, portfolio))
    for symbol in FALLING | {"562500.SS", "BOTZ", "9880.HK", "QQQ", "515880.SS", "512720.SS"}:
        assert symbol in symbols


def test_holdings_drive_analysis_and_zero_holding_is_silent(settings, portfolio):
    """录了持仓就只分析有持仓的方向；零持仓的方向静音成一条备注，不再用代理标的空转。"""
    from invest_agent.config import Holding

    portfolio.holdings = [Holding(ticker="512480.SS", name="半导体ETF", direction="semiconductor", type="etf", weight=0.42)]
    an = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    assert {s.direction.id for s in an.states} == {"semiconductor"}
    assert an.states[0].basis == "持仓"
    assert any("零持仓" in note and "人形机器人" in note for note in an.notes)
    # 零持仓的方向连代理标的都不再取数
    assert "159770.SZ" not in {s for s in an.metrics}


def test_buying_a_watchlist_direction_activates_it(settings, portfolio):
    """watchlist 方向录了持仓就自动纳入分析（买入即激活，不用回 config.toml 改 status）。"""
    from invest_agent.config import Holding

    portfolio.holdings = [Holding(ticker="562500.SS", name="机器人ETF", direction="humanoid_robotics", type="etf", weight=0.2)]
    an = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    assert {s.direction.id for s in an.states} == {"humanoid_robotics"}
    assert an.states[0].basis == "持仓" and an.states[0].weight == pytest.approx(0.2)
    parked_note = next(note for note in an.notes if "零持仓" in note)
    assert "人形机器人" not in parked_note  # 已持有的方向不进零持仓名单


def test_holding_with_unknown_direction_is_flagged(settings, portfolio):
    """持仓指向 config.toml 没定义的方向：不进分析、明确提示，仓位计入未归类。"""
    from invest_agent.config import Holding

    portfolio.holdings = [Holding(ticker="512480.SS", name="半导体ETF", direction="创新药", type="etf", weight=0.3)]
    an = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    assert an.states == []
    assert any("没有定义的方向" in note and "创新药" in note for note in an.notes)
    assert an.portfolio.weights.get("unassigned") == pytest.approx(0.3)


def test_session_info_boundaries():
    assert session_info("CN", datetime(2026, 12, 24, 9, 0, tzinfo=CN)) == ("未开盘", None)
    assert session_info("CN", datetime(2026, 12, 24, 10, 0, tzinfo=CN)) == ("交易中", pytest.approx(0.125))
    assert session_info("CN", datetime(2026, 12, 24, 12, 0, tzinfo=CN))[0] == "午间休市"
    assert session_info("CN", datetime(2026, 12, 24, 14, 30, tzinfo=CN)) == ("交易中", pytest.approx(0.875))
    assert session_info("CN", datetime(2026, 12, 24, 15, 0, tzinfo=CN))[0] == "已收盘"
    assert session_info("CN", datetime(2026, 12, 26, 10, 0, tzinfo=CN)) == ("休市", None)
    assert session_info("HK", datetime(2026, 12, 24, 11, 0, tzinfo=CN))[0] == "交易中"
    assert session_info("HK", datetime(2026, 12, 24, 14, 0, tzinfo=CN)) == ("已收盘", None)  # 平安夜半日市
    assert session_info("HK", datetime(2026, 12, 23, 14, 0, tzinfo=CN))[0] == "交易中"


def test_alias_is_display_only(settings):
    """别名只改显示名：报告用简称，但 metrics 的键仍是 ticker（内部流通以代码为准）。"""
    from invest_agent.config import Account, Holding, Portfolio
    from invest_agent.market.snapshot import collect_instruments

    portfolio = Portfolio(account=Account(invested_ratio=0.8), holdings=[
        Holding(ticker="110022", name="易方达消费行业", alias="消费", direction="semiconductor", type="otc"),
    ])
    an = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    assert "110022" in an.metrics and an.metrics["110022"].name == "消费"
    assert an.metrics["110022"].symbol == "110022"
