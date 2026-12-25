"""模型环节部分失败的降级行为：保留已完成的分析师结果，只让没完成的环节用模板。"""
import asyncio

from invest_agent.config import load_settings, load_portfolio
from invest_agent.market.metrics import analyze
from invest_agent.market.snapshot import collect_instruments
from invest_agent.rules import evaluate
from invest_agent.workflows import _run_experts
from tests.conftest import NOW, REPLIES, Scripted, fake_snapshot, route


def _setup(tmp_root):
    settings = load_settings().model_copy(update={"root": tmp_root})
    portfolio = load_portfolio(settings.root)
    snapshot = fake_snapshot(settings, portfolio)
    an = analyze(settings, portfolio, snapshot, NOW, collect_instruments(settings, portfolio))
    return settings, portfolio, an, evaluate(settings, portfolio, an, NOW)


def _run(job_id, settings, portfolio, an, rules, model, budget=5.0):
    from time import monotonic

    return asyncio.run(asyncio.wait_for(
        _run_experts(settings.job(job_id), settings, portfolio, an, rules, model, NOW, monotonic() + budget),
        timeout=30,
    ))


class SlowAdvisor(Scripted):
    """顾问这一步卡住，模拟模型超时。"""

    async def get_response(self, system_instructions, *args, **kwargs):
        if (system_instructions or "").startswith("【角色：advisor】"):
            await asyncio.sleep(10)
        return await super().get_response(system_instructions, *args, **kwargs)


class Broken(Scripted):
    """每次调用都失败，模拟接口故障。"""

    async def get_response(self, system_instructions, *args, **kwargs):
        raise RuntimeError("接口 500")


def test_advisor_timeout_keeps_finished_analysts(tmp_path):
    settings, portfolio, an, rules = _setup(tmp_path)
    views, notes = _run("preclose_advice", settings, portfolio, an, rules, SlowAdvisor(route(REPLIES)))
    assert "tape" in views and "themes" in views  # 已完成的环节保留
    assert "advisor" not in views
    assert any("顾问环节没有完成" in note for note in notes)


def test_analyst_stage_failure_returns_no_views(tmp_path):
    settings, portfolio, an, rules = _setup(tmp_path)
    views, notes = _run("morning_brief", settings, portfolio, an, rules, Broken(route(REPLIES)))
    assert views == {}
    assert any("分析师环节没有完成" in note and "接口 500" in note for note in notes)
