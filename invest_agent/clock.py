"""时间和交易时段。只按周一到周五判断，不认法定节假日和调休。"""
from __future__ import annotations

from datetime import datetime, time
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


def now_cn() -> datetime:
    return datetime.now(CN)


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def session_info(market: str, now: datetime | None = None) -> tuple[str, float | None]:
    """返回 (状态, 已交易时间占比)。占比只在交易时段内有值。"""
    now = now or now_cn()
    if market in SESSIONS:
        if now.weekday() >= 5:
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
