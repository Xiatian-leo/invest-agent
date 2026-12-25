"""时间和交易时段。A 股认法定节假日（HOLIDAYS_CN）；港股、美股仍只按周一到周五。"""
from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
US_EAST = ZoneInfo("America/New_York")

# 各市场的交易时段（当地时间）
SESSIONS: dict[str, list[tuple[time, time]]] = {
    "CN": [(time(9, 30), time(11, 30)), (time(13, 0), time(15, 0))],
    "HK": [(time(9, 30), time(12, 0)), (time(13, 0), time(16, 0))],
}

# 港股平安夜、除夕只有上午时段
HALF_DAYS: dict[str, set[tuple[int, int]]] = {"HK": {(12, 24), (12, 31)}}

# A 股休市日（国务院办公厅 2027 年放假安排，2026-11-05 发布）。
# 只记落在周一到周五的日期：周末本就不开市，调休上班的周末 A 股也不开市。
# 每年 11-12 月国务院发布次年安排后更新这里，改完记得重启 schedule 服务。
HOLIDAYS_CN: set[date] = {
    date(2027, 1, 1),                                         # 元旦 1/1-1/3
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),     # 春节 2/5-2/13
    date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),                                         # 清明 4/3-4/5
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),     # 劳动节 5/1-5/5
    date(2027, 6, 9),                                         # 端午
    date(2027, 9, 15),                                        # 中秋
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),  # 国庆 10/1-10/7
    date(2027, 10, 6), date(2027, 10, 7),
}


def is_trading_day(day: date) -> bool:
    """A 股当天是否开市：工作日且不在休市表里。"""
    return day.weekday() < 5 and day not in HOLIDAYS_CN


def now_cn() -> datetime:
    return datetime.now(CN)


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def session_info(market: str, now: datetime | None = None) -> tuple[str, float | None]:
    """返回 (状态, 已交易时间占比)。占比只在交易时段内有值。"""
    now = now or now_cn()
    if market in SESSIONS:
        if now.weekday() >= 5 or (market == "CN" and now.astimezone(CN).date() in HOLIDAYS_CN):
            return "休市", None
        local = now.astimezone(CN)
        sessions = SESSIONS[market][:1] if (local.month, local.day) in HALF_DAYS.get(market, set()) else SESSIONS[market]
        clock = _minutes(local.time())
        total = sum(_minutes(close) - _minutes(open) for open, close in sessions)
        elapsed = 0
        for open, close in sessions:
            if clock >= _minutes(close):
                elapsed += _minutes(close) - _minutes(open)
            elif clock > _minutes(open):
                elapsed += clock - _minutes(open)
        if elapsed <= 0:
            return "未开盘", None
        if elapsed >= total:
            return "已收盘", None
        trading = any(_minutes(open) <= clock < _minutes(close) for open, close in sessions)
        return ("交易中" if trading else "午间休市"), elapsed / total
    if market == "US":
        local = now.astimezone(US_EAST)
        if local.weekday() >= 5:
            return "休市", None
        trading = time(9, 30) <= local.time() < time(16, 0)
        return ("交易中", None) if trading else ("已收盘", None)
    return "未知", None
