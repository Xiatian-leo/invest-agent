"""记交易：买入按金额换份额（金额 ÷ 确认净值），卖出按份额。

口径（2026-12-27 与你确认）：[[trades]] 一律以份数为准；统计仓位时用 份额 × 净值 转成金额。
本模块负责换算与落盘——追加 trades、同步对应持仓的 shares / 加权摊薄成本、更新 as_of；
改写时保留 portfolio.toml 里的注释。"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from .market.funds import load_nav_history


def latest_nav(root: Path, ticker: str) -> tuple[float, str] | None:
    """缓存里该基金的最新净值（只读缓存，不联网）。返回 (净值, 净值日期)，无缓存返回 None。"""
    rows = load_nav_history(root, [ticker], refresh=False).get(ticker) or []
    if not rows:
        return None
    return float(rows[0][1]), rows[0][0]


def _fmt(value: float, dp: int = 2) -> str:
    """按文件风格输出数字：定点后去掉尾零（4693.00 → 4693，2.2729 → 2.2729）。"""
    text = f"{value:.{dp}f}".rstrip("0").rstrip(".")
    return text or "0"


def _find_holding(lines: list[str], ticker: str) -> tuple[int, int] | None:
    """定位 ticker 对应的 [[holdings]] 段（含其 [holdings.dca] 子表）的行号范围。"""
    starts = [i for i, ln in enumerate(lines) if ln.strip() == "[[holdings]]"]
    trade_top = next((i for i, ln in enumerate(lines) if ln.strip() == "[[trades]]"), len(lines))
    for n, start in enumerate(starts):
        end = min(starts[n + 1] if n + 1 < len(starts) else len(lines), trade_top)
        for ln in lines[start:end]:
            m = re.match(r'\s*ticker\s*=\s*"([^"]+)"', ln)
            if m and m.group(1) == ticker:
                return start, end
    return None


def _set_value(lines: list[str], start: int, end: int, key: str, value: float, dp: int) -> bool:
    """只替换 key 行的数值，行尾注释与换行符原样保留（keepends 切的行，$ 不含 \\n）。"""
    pattern = re.compile(rf"^(\s*{key}\s*=\s*)[-\d.]+(.*)$")
    for i in range(start, end):
        m = pattern.match(lines[i])
        if m:
            lines[i] = f"{m.group(1)}{_fmt(value, dp)}{m.group(2)}{lines[i][m.end():]}"
            return True
    return False


def _apply(root: Path, ticker: str, side: str, shares: float, price: float, day: date, note: str) -> dict:
    path = root / "portfolio.toml"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    span = _find_holding(lines, ticker)
    if span is None:
        raise ValueError(f"portfolio.toml 里没有 {ticker} 的 [[holdings]] 段，先录入持仓再记交易。")
    start, end = span
    block = "".join(lines[start:end])

    def get_num(key: str) -> float | None:
        m = re.search(rf"^\s*{key}\s*=\s*([-\d.]+)", block, re.M)
        return float(m.group(1)) if m else None

    old_shares = get_num("shares")
    if old_shares is None:
        raise ValueError(f"{ticker} 的持仓段缺 shares，先补上再记交易。")
    old_cost = get_num("cost")
    if side == "buy":
        total = old_shares + shares
        new_cost = (old_shares * (old_cost if old_cost is not None else price) + shares * price) / total
    else:
        if shares > old_shares + 1e-9:
            raise ValueError(f"卖出 {shares:g} 份超过持仓 {old_shares:g} 份。")
        total = old_shares - shares
        new_cost = old_cost  # 卖出按比例结转成本，成本价不变
    _set_value(lines, start, end, "shares", total, 2)
    if new_cost is not None:
        _set_value(lines, start, end, "cost", new_cost, 4)
    for i, ln in enumerate(lines):  # as_of 跟着这笔交易的日期走
        m = re.match(r"^(\s*as_of\s*=\s*)\d{4}-\d{2}-\d{2}(.*)$", ln)
        if m:
            lines[i] = f"{m.group(1)}{day.isoformat()}{m.group(2)}{ln[m.end():]}"
            break
    if not text.endswith("\n"):
        lines.append("\n")
    note_line = f'\nnote = "{note}"' if note else ""
    lines.append(
        f"\n[[trades]]\ndate = {day.isoformat()}\nticker = \"{ticker}\"\n"
        f"side = \"{side}\"\nshares = {_fmt(shares)}\nprice = {_fmt(price, 4)}{note_line}\n"
    )
    path.write_text("".join(lines), encoding="utf-8")
    return {"shares": total, "cost": new_cost, "trade_shares": shares, "price": price}


def record_buy(root: Path, ticker: str, amount: float, price: float, day: date, note: str = "") -> dict:
    """记买入：份额 = 金额 ÷ 成交价（场外基金 = 确认净值），持仓份额相加、成本按金额加权。"""
    if amount <= 0 or price <= 0:
        raise ValueError("金额和净值都要是正数。")
    shares = round(amount / price, 2)
    return _apply(root, ticker, "buy", shares, price, day, note or f"买入 {amount:g} 元 ÷ 净值 {price:g}")


def record_sell(root: Path, ticker: str, shares: float, price: float, day: date, note: str = "") -> dict:
    """记卖出：按份额减持仓，成本价不变（按比例结转）。"""
    if shares <= 0 or price <= 0:
        raise ValueError("份额和净值都要是正数。")
    return _apply(root, ticker, "sell", shares, price, day, note)
