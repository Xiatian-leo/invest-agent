"""A 股交易日历：法定节假日剔除（国务院办公厅 2027 年安排，2026-11-05 发布）。"""
from datetime import date, datetime
from types import SimpleNamespace

from invest_agent.cli import _next_run
from invest_agent.clock import CN, HOLIDAYS_CN, is_trading_day, session_info
from invest_agent.dca import is_due

JOBS = [
    SimpleNamespace(id="morning_brief", name="早盘简报", schedule="09:00"),
    SimpleNamespace(id="preclose_advice", name="收盘前建议", schedule="14:30"),
    SimpleNamespace(id="after_close_review", name="盘后复盘", schedule="22:00"),
]


def test_weekends_are_not_trading_days():
    assert not is_trading_day(date(2026, 12, 26))  # 周六
    assert not is_trading_day(date(2026, 12, 27))  # 周日


def test_plain_weekdays_are_trading_days():
    assert is_trading_day(date(2026, 12, 28))  # 周一
    assert is_trading_day(date(2027, 2, 15))  # 春节后第一个周一
    assert is_trading_day(date(2027, 10, 8))  # 国庆 10/1-10/7 之后的周五，正常开市
    assert is_trading_day(date(2027, 10, 11))  # 调休上班的周六（10/9）不开市，之后的周一开


def test_2027_holidays_are_not_trading_days():
    # 七个节日各取边界：首日、末日（落在工作日的）
    for day in (
        date(2027, 1, 1),  # 元旦（周五）
        date(2027, 2, 5), date(2027, 2, 12),  # 春节首尾（周五）
        date(2027, 4, 5),  # 清明（周一）
        date(2027, 5, 3), date(2027, 5, 5),  # 劳动节首尾工作日
        date(2027, 6, 9),  # 端午（周三）
        date(2027, 9, 15),  # 中秋（周三）
        date(2027, 10, 1), date(2027, 10, 7),  # 国庆首尾（周五、周四）
    ):
        assert not is_trading_day(day), day


def test_holidays_table_only_contains_weekdays():
    """休市表只记工作日：周末本就不开市，混进周末多半是抄错日期。"""
    assert HOLIDAYS_CN and all(d.weekday() < 5 for d in HOLIDAYS_CN)


def test_holidays_table_matches_2027_notice():
    """锁定休市表内容与通知一致：改表必须连这里一起改，防止手滑改错。"""
    assert HOLIDAYS_CN == {
        date(2027, 1, 1),
        date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
        date(2027, 4, 5),
        date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
        date(2027, 6, 9),
        date(2027, 9, 15),
        date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),
        date(2027, 10, 6), date(2027, 10, 7),
    }


def test_cn_session_reports_closed_on_holiday():
    assert session_info("CN", datetime(2027, 1, 1, 10, 0, tzinfo=CN)) == ("休市", None)
    assert session_info("CN", datetime(2027, 2, 9, 14, 0, tzinfo=CN)) == ("休市", None)  # 春节周二
    assert session_info("CN", datetime(2027, 1, 4, 10, 0, tzinfo=CN))[0] == "交易中"


def test_dca_is_due_recognises_holidays():
    new_year = datetime(2027, 1, 1, 14, 30, tzinfo=CN)  # 元旦恰逢周五
    assert not is_due("daily", new_year)
    assert not is_due("friday", new_year)  # 休市的周五那周不投
    assert is_due("friday", datetime(2027, 1, 8, 14, 30, tzinfo=CN))


def test_next_run_hops_over_holidays():
    at, job = _next_run(datetime(2026, 12, 31, 22, 30, tzinfo=CN), JOBS)  # 当天 22:00 已过
    assert (at, job) == (datetime(2027, 1, 4, 0, 1, tzinfo=CN), None)
    at, job = _next_run(datetime(2027, 1, 1, 10, 0, tzinfo=CN), JOBS)  # 元旦当天在跑
    assert (at, job) == (datetime(2027, 1, 4, 0, 1, tzinfo=CN), None)
    at, job = _next_run(datetime(2027, 2, 4, 23, 59, tzinfo=CN), JOBS)  # 春节前最后一夜
    assert (at, job) == (datetime(2027, 2, 15, 0, 1, tzinfo=CN), None)


def test_next_run_picks_todays_next_job():
    at, job = _next_run(datetime(2027, 1, 4, 0, 1, tzinfo=CN), JOBS)
    assert (at, job.id) == (datetime(2027, 1, 4, 9, 0, tzinfo=CN), "morning_brief")
    at, job = _next_run(datetime(2027, 1, 4, 12, 0, tzinfo=CN), JOBS)
    assert (at, job.id) == (datetime(2027, 1, 4, 14, 30, tzinfo=CN), "preclose_advice")
    at, job = _next_run(datetime(2027, 1, 4, 23, 0, tzinfo=CN), JOBS)  # 当天全部过点
    assert (at, job) == (datetime(2027, 1, 5, 0, 1, tzinfo=CN), None)


def test_kline_adjacency_spans_holidays():
    from invest_agent.market.metrics import consecutive

    def stamp(*args):
        return int(datetime(*args, tzinfo=CN).timestamp())

    assert consecutive(stamp(2026, 12, 31, 15), stamp(2027, 1, 4, 15))  # 元旦 4 天缝
    assert consecutive(stamp(2027, 2, 4, 15), stamp(2027, 2, 15, 15))  # 春节 11 天缝
    assert not consecutive(stamp(2027, 1, 4, 15), stamp(2027, 1, 6, 15))  # 中间夹着 1/5 开市日
    assert not consecutive(stamp(2027, 1, 5, 15), stamp(2027, 1, 5, 15))  # 同一根
