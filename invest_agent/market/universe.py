"""要盯的标的清单和中文名。代码按 Yahoo Finance 格式：A 股 600000.SS / 159995.SZ，港股 0981.HK，美股 SMH。"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Instrument:
    symbol: str
    name: str
    group: str  # cn_index / hk_index / us_index / us_stock / macro / index_proxy / direction_proxy / holding
    market: str  # CN / HK / US
    proxy: str | None = None  # 指数没有历史 K 线时，用这个 ETF 算趋势
    directions: list[str] = field(default_factory=list)


def market_of(symbol: str) -> str:
    """先查清单（指数、汇率这类代码没有市场后缀），再按后缀判断。"""
    market = MARKET_BY_SYMBOL.get(symbol)
    if market:
        return market
    if symbol.endswith((".SS", ".SZ")):
        return "CN"
    if symbol.endswith(".HK"):
        return "HK"
    return "US"


ALIASES = {
    "000001.SS": "上证指数", "399001.SZ": "深证成指", "399006.SZ": "创业板指", "000688.SS": "科创50",
    "000300.SS": "沪深300", "000905.SS": "中证500", "000852.SS": "中证1000",
    "510300.SS": "沪深300ETF", "510500.SS": "中证500ETF", "512100.SS": "中证1000ETF",
    "588000.SS": "科创50ETF", "159915.SZ": "创业板ETF",
    "^HSI": "恒生指数", "^HSCE": "恒生国企",
    "^GSPC": "标普500", "^IXIC": "纳斯达克", "^DJI": "道琼斯", "^RUT": "罗素2000", "^SOX": "费城半导体",
    "^VIX": "VIX", "^TNX": "美债10年期收益率", "^IRX": "美债13周期收益率",
    "DX-Y.NYB": "美元指数", "CNY=X": "美元/人民币", "HKD=X": "美元/港元", "GC=F": "黄金期货",
    "NQ=F": "纳指期货", "ES=F": "标普期货",
    "FXI": "中国大盘股ETF", "MCHI": "MSCI中国ETF",
    "NVDA": "英伟达", "AMD": "AMD", "TSM": "台积电", "ASML": "阿斯麦", "AVGO": "博通", "MU": "美光",
    "AAPL": "苹果", "MSFT": "微软", "GOOGL": "谷歌", "AMZN": "亚马逊", "META": "Meta", "TSLA": "特斯拉",
    "SMH": "美国半导体ETF", "BOTZ": "全球机器人与AI ETF", "QQQ": "纳指100ETF",
    "512480.SS": "半导体ETF", "159995.SZ": "芯片ETF", "588200.SS": "科创芯片ETF",
    "0981.HK": "中芯国际", "1347.HK": "华虹半导体",
    "562500.SS": "机器人ETF(华夏)", "159770.SZ": "机器人ETF(天弘)", "9880.HK": "优必选",
    "515880.SS": "通信ETF", "512720.SS": "计算机ETF", "513180.SS": "恒生科技ETF",
}

UNIVERSE: list[Instrument] = [
    # A 股指数：Yahoo 只有当天一根 K 线，趋势用对应 ETF 算
    Instrument("000001.SS", "上证指数", "cn_index", "CN"),
    Instrument("399001.SZ", "深证成指", "cn_index", "CN"),
    Instrument("399006.SZ", "创业板指", "cn_index", "CN", proxy="159915.SZ"),
    Instrument("000688.SS", "科创50", "cn_index", "CN", proxy="588000.SS"),
    Instrument("000300.SS", "沪深300", "cn_index", "CN", proxy="510300.SS"),
    Instrument("000905.SS", "中证500", "cn_index", "CN", proxy="510500.SS"),
    Instrument("000852.SS", "中证1000", "cn_index", "CN", proxy="512100.SS"),
    Instrument("^HSI", "恒生指数", "hk_index", "HK"),
    Instrument("^HSCE", "恒生国企", "hk_index", "HK"),
    # 美股
    Instrument("^GSPC", "标普500", "us_index", "US"),
    Instrument("^IXIC", "纳斯达克", "us_index", "US"),
    Instrument("^DJI", "道琼斯", "us_index", "US"),
    Instrument("^RUT", "罗素2000", "us_index", "US"),
    Instrument("^SOX", "费城半导体", "us_index", "US"),
    Instrument("NVDA", "英伟达", "us_stock", "US"),
    Instrument("AMD", "AMD", "us_stock", "US"),
    Instrument("TSM", "台积电", "us_stock", "US"),
    Instrument("ASML", "阿斯麦", "us_stock", "US"),
    Instrument("AVGO", "博通", "us_stock", "US"),
    Instrument("MU", "美光", "us_stock", "US"),
    Instrument("AAPL", "苹果", "us_stock", "US"),
    Instrument("MSFT", "微软", "us_stock", "US"),
    Instrument("GOOGL", "谷歌", "us_stock", "US"),
    Instrument("AMZN", "亚马逊", "us_stock", "US"),
    Instrument("META", "Meta", "us_stock", "US"),
    Instrument("TSLA", "特斯拉", "us_stock", "US"),
    # 中国资产（美股上市，反映隔夜外资对中国资产的定价）
    Instrument("FXI", "中国大盘股ETF", "china_etf", "US"),
    Instrument("MCHI", "MSCI中国ETF", "china_etf", "US"),
    # 利率、汇率、波动、期货
    Instrument("^TNX", "美债10年期收益率", "macro", "US"),
    Instrument("^IRX", "美债13周期收益率", "macro", "US"),
    Instrument("DX-Y.NYB", "美元指数", "macro", "US"),
    Instrument("CNY=X", "美元/人民币", "macro", "US"),
    Instrument("HKD=X", "美元/港元", "macro", "US"),
    Instrument("GC=F", "黄金期货", "macro", "US"),
    Instrument("^VIX", "VIX", "macro", "US"),
    Instrument("NQ=F", "纳指期货", "macro", "US"),
    Instrument("ES=F", "标普期货", "macro", "US"),
]

MARKET_BY_SYMBOL = {inst.symbol: inst.market for inst in UNIVERSE}
