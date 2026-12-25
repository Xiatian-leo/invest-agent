"""板块资金流向与两市量能：东方财富 push2 接口，白话版章节的素材。

- 行业主力净流入/净流出排名（clist，fs=m:90+t:2，按 f62 排序）
- 两市当日成交额（ulist，上证+深证 f6 合计）。20 日均量靠每次盘后复盘时
  把当日值追加到 data/flow/turnover.json 攒出来——push2his 的历史 K 线
  接口在本机网络环境静默断连（2026-12-25 实测），不依赖任何历史接口。

网络失败一律返回 None，调用方跳过对应段落，不拖垮报告（与净值补数同一哲学）。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ..clock import CN

log = logging.getLogger(__name__)

BASE = "http://push2.eastmoney.com/api/qt"
UT = "fa5fd1943c7b386f172d6893dbfba10b"  # 公共 token（akshare 同款）
HEADERS = {"User-Agent": "Mozilla/5.0"}

# 方向 id → 行业板块关键词：资金榜条目名里含这些词就算"和这个方向有关"。
# 关键词从粗到细匹配板块名（东财行业板块名如"半导体""通信设备""电力行业"）。
DIRECTION_KEYWORDS: dict[str, list[str]] = {
    "semiconductor": ["半导体", "芯片", "电子", "光刻"],
    "a_share_compute": ["通信", "软件", "算力", "服务器", "光模块", "计算机", "IT"],
    "adv_manufacturing": ["机械", "机器人", "装备", "自动化", "军工"],
    "power_utilities": ["电力", "公用", "电网"],
    "defensive_funds": ["黄金", "贵金属"],
    # overseas_tech 投的是美股/港股，和 A 股板块资金无关，不映射
}

MIN_HISTORY = 5   # 攒够这几天才开始给"放量/缩量"结论，之前只报当日额
WINDOW = 20       # 均量窗口


@dataclass
class SectorFlow:
    name: str
    change: float  # 当日涨跌（%）
    net: float     # 主力净流入（元；负数 = 流出）


@dataclass
class Turnover:
    today: float            # 当日两市成交额（元）
    avg20: float | None     # 近 WINDOW 个交易日的均量（历史不足 MIN_HISTORY 天时为 None）
    ratio: float | None     # 今日 / 均量 - 1
    history_days: int       # 已积累的历史天数（不含今天）


def _get(url: str) -> dict | None:
    # 东财 push2 偶发 502（2026-12-25 实测：同一接口间隔数分钟一次通一次挂），退避重试一次
    for attempt in (1, 2):
        try:
            request = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.load(response)
            return data if data.get("rc") == 0 else None
        except Exception as exc:
            if attempt == 2:
                log.warning("东财接口拉取失败（重试后放弃）：%s", exc)
                return None
            time.sleep(0.5)


def fetch_sector_flows(top_n: int = 5) -> tuple[list[SectorFlow], list[SectorFlow]] | None:
    """行业板块主力净流入前 N / 净流出前 N。两边都拿不到才算失败。"""
    inflow, outflow = [], []
    for order, target in ((1, inflow), (0, outflow)):
        url = (
            f"{BASE}/clist/get?pn=1&pz={top_n}&po={order}&np=1&fltt=2&invt=2&fid=f62"
            f"&fs=m:90+t:2&ut={UT}&fields=f14,f62,f3"
        )
        rows = ((_get(url) or {}).get("data") or {}).get("diff") or []
        target.extend(SectorFlow(str(r["f14"]), float(r["f3"]), float(r["f62"])) for r in rows)
    if not inflow and not outflow:
        return None
    return inflow, outflow


def fetch_turnover_today() -> float | None:
    """两市（上证 + 深证）当日成交额（元）。"""
    url = f"{BASE}/ulist.np/get?ut={UT}&fltt=2&fields=f12,f14,f6&secids=1.000001,0.399001"
    rows = ((_get(url) or {}).get("data") or {}).get("diff") or []
    amounts = [float(r["f6"]) for r in rows if r.get("f6")]
    return sum(amounts) if len(amounts) == 2 else None


def market_turnover(root: Path, today: date | None = None, *, persist: bool = True) -> Turnover | None:
    """当日成交额 + 自积累的均量。

    persist=True（盘后复盘用）把当日值写进 data/flow/turnover.json，同日
    重复运行覆盖同一个键，幂等；persist=False（盘中跑的报告用）只读不写，
    免得 14:45 的半日量污染均量历史。
    """
    amount = fetch_turnover_today()
    if amount is None:
        return None
    today = today or datetime.now(CN).date()
    path = root / "data" / "flow" / "turnover.json"
    history: dict[str, float] = {}
    try:
        if path.exists():
            history = {k: float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
    except Exception as exc:
        log.warning("量能历史缓存读取失败（%s），按空历史处理", exc)
    past = sorted((day, value) for day, value in history.items() if day < today.isoformat())[-WINDOW:]
    if persist:
        history[today.isoformat()] = amount
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(dict(sorted(history.items())), indent=1), encoding="utf-8")
        except Exception as exc:
            log.warning("量能历史写入失败：%s", exc)
    if len(past) >= MIN_HISTORY:
        avg = sum(value for _, value in past) / len(past)
        return Turnover(amount, avg, amount / avg - 1, len(past))
    return Turnover(amount, None, None, len(past))


def fmt_amount(yuan: float) -> str:
    """元 → 万亿 / 亿，自适应量级（板块资金用亿，两市总额常用万亿）。"""
    if abs(yuan) >= 1e12:
        return f"{yuan / 1e12:.2f} 万亿"
    if abs(yuan) >= 1e8:
        return f"{yuan / 1e8:.0f} 亿"
    return f"{yuan / 1e4:.0f} 万"
