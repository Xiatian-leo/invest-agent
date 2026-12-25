"""定投建议：smart 倍率、到期判断、与风控规则的冲突提示。数字全由代码算。"""
import asyncio
from datetime import datetime

import pytest

from invest_agent.clock import CN
from invest_agent.config import Account, DcaPlan, Direction, Holding, Portfolio
from invest_agent.dca import DcaSuggestion, dca_suggestions, dca_table, is_due, smart_multiplier
from invest_agent.market.metrics import Analysis, DirectionState, Metric, PortfolioView
from tests.conftest import NOW, fake_snapshot

THURSDAY = datetime(2026, 12, 24, 14, 30, tzinfo=CN)
FRIDAY = datetime(2026, 12, 25, 14, 30, tzinfo=CN)


def _analysis(*, price: float | None = 1.9, states: list[DirectionState] | None = None) -> Analysis:
    metric = Metric(symbol="161725", price=price)
    return Analysis(
        now=FRIDAY, metrics={"161725": metric}, states=states or [],
        portfolio=PortfolioView(), sessions={}, data_as_of={}, data_times={},
    )


def _holding(**kw) -> Holding:
    base = dict(ticker="161725", name="测试数字经济基金", direction="a_share_compute", type="otc", shares=100)
    base.update(kw)
    return Holding(**base)


def test_smart_multiplier_clamps_and_direction():
    """低于成本多投、高于成本少投：每偏离 1% 调 0.1 倍，0.5–2.0 封顶。"""
    assert smart_multiplier(0.0) == 1.0
    assert smart_multiplier(-0.10) == 2.0
    assert smart_multiplier(-0.30) == 2.0  # 封顶
    assert smart_multiplier(0.05) == 0.5
    assert smart_multiplier(0.40) == 0.5  # 保底
    assert smart_multiplier(-0.0198) == pytest.approx(1.198)


def test_is_due_by_schedule_and_weekday():
    assert is_due("daily", THURSDAY) and is_due("daily", FRIDAY)
    assert not is_due("friday", THURSDAY) and is_due("friday", FRIDAY)


def test_smart_suggestion_uses_latest_nav_vs_cost():
    holding = _holding(cost=2.0, dca=DcaPlan(kind="smart", schedule="friday", amount=200))
    an = _analysis(price=1.9)
    (item,) = dca_suggestions(Portfolio(holdings=[holding]), an, FRIDAY)
    assert item.due and item.dev == pytest.approx(1.9 / 2.0 - 1)
    assert item.multiplier == pytest.approx(smart_multiplier(item.dev)) and item.amount == 300  # 200 × 1.5


def test_smart_above_cost_invests_less():
    holding = _holding(cost=2.0, dca=DcaPlan(kind="smart", schedule="daily", amount=200))
    an = _analysis(price=2.2)
    (item,) = dca_suggestions(Portfolio(holdings=[holding]), an, FRIDAY)
    assert item.multiplier == 0.5 and item.amount == 100  # 高于成本 10% → 保底 0.5 倍


def test_fixed_and_missing_cost_fall_back_to_base():
    plan = DcaPlan(kind="fixed", schedule="daily", amount=50)
    an = _analysis()
    (item,) = dca_suggestions(Portfolio(holdings=[_holding(dca=plan)]), an, FRIDAY)
    assert item.amount == 50 and not item.note
    smart = DcaPlan(kind="smart", schedule="daily", amount=50)
    (item,) = dca_suggestions(Portfolio(holdings=[_holding(dca=smart)]), an, FRIDAY)  # 没填 cost
    assert item.amount == 50 and "缺成本价" in item.note


def test_conflict_with_risk_rules_is_flagged():
    """方向触发减半/退出线时，继续定投与风控建议相反——两边都亮，由用户定。"""
    direction = Direction(id="a_share_compute", name="A股算力制造", style="offensive")
    state = DirectionState(direction=direction, trigger="halve")
    holding = _holding(cost=2.0, dca=DcaPlan(kind="smart", schedule="friday", amount=200))
    (item,) = dca_suggestions(Portfolio(holdings=[holding]), _analysis(states=[state]), FRIDAY)
    assert "减半" in item.note and "相反" in item.note
    # 防御型豁免：压舱石方向即使触发也不提示冲突
    defensive = DirectionState(direction=Direction(id="defensive_funds", name="保守型基金", style="defensive"), trigger="halve")
    gold = _holding(ticker="000961", name="测试债券基金", direction="defensive_funds", cost=1.0, dca=DcaPlan(kind="fixed", schedule="friday", amount=100))
    (item,) = dca_suggestions(Portfolio(holdings=[gold]), _analysis(price=None, states=[defensive]), FRIDAY)
    assert item.amount == 100 and not item.note


def test_not_due_today_shows_plan_without_amount():
    holding = _holding(cost=2.0, dca=DcaPlan(kind="smart", schedule="friday", amount=200))
    (item,) = dca_suggestions(Portfolio(holdings=[holding]), _analysis(), THURSDAY)
    assert not item.due and item.amount is None


def test_alias_is_used_for_display():
    """定投表用简称显示（大摩），全名太长在邮件里占地方。"""
    holding = _holding(alias="大摩", dca=DcaPlan(kind="fixed", schedule="daily", amount=50))
    (item,) = dca_suggestions(Portfolio(holdings=[holding]), _analysis(), FRIDAY)
    assert item.name == "大摩"


def test_dca_table_totals_and_cash():
    items = [
        DcaSuggestion("a", "甲", "daily", "smart", 200, True, amount=100, multiplier=0.5, dev=0.08, nav=2.3, cost=2.1),
        DcaSuggestion("b", "乙", "friday", "fixed", 100, False),
    ]
    text = dca_table(items, Portfolio(account=Account(cash=4000)))
    assert "应投" in text and "未到期" in text and "100 元" in text
    assert "今日合计 100 元；可用现金 4,000 元" in text


def test_preclose_report_and_email_carry_dca(settings):
    from invest_agent.notify import build_email_body
    from invest_agent.workflows import run_job

    # 512480.SS 在 FALLING 里：半导体方向触发退出线 → 定投行要带上"与风控相反"的冲突提示
    portfolio = Portfolio(
        account=Account(invested_ratio=0.8, cash=4000),
        holdings=[_holding(ticker="512480.SS", name="半导体ETF", direction="semiconductor", type="etf",
                           cost=2.0, dca=DcaPlan(kind="fixed", schedule="daily", amount=50))],
    )
    result = asyncio.run(run_job("preclose_advice", settings, portfolio, fake_snapshot(settings, portfolio), use_llm=False, now=NOW))
    assert "今日定投" in result.markdown
    dca = result.payload["dca"]
    assert dca and dca[0]["due"] and dca[0]["amount"] == 50
    assert "退出" in dca[0]["note"] and "相反" in dca[0]["note"]  # 冲突提示端到端进 payload
    body = build_email_body(result, "所有规则正常，无触发。")
    assert "今日定投" in body and "投 50 元" in body and "相反" in body
