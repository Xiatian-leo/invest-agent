"""瞭望员（scout）：候选池扫描、与持仓的相关性、触发节奏。"""
import json

import pytest

from invest_agent.config import Account, Holding, Portfolio, load_settings
from invest_agent.market.funds import load_nav_history
from invest_agent.scout import _pearson, scout_scan, scout_table, trading_days_since_last_scan


@pytest.fixture
def settings():
    return load_settings()


def _portfolio() -> Portfolio:
    """合成持仓：测试不读任何人的真实 portfolio.toml（隐私 + 可移植）。"""
    return Portfolio(account=Account(invested_ratio=0.8), holdings=[
        Holding(ticker="161725", name="测试持仓", direction="a_share_compute", type="otc"),
    ])


def _write_nav(root, code, closes):
    """closes 按时间升序（closes[-1] 最新）。存储格式与真实缓存一致：最新在前。"""
    path = root / "data" / "nav" / "history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    history = {}
    if path.exists():
        history = json.loads(path.read_text(encoding="utf-8"))
    history[code] = [["2026-12-%02d" % (24 - i), round(v, 4)] for i, v in enumerate(reversed(closes))]
    path.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")


def _path(returns, start=10.0):
    """按日收益序列生成净值：日收益有真实方差，相关性才有确定的结果。

    用恒定日收益（每天 +0.4%）造的序列方差只来自 4 位小数舍入，相关性读的是
    舍入噪声的形状，符号随实现漂——2026-12-25 就这样翻过车。
    """
    closes, value = [start], start
    for r in returns:
        value *= 1 + r
        closes.append(value)
    return closes


PATTERN = [0.004, 0.006, 0.002, -0.001, 0.005, -0.003, 0.007, 0.001, -0.002, 0.008]


def test_pearson_basic():
    up = [0.01, 0.02, -0.01, 0.015, 0.005, 0.02, -0.005, 0.01, 0.012, 0.018,
          0.009, 0.02, -0.008, 0.011, 0.013, 0.019, 0.004, 0.016, 0.01, 0.015]
    assert _pearson(up, up) == pytest.approx(1.0)
    assert _pearson(up, [-x for x in up]) == pytest.approx(-1.0)
    assert _pearson(up, list(reversed(up))) is not None
    assert _pearson([0.01] * 5, [0.02] * 5) is None  # 零方差
    assert _pearson(up, up[:8]) is None  # 样本不足


def test_scout_scan_computes_momentum_and_correlation(settings, tmp_path, monkeypatch):
    portfolio = _portfolio()
    # 相关性看的是"日收益"共动：候选A与持仓同涨同跌 → +1；候选B日收益反向 → 负相关
    base = _path(PATTERN * 7)                    # 持仓
    same = _path(PATTERN * 7, start=10.02)       # 候选A：同一条收益路径 → +1
    opposed = _path([-r for r in PATTERN] * 7)   # 候选B：日收益镜像 → -1
    _write_nav(tmp_path, "161725", base)
    _write_nav(tmp_path, "100032", same)
    _write_nav(tmp_path, "501018", opposed)

    import invest_agent.scout as scout

    def no_refresh(root, codes, *, refresh=False):
        data = json.loads((root / "data" / "nav" / "history.json").read_text(encoding="utf-8"))
        return {code: [tuple(item) for item in data.get(code, [])] for code in codes}

    # 打在 scout 的名字上：它是 from ... import 进来的，改 funds 模块属性不生效
    monkeypatch.setattr(scout, "load_nav_history", no_refresh)
    views = scout_scan(settings.model_copy(update={"root": tmp_path}), portfolio, tmp_path)
    by_code = {v.code: v for v in views}
    assert "100032" in by_code and "501018" in by_code
    assert by_code["100032"].corr is not None and by_code["100032"].corr > 0.9  # 同向 → 重叠
    assert by_code["501018"].corr is not None and by_code["501018"].corr < 0     # 日收益反向 → 真分散
    text = scout_table(views, 0.7)
    assert "富国中证红利" in text and "（重叠）" in text  # 高相关的按名称标出


def test_scan_order_puts_overlaps_first(settings, tmp_path, monkeypatch):
    """高相关的候选排前面：先看到'其实是一回事'的。"""
    portfolio = _portfolio()
    base = _path(PATTERN * 7)
    _write_nav(tmp_path, "161725", base)
    _write_nav(tmp_path, "161226", _path(PATTERN * 7, start=9.97))              # 白银：与持仓同一条收益路径 → 重叠在前
    _write_nav(tmp_path, "001594", _path([-r for r in PATTERN] * 7, start=8.0))  # 银行：日收益镜像 → 排在后面

    import invest_agent.scout as scout

    def no_refresh(root, codes, *, refresh=False):
        data = json.loads((root / "data" / "nav" / "history.json").read_text(encoding="utf-8"))
        return {code: [tuple(item) for item in data.get(code, [])] for code in codes}

    monkeypatch.setattr(scout, "load_nav_history", no_refresh)
    views = scout_scan(settings.model_copy(update={"root": tmp_path}), portfolio, tmp_path)
    assert views, "应至少扫到两个候选"
    corrs = [abs(v.corr) if v.corr is not None else -1 for v in views]
    assert corrs == sorted(corrs, reverse=True)


def test_trading_days_counts_from_journal(tmp_path):
    today = "2026-12-24"
    # 没有历史 → 立即触发
    assert trading_days_since_last_scan(tmp_path, today) >= 5
    # 上个交易日（12-23，周三）跑过一次（含 scout_ran 标记）→ 距今 1 个交易日
    folder = tmp_path / "journal" / "2026-12-23"
    folder.mkdir(parents=True)
    (folder / "after_close_review-1615.json").write_text(json.dumps({"scout_ran": True}), encoding="utf-8")
    assert trading_days_since_last_scan(tmp_path, today) == 1
