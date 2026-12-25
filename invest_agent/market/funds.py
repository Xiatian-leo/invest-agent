"""场外基金净值：从天天基金的接口拉取，合成 Yahoo 格式的 Series，供指标层使用。

场外基金在 Yahoo 上没有行情，方向分析原本只能用代理标的；这个模块让
"按持仓计算"对场外基金真正生效。净值是 T+1 确认的（QDII 再晚一天），
序列按自然日存，指标层按交易日口径使用。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

from ..clock import CN
from .yahoo import Series

log = logging.getLogger(__name__)

API = "http://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={page}&pageSize=100"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "http://fundf10.eastmoney.com/"}
PAGE_SIZE = 20   # 实测：接口忽略 pageSize 参数，固定每页 20 行（2026-12-25 探测）
MIN_ROWS = 260   # 首次拉取的目标行数：够算 250 日回撤；dd60_15d_min 要 61 根


def _fetch_history(code: str, cached_latest: str = "", min_rows: int = MIN_ROWS) -> list[tuple[str, float]]:
    """净值历史，最新在前。

    cached_latest 给了就只补增量：翻到与缓存接上为止，不重翻旧页。
    首次拉取翻到 min_rows 行或翻完为止（新基金历史不足属正常）。
    """
    rows: list[tuple[str, float]] = []
    for page in range(1, 31):
        try:
            request = urllib.request.Request(API.format(code=code, page=page), headers=HEADERS)
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.load(response)
        except Exception as exc:
            log.warning("基金 %s 第 %d 页净值拉取失败：%s", code, page, exc)
            break
        batch = (data.get("Data") or {}).get("LSJZList") or []
        if not batch:
            break
        page_rows = [(row["FSRQ"], float(row["DWJZ"])) for row in batch if row.get("DWJZ")]
        rows.extend(page_rows)
        if cached_latest and any(day <= cached_latest for day, _ in page_rows):
            break  # 已与缓存接上，更旧的页缓存里都有
        if not cached_latest and (len(rows) >= min_rows or len(rows) >= (data.get("TotalCount") or 0) or len(page_rows) < PAGE_SIZE):
            break
        time.sleep(0.3)
    return rows


def load_nav_history(root: Path, codes: list[str], *, refresh: bool = True) -> dict[str, list[tuple[str, float]]]:
    """净值历史：优先用 data/nav/history.json 缓存；refresh=True 时逐只增量补新。

    只拉新页：翻到与缓存接上为止。返回顺序统一为"最新在前"（与接口一致），
    日期字段做真值校验。写回时保留这次没用的代码的旧缓存，避免多次运行互相冲掉。
    """
    path = root / "data" / "nav" / "history.json"
    cached: dict[str, list] = {}
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = {}
    today = date.today().isoformat()
    out: dict[str, list[tuple[str, float]]] = {}
    for code in codes:
        rows = [tuple(item) for item in cached.get(code, [])]
        rows.sort(key=lambda item: item[0], reverse=True)  # 统一最新在前，调用点不用猜顺序
        latest = rows[0][0] if rows else ""
        if refresh and (not rows or latest < today):
            # 缓存行数不够（早期版本每页 20 行只拉到 60–80 根，算不了 250 日回撤）就整段重拉补齐
            short = len(rows) < MIN_ROWS
            fresh = _fetch_history(code, cached_latest="" if short else latest)
            if fresh and (not rows or fresh[0][0] >= rows[0][0]):
                # fresh 翻到与缓存接上：新页 + 缓存里更旧的部分；没接上（比如接口只给了旧页）就保留缓存
                oldest_fresh = fresh[-1][0]
                rows = fresh + [row for row in rows if row[0] < oldest_fresh]
                rows.sort(key=lambda item: item[0], reverse=True)
        out[code] = rows
    cached.update(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
    return out


def series_from_nav(code: str, name: str, rows: list[tuple[str, float]]) -> Series:
    """净值序列 → Yahoo Series 格式。times 用当日 15:00（A 股收盘口径）。

    rows 按 load_nav_history 的约定"最新在前"；Series 与 Yahoo 一致按时间升序，
    最后一根才是最新净值——不反过来会把 9 月的旧净值当成现价（2026-12-24 的
    反序事故就是这么来的）。chg1 写 None，让指标层用相邻两根收盘相减
    （净值没有缺日问题，QDII 隔日更新时相邻相减恰好等价于跨两日的真实涨跌）。
    """
    rows = list(reversed(rows))  # 时间升序，末尾最新
    closes = [value for _, value in rows]
    stamps = [int(datetime.fromisoformat(f"{day}T15:00:00").replace(tzinfo=CN).timestamp()) for day, _ in rows]
    return Series(
        symbol=code, name=name, currency="CNY", timezone="Asia/Shanghai",
        times=stamps, close=closes, price=closes[-1] if closes else None,
        chg1=None, market_time=stamps[-1] if stamps else None,
    )
