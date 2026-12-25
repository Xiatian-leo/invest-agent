"""Markdown 排版的小工具。"""
from __future__ import annotations


def pct(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:+.{digits}%}"


def share(value: float | None, digits: int = 0) -> str:
    """不带正负号的百分比，用于仓位。"""
    return "—" if value is None else f"{value:.{digits}%}"


def price(value: float | None) -> str:
    if value is None:
        return "—"
    magnitude = abs(value)
    if magnitude >= 1000:
        return f"{value:,.1f}"
    if magnitude >= 1:
        return f"{value:.2f}"
    return f"{value:.3f}"


def table(headers: list[str], rows: list[list]) -> str:
    if not rows:
        return "（暂无数据）"
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join([" --- "] * len(headers)) + "|"]
    lines += ["| " + " | ".join("—" if cell is None else str(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def bullets(items) -> str:
    return "\n".join(f"- {item}" for item in items)


def h2(title: str, body: str) -> str:
    return f"## {title}\n\n{body.strip()}\n"
