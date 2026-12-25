"""场外基金净值层：顺序约定与增量合并。

2026-12-24 的反序事故：load_nav_history 保证"最新在前"，series_from_nav 却按
"最旧在前"读，结果把 9 月的旧净值当成现价、把 9 月的涨跌当成当前涨跌（半导体
深跌被读成"距高点 0%"）。这组测试把两个约定钉死。
"""
import json

import pytest

import invest_agent.market.funds as funds
from invest_agent.market.funds import series_from_nav
from invest_agent.market.metrics import compute_metric, daily_change


def test_series_from_nav_is_chronological():
    rows = [("2026-12-24", 2.10), ("2026-12-23", 2.05), ("2026-12-22", 2.00)]  # 缓存口径：最新在前
    series = series_from_nav("110022", "易方达消费行业", rows)
    assert series.close == [2.00, 2.05, 2.10]  # Series 与 Yahoo 一致：时间升序，末尾最新
    assert series.price == 2.10
    assert daily_change(series) == pytest.approx(2.10 / 2.05 - 1)
    metric = compute_metric(series, lookback=60)
    assert metric.price == 2.10
    assert metric.as_of is not None and metric.as_of.day == 24


def test_load_nav_history_merges_incremental_pages(tmp_path, monkeypatch):
    """增量补新：只翻到与缓存接上为止，新页 + 缓存里更旧的合并，不重不漏；没请求的代码保留。"""
    from datetime import date as date_cls, timedelta

    path = tmp_path / "data" / "nav" / "history.json"
    path.parent.mkdir(parents=True)
    # 缓存：280 个工作日（健康的长度），最新到 2026-12-18（周五；12-19/20 是周末）
    cached_days, day, i = [], date_cls(2026, 12, 18), 0
    while len(cached_days) < 280:
        if day.weekday() < 5:
            cached_days.append((day.isoformat(), round(1.0 + 0.001 * i, 4)))
            i += 1
        day -= timedelta(days=1)
    cached_days.sort(key=lambda item: item[0], reverse=True)
    cached = {"110022": cached_days, "000961": [["2026-12-18", 2.60]]}
    path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")

    calls = []

    def fake_fetch(code, cached_latest="", min_rows=260):
        calls.append((code, cached_latest))
        # 接口口径：最新在前；翻一页就与缓存接上（12-18 重叠）
        return [("2026-12-23", 2.08), ("2026-12-22", 2.04), ("2026-12-21", 2.01), ("2026-12-18", 2.00)]

    monkeypatch.setattr(funds, "_fetch_history", fake_fetch)
    out = funds.load_nav_history(tmp_path, ["110022"])

    assert calls == [("110022", "2026-12-18")]  # 增量从缓存的最新日期接起，且缓存足够长时不整段重拉
    days = [day for day, _ in out["110022"]]
    assert days[:4] == ["2026-12-23", "2026-12-22", "2026-12-21", "2026-12-18"]
    assert days[4] == cached_days[1][0] and len(days) == 283  # 接上缓存里更旧的部分，不重不漏
    # 写回时保留这次没用的代码
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "000961" in stored and stored["000961"] == cached["000961"]


def test_scout_momentum_uses_latest_window(settings, tmp_path, monkeypatch):
    """先跌后涨的候选：20 日动量必须是最近这段（正的），不是窗口另一头的旧行情。"""
    from invest_agent.config import Account, Holding, Portfolio
    from invest_agent.scout import scout_scan

    portfolio = Portfolio(account=Account(invested_ratio=0.8), holdings=[
        Holding(ticker="161725", name="测试持仓", direction="a_share_compute", type="otc"),
    ])
    closes = [10 * (1 - 0.003 * i) for i in range(50)] + [10 * 0.86 * (1 + 0.008 * i) for i in range(1, 21)]
    holding = [10 * (1 + 0.001 * i) for i in range(71)]

    def write_nav(code, values):
        from tests.test_scout import _write_nav

        _write_nav(tmp_path, code, values)

    write_nav("161725", holding)
    write_nav("161226", closes)

    import invest_agent.scout as scout

    def no_refresh(root, codes, *, refresh=False):
        data = json.loads((tmp_path / "data" / "nav" / "history.json").read_text(encoding="utf-8"))
        return {code: [tuple(item) for item in data.get(code, [])] for code in codes}

    monkeypatch.setattr(scout, "load_nav_history", no_refresh)  # 打在 scout 的名字上，不能打 funds 模块
    views = {v.code: v for v in scout_scan(settings.model_copy(update={"root": tmp_path}), portfolio, tmp_path)}
    view = views["161226"]
    assert view.chg20 == pytest.approx(closes[-1] / closes[-21] - 1)
    assert view.chg20 > 0  # 反序 bug 会给出窗口另一头的旧动量（负的）
