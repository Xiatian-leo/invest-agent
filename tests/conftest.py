"""测试用的离线模型和合成行情：不联网、不调用真实模型。"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta

import pytest
from agents import Model, ModelResponse, Usage, set_tracing_disabled
from openai.types.responses.response_output_message import ResponseOutputMessage
from openai.types.responses.response_output_text import ResponseOutputText

from invest_agent.clock import CN
from invest_agent.config import Account, Portfolio, load_settings
from invest_agent.market.metrics import PROXY, analyze
from invest_agent.market.snapshot import Snapshot, collect_instruments
from invest_agent.market.universe import market_of
from invest_agent.market.yahoo import Series

set_tracing_disabled(True)

NOW = datetime(2026, 12, 24, 14, 30, tzinfo=CN)  # 周四，A 股交易中
FALLING = {"512480.SS", "159995.SZ", "588200.SS", "0981.HK", "1347.HK", "SMH", "^SOX"}  # 半导体方向：尾段下跌


@pytest.fixture(autouse=True)
def _offline_nav(monkeypatch):
    """离线保证：净值接口一律返回合成历史，整套测试不联网。

    瞭望员在盘后复盘里会真的调 load_nav_history（测试环境没有 journal 历史，
    必然触发扫描），不打这个补丁每次跑套件都要联网拉 20 多只基金。
    """
    from invest_agent.market import funds

    def fake_fetch(code, cached_latest="", min_rows=260):
        rows, i, day = [], 0, date(2026, 10, 1)
        while day <= date(2026, 12, 24):
            if day.weekday() < 5:
                rows.append((day.isoformat(), round(1.0 + 0.002 * i, 4)))
                i += 1
            day += timedelta(days=1)
        rows.reverse()  # 接口口径：最新在前
        return rows

    monkeypatch.setattr(funds, "_fetch_history", fake_fetch)


@pytest.fixture(autouse=True)
def _offline_flow(monkeypatch):
    """离线保证：板块资金 / 量能接口打不通，白话版跳过这两段（容错路径本身就在测）。"""
    from invest_agent.market import flow

    monkeypatch.setattr(flow, "fetch_sector_flows", lambda *a, **k: None)
    monkeypatch.setattr(flow, "market_turnover", lambda *a, **k: None)


# ---------- 离线模型 ----------


def _message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg_test", type="message", role="assistant", status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )


def route(replies: dict[str, str]):
    """按系统提示里的【角色：x】【流程：y】标记挑选预设回答。"""

    def resolve(instructions: str) -> str:
        role = instructions.split("【角色：", 1)[1].split("】", 1)[0]
        key = role
        if "【流程：" in instructions:
            key = f"{role}:{instructions.split('【流程：', 1)[1].split('】', 1)[0]}"
        return replies[key]

    return resolve


class Scripted(Model):
    def __init__(self, resolve):
        self.resolve = resolve
        self.prompts: list[str] = []

    @property
    def friendly_name(self) -> str:
        return "scripted"

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema, handoffs, tracing, **kwargs):
        self.prompts.append(system_instructions or "")
        return ModelResponse(output=[_message(self.resolve(system_instructions or ""))], usage=Usage(), response_id="scripted")

    async def stream_response(self, *args, **kwargs):
        raise NotImplementedError


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


REPLIES = {
    "overseas": dumps({
        "summary": "美股震荡。",
        "drivers": ["利率上行"],
        "implications": [{"direction": "半导体", "effect": "负面", "reason": "费半下跌"}],
    }),
    "tape": dumps({"summary": "A 股缩量。", "points": ["小盘弱于大盘"]}),
    "themes": dumps({"summary": "半导体走弱。", "per_direction": [{"target": "半导体", "view": "领跌"}]}),
    "trend": dumps({"per_direction": [{"target": "半导体", "view": "空头排列"}]}),
    "risk": dumps({"concerns": ["半导体回撤过深"]}),
    "scout:after_close_review": dumps({
        "summary": "红利低波与持仓重叠；油气是真正的分散方向。",
        "comments": [
            {"bucket": "红利低波", "verdict": "duplicate", "reason": "与华安黄金相关性高"},
            {"bucket": "油气", "verdict": "candidate", "reason": "20 日动量为正且相关性低"},
            {"bucket": "不存在的类别", "verdict": "candidate", "reason": "应被接地校验丢弃"},
        ],
    }),
    "reviewer:after_close_review": dumps({
        "hits": ["半导体触及退出线的判断今天得到验证"],
        "misses": ["人形机器人的当日强度被低估了"],
        "lessons": ["总仓位处在高位时，反弹日也不应放松组合回撤阶梯"],
    }),
    "advisor:morning_brief": dumps({
        "headline": "今天先看半导体",
        "items": [{"target": "半导体", "condition": "再跌 2%", "then": "减半", "basis": "风控规则"}],
        "watch_tonight": ["美债收益率"],
    }),
    "advisor:preclose_advice": dumps({
        "headline": "半导体减仓",
        "actions": [
            {"target": "半导体", "action": "exit", "size": "观察仓", "basis": "触及退出线", "counter_view": "可能是情绪宣泄"},
            {"target": "人形机器人", "action": "hold", "size": "", "basis": "未触发", "counter_view": ""},
            {"target": "大科技制造", "action": "hold", "size": "", "basis": "未触发", "counter_view": ""},
        ],
        "watch": [],
    }),
    "advisor:after_close_review": dumps({"headline": "半导体拖累", "tomorrow": ["看费半"]}),
}


# ---------- 合成行情 ----------


def _weekday_times(count: int, end: date) -> list[int]:
    stamps, day = [], end
    while len(stamps) < count:
        if day.weekday() < 5:
            stamps.append(int(datetime.combine(day, time(9, 30), tzinfo=CN).timestamp()))
        day -= timedelta(days=1)
    return list(reversed(stamps))


def make_series(symbol: str, falling: bool = False, bars: int = 300) -> Series:
    times = _weekday_times(300, NOW.date())[-bars:]
    closes = []
    for i in range(300):
        value = 10.0 * (1 + 0.01 * math.sin(i / 3.0)) * (1 + 0.0005 * i)
        if falling and i >= 270:
            value *= 1 - 0.012 * (i - 269)  # 尾段累计跌三成多
        closes.append(value)
    closes = closes[-bars:]
    currency = {"CN": "CNY", "HK": "HKD"}.get(market_of(symbol), "USD")
    return Series(
        symbol=symbol, name=symbol, currency=currency, times=times, close=closes, price=closes[-1],
        chg1=closes[-1] / closes[-2] - 1 if len(closes) > 1 else 0.004,
        market_time=int((NOW - timedelta(minutes=25)).timestamp()),  # 报价时间：25 分钟前
    )


def fake_snapshot(settings, portfolio: Portfolio) -> Snapshot:
    """给 collect_instruments 里的每个标的造序列；带 ETF 代理的指数只给一根 K 线，和 Yahoo 一样。"""
    series = {}
    for symbol, inst in collect_instruments(settings, portfolio).items():
        series[symbol] = make_series(symbol, falling=symbol in FALLING, bars=1 if inst.proxy else 300)
    return Snapshot(generated_at=NOW.isoformat(timespec="seconds"), series=series)


# ---------- fixtures ----------


@pytest.fixture
def settings(tmp_path):
    return load_settings().model_copy(update={"root": tmp_path})


@pytest.fixture
def portfolio() -> Portfolio:
    return Portfolio(account=Account(invested_ratio=0.8))


@pytest.fixture
def analysis(settings, portfolio):
    return analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
