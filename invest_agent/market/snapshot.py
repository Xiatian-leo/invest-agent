"""行情快照：一次把所有标的取完，后面的规则和专家都只读这一份。"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

from ..clock import CN
from ..config import Portfolio, Settings, active_directions
from .universe import ALIASES, UNIVERSE, Instrument, market_of
from .yahoo import HEADERS, Series, fetch_series

log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    generated_at: str
    series: dict[str, Series] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "generated_at": self.generated_at,
            "series": {symbol: series.to_dict() for symbol, series in self.series.items()},
            "errors": dict(self.errors),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        return cls(
            generated_at=data.get("generated_at", ""),
            series={symbol: Series.from_dict(item) for symbol, item in (data.get("series") or {}).items()},
            errors=dict(data.get("errors") or {}),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Snapshot":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def collect_instruments(settings: Settings, portfolio: Portfolio) -> dict[str, Instrument]:
    """汇总要取数的标的：指数及其 ETF 代理、分析中方向的代理、持仓（场外基金走净值层）。

    分析中方向 = active_directions（持仓驱动；零持仓的方向连代理标的也不取，
    省请求也省得数据混进大盘宽度）。
    """
    out: dict[str, Instrument] = {}
    for inst in UNIVERSE:
        out[inst.symbol] = Instrument(**inst.__dict__)
    for inst in list(out.values()):
        if inst.proxy:
            out.setdefault(inst.proxy, Instrument(inst.proxy, ALIASES.get(inst.proxy, inst.proxy), "index_proxy", market_of(inst.proxy)))
    for direction in active_directions(settings, portfolio):
        for symbols in direction.proxies.values():
            for symbol in symbols:
                inst = out.setdefault(
                    symbol, Instrument(symbol, ALIASES.get(symbol, ""), "direction_proxy", market_of(symbol))
                )
                if direction.id not in inst.directions:
                    inst.directions.append(direction.id)
    for holding in portfolio.holdings:
        inst = out.setdefault(
            holding.ticker, Instrument(holding.ticker, holding.name or "", "holding", market_of(holding.ticker))
        )
        if holding.name:
            inst.name = holding.name
    return out


def attach_fund_nav(instruments: dict[str, Instrument], snapshot: "Snapshot", root) -> int:
    """给持仓里的场外基金补上净值序列（Yahoo 没有它们的行情）。返回补上的数量。

    只在持仓明细里出现、且 Yahoo 取数失败的标的才需要补。
    """
    otc = [
        inst for inst in instruments.values()
        if inst.group == "holding" and inst.symbol in snapshot.errors and len(inst.symbol) == 6
    ]
    if not otc:
        return 0
    from .funds import load_nav_history, series_from_nav  # 延迟导入：只有真需要时才联网

    history = load_nav_history(root, [inst.symbol for inst in otc])
    added = 0
    for inst in otc:
        rows = history.get(inst.symbol) or []
        if len(rows) >= 30:
            snapshot.series[inst.symbol] = series_from_nav(inst.symbol, inst.name, rows)
            snapshot.errors.pop(inst.symbol, None)
            added += 1
    if added:
        snapshot.generated_at = datetime.now(CN).isoformat(timespec="seconds")
    return added


def build_snapshot(instruments: dict[str, Instrument], workers: int = 6, *, root=None, portfolio: Portfolio | None = None) -> Snapshot:
    snapshot = Snapshot(generated_at=datetime.now(CN).isoformat(timespec="seconds"))
    with httpx.Client(headers=HEADERS, limits=httpx.Limits(max_connections=workers)) as client:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_series, symbol, client): symbol for symbol in instruments}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    snapshot.series[symbol] = future.result()
                except Exception as exc:
                    snapshot.errors[symbol] = str(exc)
                    log.warning("取数失败 %s: %s", symbol, exc)

    for symbol, series in snapshot.series.items():
        inst = instruments.get(symbol)
        # 中文名优先；方向代理和持仓如果 Yahoo 给了更完整的名字就用它的
        fallback = series.name if inst and inst.group in ("direction_proxy", "holding") else (inst.name if inst else "")
        series.name = ALIASES.get(symbol) or fallback or series.name or symbol
    if root is not None:
        added = attach_fund_nav(instruments, snapshot, root)  # 场外基金 Yahoo 没有行情，从净值接口补
        if added:
            log.info("场外基金净值：补上 %d 只", added)
    return snapshot
