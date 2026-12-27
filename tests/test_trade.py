"""invest trade：买入金额 ÷ 净值 = 份额、成本按金额加权；卖出按份额、成本不变。

口径（2026-12-27 与用户确认）：[[trades]] 一律以份数为准，仓位统计 = 份额 × 净值。
"""
import json
import re
from datetime import date

import pytest

from invest_agent.config import load_portfolio
from invest_agent.trade import latest_nav, record_buy, record_sell

PORTFOLIO = """# 头部注释：由你手动维护
as_of = 2026-12-27               # 这份记录的日期，每次更新时改

[account]
base_currency = "CNY"

[[holdings]]
ticker = "018125"
name = "永赢先进制造智选混合C"
alias = "永赢制造"
market = "CN"
direction = "adv_manufacturing"
type = "otc"
shares = 4693                     # 估算，T+1 确认后修正
cost = 2.2729

[holdings.dca]
kind = "smart"
schedule = "friday"
amount = 200

[[holdings]]
ticker = "016453"
name = "南方纳斯达克100指数发起式(QDII)C"
market = "CN"
direction = "overseas_tech"
type = "otc"
shares = 50
cost = 2.1299

[[trades]]
date = 2026-12-25
ticker = "018125"
side = "buy"
shares = 2793
price = 2.3468
note = "承接转换"
"""


@pytest.fixture
def root(tmp_path):
    (tmp_path / "portfolio.toml").write_text(PORTFOLIO, encoding="utf-8")
    return tmp_path


def _read(root) -> str:
    return (root / "portfolio.toml").read_text(encoding="utf-8")


def test_buy_converts_amount_to_shares_and_reweights_cost(root):
    result = record_buy(root, "018125", 100, 2.5, date(2026, 12, 28))
    assert result["trade_shares"] == 40.0  # 100 ÷ 2.5
    assert result["shares"] == pytest.approx(4733.0)
    assert result["cost"] == pytest.approx((4693 * 2.2729 + 40 * 2.5) / 4733, abs=5e-5)
    text = _read(root)
    assert re.search(r"^shares = 4733\s+# 估算", text, re.M)  # 行独立、行尾注释保留
    assert re.search(r"^shares = 40$", text, re.M) and 'side = "buy"' in text
    assert "买入 100 元 ÷ 净值 2.5" in text  # 自动备注：金额口径留痕
    holding = next(h for h in load_portfolio(root).holdings if h.ticker == "018125")  # 改完还能被解析
    assert holding.shares == pytest.approx(4733.0)
    assert holding.cost == pytest.approx(2.2749, abs=5e-4)
    assert holding.dca and holding.dca.amount == 200  # 子表没被碰


def test_sell_reduces_shares_and_keeps_cost(root):
    result = record_sell(root, "018125", 693, 2.3, date(2026, 12, 28), note="再平衡")
    assert result["shares"] == 4000 and result["cost"] == 2.2729
    holding = next(h for h in load_portfolio(root).holdings if h.ticker == "018125")
    assert holding.shares == 4000 and holding.cost == pytest.approx(2.2729)
    assert 'side = "sell"' in _read(root) and 'note = "再平衡"' in _read(root)


def test_as_of_and_comments_survive(root):
    record_buy(root, "016453", 10, 2.0, date(2026, 12, 29))
    text = _read(root)
    assert re.search(r"^as_of = 2026-12-29\s+# 这份记录的日期", text, re.M)  # 日期换了、注释还在、行没并
    assert re.search(r"^shares = 55$", text, re.M)  # 50 + 10÷2.0，独立成行
    assert "[holdings.dca]" in text and 'amount = 200' in text  # 子表没被破坏
    assert load_portfolio(root).as_of == date(2026, 12, 29)


def test_unknown_ticker_and_oversell_raise(root):
    with pytest.raises(ValueError, match="没有 999999"):
        record_buy(root, "999999", 100, 2.0, date(2026, 12, 28))
    with pytest.raises(ValueError, match="超过持仓"):
        record_sell(root, "018125", 5000, 2.0, date(2026, 12, 28))


def test_latest_nav_reads_cache_without_network(root):
    cache = root / "data" / "nav"
    cache.mkdir(parents=True)
    (cache / "history.json").write_text(json.dumps({"018125": [["2026-12-24", 2.3468]]}), encoding="utf-8")
    assert latest_nav(root, "018125") == (2.3468, "2026-12-24")
    assert latest_nav(root, "016453") is None
