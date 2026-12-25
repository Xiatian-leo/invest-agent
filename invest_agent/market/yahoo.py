"""Yahoo Finance 行情接口（非官方、免费、不需要密钥）。

只用 chart 一个端点取日线收盘价，足够算当日涨跌、均线和回撤。
成交量不取：Yahoo 的 A 股成交量历史和当天单位不一致，不可靠。
"""
from __future__ import annotations

import logging
import time
import urllib.parse
from dataclasses import asdict, dataclass, field, fields

import httpx

log = logging.getLogger(__name__)

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
# UA 必须保持简短：带完整 Chrome 标识时 Yahoo 会按浏览器校验 cookie，直接返回 429
HEADERS = {"User-Agent": "Mozilla/5.0"}


@dataclass
class Series:
    """一个标的的日线序列。缺收盘价的 K 线已经剔除。"""

    symbol: str
    name: str = ""
    currency: str | None = None
    timezone: str | None = None
    times: list[int] = field(default_factory=list)
    close: list[float] = field(default_factory=list)
    price: float | None = None  # 最新价（盘中就是当前价）
    chg1: float | None = None  # 相对上一交易日收盘，来自 Yahoo
    high_52w: float | None = None
    low_52w: float | None = None
    market_time: int | None = None  # 最新价对应的时间（unix 秒）
    fetched_at: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Series":
        known = {f.name for f in fields(Series)}
        return cls(**{key: value for key, value in data.items() if key in known})  # 忽略旧快照里的多余字段


def _num(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_chart(symbol: str, payload: dict) -> Series:
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        error = chart.get("error") or {}
        raise ValueError(error.get("description") or "no data")
    result = results[0]
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    timestamps = result.get("timestamp") or []
    closes = quote.get("close") or []

    series = Series(symbol=symbol)
    for index, stamp in enumerate(timestamps):
        close = _num(closes[index]) if index < len(closes) else None
        if close is None:
            continue
        series.times.append(int(stamp))
        series.close.append(close)

    meta = result.get("meta") or {}
    series.name = meta.get("shortName") or meta.get("longName") or symbol
    series.currency = meta.get("currency")
    series.timezone = meta.get("exchangeTimezoneName")
    series.price = _num(meta.get("regularMarketPrice"))
    series.market_time = meta.get("regularMarketTime")
    series.high_52w = _num(meta.get("fiftyTwoWeekHigh"))
    series.low_52w = _num(meta.get("fiftyTwoWeekLow"))

    # 当日涨跌优先用 Yahoo 自己算的：个别日子缺 K 线时，用相邻收盘相减会算错。
    # Yahoo 给 0 的情况多半是缺了昨日收盘，交给上层的 _daily_change 再判断。
    percent = _num(meta.get("regularMarketChangePercent"))
    if percent is not None:
        series.chg1 = percent / 100.0
    elif len(series.close) >= 2:
        series.chg1 = series.close[-1] / series.close[-2] - 1
    else:
        previous = _num(meta.get("chartPreviousClose"))
        if previous and series.price:
            series.chg1 = series.price / previous - 1
    series.fetched_at = int(time.time())
    return series


def fetch_series(
    symbol: str,
    client: httpx.Client,
    *,
    range_: str = "1y",
    interval: str = "1d",
    timeout: float = 10.0,
    attempts: int = 2,
) -> Series:
    url = CHART_URL.format(symbol=urllib.parse.quote(symbol, safe=""))
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = client.get(
                url,
                params={"range": range_, "interval": interval, "includePrePost": "false"},
                timeout=timeout,
            )
            response.raise_for_status()
            return parse_chart(symbol, response.json())
        except Exception as exc:  # 取数失败不该拖垮整个快照，记下来交给上层处理
            last_error = exc
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {last_error}")
