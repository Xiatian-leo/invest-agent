"""flow 模块：板块资金 / 两市量能的解析、积累与白话版渲染。"""
import json
from datetime import date

import pytest

from invest_agent.market import flow
from invest_agent.market.flow import fetch_sector_flows as real_fetch_sector_flows  # conftest 的 autouse 断网 patch 不到这些引用
from invest_agent.market.flow import market_turnover as real_market_turnover
from invest_agent.rules import TRIGGERED, RuleResult
from invest_agent.workflows import plain_section, related_flows


def _flow_json(name: str, change: float, net: float) -> dict:
    return {"rc": 0, "data": {"diff": [{"f14": name, "f3": change, "f62": net}]}}


# ---------- 接口解析 ----------


def test_sector_flows_parse(monkeypatch):
    def fake_get(url):
        return _flow_json("稀土", 5.12, 1.16e9) if "po=1" in url else _flow_json("电子", -4.61, -1.2e10)

    monkeypatch.setattr(flow, "_get", fake_get)
    result = real_fetch_sector_flows()
    assert result is not None
    inflow, outflow = result
    assert inflow[0].name == "稀土" and inflow[0].net == 1.16e9
    assert outflow[0].name == "电子" and outflow[0].change == -4.61


def test_sector_flows_all_fail(monkeypatch):
    monkeypatch.setattr(flow, "_get", lambda url: None)
    assert real_fetch_sector_flows() is None


def test_get_swallows_network_error(monkeypatch):
    import urllib.request

    def boom(url):  # noqa: ANN001 - 类型不重要，抛就完事
        raise OSError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert flow._get("http://example.invalid") is None


# ---------- 量能积累 ----------


def test_turnover_cold_start(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "fetch_turnover_today", lambda: 1.23e12)
    t = real_market_turnover(tmp_path, today=date(2026, 12, 25))
    assert t.today == 1.23e12 and t.avg20 is None and t.ratio is None and t.history_days == 0
    saved = json.loads((tmp_path / "data/flow/turnover.json").read_text())
    assert saved == {"2026-12-25": 1.23e12}


def test_turnover_average_over_history(monkeypatch, tmp_path):
    path = tmp_path / "data/flow/turnover.json"
    path.parent.mkdir(parents=True)
    history = {f"2026-12-{d:02d}": 1.0e12 for d in range(15, 21)}  # 6 个交易日，各 1 万亿
    path.write_text(json.dumps(history))
    monkeypatch.setattr(flow, "fetch_turnover_today", lambda: 1.2e12)
    t = real_market_turnover(tmp_path, today=date(2026, 12, 25))
    assert t.avg20 == 1.0e12 and t.history_days == 6
    assert t.ratio == pytest.approx(0.2)  # 1.2 万亿比均量多 20% → 放量
    # 当天值并入缓存但不进均量（先比后写）
    assert json.loads(path.read_text())["2026-12-25"] == 1.2e12


def test_turnover_same_day_rerun_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "fetch_turnover_today", lambda: 1.0e12)
    first = real_market_turnover(tmp_path, today=date(2026, 12, 25))
    second = real_market_turnover(tmp_path, today=date(2026, 12, 25))
    assert first.history_days == second.history_days == 0
    saved = json.loads((tmp_path / "data/flow/turnover.json").read_text())
    assert len(saved) == 1  # 同日重跑覆盖同一个键，不重复累计


def test_turnover_intraday_no_persist(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "fetch_turnover_today", lambda: 8.0e11)
    t = real_market_turnover(tmp_path, today=date(2026, 12, 25), persist=False)
    assert t.today == 8.0e11
    assert not (tmp_path / "data/flow/turnover.json").exists()  # 盘中只读不写，半日量不污染历史


def test_fmt_amount():
    assert flow.fmt_amount(1.23e12) == "1.23 万亿"
    assert flow.fmt_amount(-1.2e10) == "-120 亿"
    assert flow.fmt_amount(5.0e8) == "5 亿"


# ---------- 白话版渲染 ----------


def test_plain_section_renders(analysis, settings):
    flows = ([flow.SectorFlow("稀土", 5.12, 1.16e9)], [flow.SectorFlow("电子", -4.61, -1.2e10)])
    turnover = flow.Turnover(today=1.23e12, avg20=1.0e12, ratio=0.23, history_days=8)
    rules = [RuleResult(rule_id="direction_trailing", level=TRIGGERED, subject="半导体", message="回撤 -28.8%", action="先减一半")]
    text = plain_section(analysis, rules, settings, flows, turnover)
    assert "## 今天怎么说（白话版）" in text
    assert "放量" in text and "1.23 万亿" in text
    assert "电子 -120 亿" in text
    assert "你的方向" in text and "小词典" in text
    assert "先减一半" in text  # 规则动作进人话段


def test_plain_section_survives_no_data(analysis, settings):
    text = plain_section(analysis, [], settings, None, None)
    assert "白话版" in text and "你的方向" in text and "小词典" in text
    assert "两市成交" not in text and "资金正在" not in text  # 缺数据就跳段，不硬编


def test_plain_section_morning_focus(analysis, settings):
    text = plain_section(analysis, [], settings, None, None, job_id="morning_brief")
    assert "隔夜美股" in text and "小词典" in text  # 早盘的关注集：隔夜 + 方向 + 词典
    assert "两市成交" not in text  # 早盘本来就不关注盘中量能/资金，不是缺数据


def test_related_flows_matches_direction(analysis, settings):
    # analysis 的 states 是代理口径：semiconductor / a_share_compute 等在列，power_utilities 不在
    flows = ([flow.SectorFlow("稀土", 1.0, 1e9)], [flow.SectorFlow("半导体", -4.6, -4.8e9), flow.SectorFlow("通信设备", -4.4, -4.5e9)])
    hits = related_flows(analysis, flows)
    joined = "；".join(hits)
    assert "半导体" in joined and "通信设备" in joined  # 关键词命中各自方向
    assert "稀土" not in joined  # 没有方向映射到稀土
