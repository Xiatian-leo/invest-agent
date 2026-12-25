from pytest import approx

from invest_agent.market.yahoo import Series, parse_chart


def _payload(closes, *, change_percent=None, previous=10.0):
    return {
        "chart": {
            "result": [{
                "timestamp": [1_700_000_000 + i * 86400 for i in range(len(closes))],
                "indicators": {
                    "quote": [{
                        "close": closes, "open": closes, "high": closes, "low": closes,
                        "volume": [100] * len(closes),
                    }]
                },
                "meta": {
                    "shortName": "Test", "currency": "CNY", "regularMarketPrice": closes[-1],
                    "regularMarketChangePercent": change_percent, "chartPreviousClose": previous,
                },
            }]
        }
    }


def test_parse_skips_missing_bars_and_keeps_change_from_meta():
    series = parse_chart("X", _payload([10.0, None, 11.0, None, 12.0], change_percent=1.5))
    assert series.close == [10.0, 11.0, 12.0]
    assert len(series.times) == len(series.close) == 3
    assert series.chg1 == 0.015  # 缺 K 线时相邻收盘相减会算错，所以优先用 meta
    assert series.price == 12.0 and series.name == "Test"


def test_parse_uses_adjacent_close_when_meta_has_no_change():
    series = parse_chart("X", _payload([10.0, 12.0]))
    assert series.chg1 == approx(0.2)


def test_parse_single_bar_falls_back_to_previous_close():
    series = parse_chart("X", _payload([12.0], previous=10.0))
    assert series.chg1 == approx(0.2)


def test_series_roundtrip():
    series = parse_chart("X", _payload([1.0, 2.0]))
    assert Series.from_dict(series.to_dict()) == series
