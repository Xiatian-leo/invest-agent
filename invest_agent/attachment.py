"""报告附件：markdown → HTML。

用 markdown-it-py（成熟转换库，不走模型，零 API 成本）。样式写成内联 <style> +
每个元素带 style 属性两种都上：部分邮件客户端（QQ 邮箱网页版）会剥 <style> 块。

重点标注（收件人扫一眼就知道该看什么）：
- 动作（退出/减仓/买入/持有）、规则状态（已触发/注意）、触发线（退出线/减半线已触发）
  换成警示色块；"正常"绿字弱化；
- 涨跌数字列（当日/5日/20日/对照列）按 A 股惯例红涨绿跌；回撤列恒为负、不染；
- 整段纯加粗的段落（结论行、"驱动因素"这类小节标签）升为小标题样式。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from markdown_it import MarkdownIt

from .clock import now_cn
from .config import Settings
from .rules import LEVEL_LABEL, TRIGGERED, WARN
from .workflows import RunResult, TITLES

_MD = MarkdownIt("commonmark").enable("table")

# 内联样式的兜底原则：QQ 邮箱剥 <style> 和 class 属性，所以关键样式双份都给；
# 但一次只能给一份 style 属性——双重替换会把第二份的属性值泄漏成可见文本
#（2026-12-25 playwright 检查发现：所有含长文本列的表格单元格里都夹着 CSS 残片）。
_WIDE_TD = "border:1px solid #e3e6ec;padding:6px 10px;font-variant-numeric:tabular-nums;white-space:normal;min-width:160px;"

# 字体偏小是为了宽表（成员明细 9 列）在手机上不炸版；边框用浅色不喧宾夺主
_CSS = """
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#1a1a1a;
  margin:0;padding:24px;background:#ffffff;}
.wrap{max-width:860px;margin:0 auto;}
h1{font-size:20px;border-bottom:2px solid #d0d4dc;padding-bottom:8px;margin:0 0 16px;}
h2{font-size:16px;margin:24px 0 8px;color:#0f2440;border-left:3px solid #2f5b9c;padding-left:8px;}
p{font-size:13px;line-height:1.7;margin:8px 0;}
blockquote{margin:12px 0;padding:10px 14px;background:#fff7e0;border-left:4px solid #e6a817;font-size:14px;}
blockquote p{font-size:inherit;margin:0;}
hr{border:none;border-top:1px solid #e3e6ec;margin:20px 0 8px;}
.tblwrap{overflow-x:auto;}  /* 宽表在窄屏/邮件预览里横向滚动，不炸版 */
table{border-collapse:collapse;font-size:13px;margin:12px 0;}  /* 不设 max-width：列取自然宽度，超宽交给滚动容器 */
th,td{border:1px solid #e3e6ec;padding:6px 10px;text-align:left;white-space:nowrap;}
th{background:#f4f6fa;font-weight:600;}
td{font-variant-numeric:tabular-nums;}
td.wide{white-space:normal;min-width:160px;}  /* 长文本列（建议动作、理由）换行显示 */
tr:nth-child(even) td{background:#fafbfd;}
.foot{color:#8a93a3;font-size:12px;border-top:1px solid #e3e6ec;margin-top:24px;padding-top:12px;}
"""

# 这几列是长文本：允许换行而不是把表撑出横向滚动
_WRAP_HEADERS = {"建议动作", "说明", "依据", "反方观点", "观察", "解读", "如果", "则", "理由", "watch", "备注"}

_TD_OPEN = re.compile(r"<td\s+style=\"[^\"]*\">")  # 内联样式补完后的 td 开标签

# ---------- 重点标注：邮件里一眼看到该看什么 ----------
# 色块（chip）给"要做的事"：动作、规则状态、触发线；色遵循警示语义，不用红涨绿跌
_CHIP_BASE = "display:inline-block;padding:1px 6px;border-radius:3px;font-weight:700;"
_RED = "background:#fdecea;color:#b91c1c;"      # 退出 / 已触发 / 退出线已触发
_AMBER = "background:#fdf1e3;color:#b45309;"    # 减仓 / 注意 / 减半线已触发
_BLUE = "background:#e8effc;color:#1d4ed8;"     # 买入
_GRAY = "background:#eef1f4;color:#52606d;font-weight:600;"  # 持有（中性，弱化）
_CHIPS = {
    "退出": _RED, "已触发": _RED, "退出线已触发": _RED,
    "减仓": _AMBER, "注意": _AMBER, "减半线已触发": _AMBER,
    "买入": _BLUE, "持有": _GRAY,
}
# 只染字色不加底色：正常（绿字弱化即可）、复核线（轻警示，够不上色块）
_TEXT_STYLES = {"正常": "color:#15803d;", "复核线已触发": "color:#b45309;font-weight:700;"}

# 涨跌数字列：A 股惯例红涨绿跌。回撤类列（距高点等）恒为负，染色只是噪音，不进这个集合
_PCT_HEADERS = {"当日", "5日", "20日", "收盘前涨跌", "现在涨跌"}
_SIGN_UP, _SIGN_DOWN = "#c02626", "#15803d"

_TD_WHOLE = re.compile(r"(<td[^>]*>)(.*?)(</td>)", re.S)
_TD_FIND = re.compile(r"<td[^>]*>.*?</td>", re.S)


def _decorate_td(td_html: str, *, sign_column: bool) -> str:
    """一个单元格的重点标注：整格等于关键词换色块，涨跌列按符号染色，其余不动。"""
    m = _TD_WHOLE.fullmatch(td_html)
    if not m:
        return td_html
    open_tag, content, close = m.groups()
    text = re.sub(r"<[^>]+>", "", content).strip()
    if text in _CHIPS:
        return f'{open_tag}<span style="{_CHIP_BASE}{_CHIPS[text]}">{content}</span>{close}'
    if text in _TEXT_STYLES:
        return f'{open_tag}<span style="{_TEXT_STYLES[text]}">{content}</span>{close}'
    if sign_column and text[:1] in ("+", "-", "−"):
        color = _SIGN_UP if text[0] == "+" else _SIGN_DOWN
        return f'{open_tag}<span style="color:{color};font-weight:600;">{content}</span>{close}'
    return td_html


def _highlight_tables(body: str) -> str:
    """逐表标注：先按表头找出涨跌列（决定哪些列按符号染色），再逐格上色块。"""
    for table in re.findall(r"<table.*?</table>", body, flags=re.S):
        headers = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", table, flags=re.S)]
        sign_cols = {i for i, h in enumerate(headers) if h in _PCT_HEADERS}
        highlighted = table
        for row in re.findall(r"<tr[^>]*>.*?</tr>", table, flags=re.S):
            parts, last = [], 0
            for i, m in enumerate(_TD_FIND.finditer(row)):
                parts.append(row[last:m.start()])
                parts.append(_decorate_td(m.group(0), sign_column=i in sign_cols))
                last = m.end()
            if last:
                new_row = "".join(parts) + row[last:]
                if new_row != row:
                    highlighted = highlighted.replace(row, new_row, 1)
        if highlighted != table:
            body = body.replace(table, highlighted, 1)
    return body


# 整段纯加粗的段落（"驱动因素""今晚关注"这类小节标签）升为小标题样式；
# 结论行走 blockquote（提示框），不在这里处理
_SUBHEAD = "color:#0f2440;font-size:14px;margin:14px 0 6px;letter-spacing:.02em;"


def _bold_paragraphs_as_subheads(body: str) -> str:
    def repl(m: re.Match) -> str:
        if m.group(1):  # blockquote 里的结论行：整体由提示框样式负责，不再套小标题
            return m.group(0)
        return f'<p style="{_SUBHEAD}"><strong>{m.group(2)}</strong></p>'

    return re.sub(r"(<blockquote[^>]*>\s*)?<p><strong>([^<]+)</strong></p>", repl, body)


def _render_body(markdown_text: str) -> str:
    body = _MD.render(markdown_text)
    # 双保险第一步：QQ 邮箱等会剥 <style>，给表格元素补内联样式
    for tag, style in _INLINE.items():
        body = body.replace(f"<{tag}>", f'<{tag} style="{style}">')
    # 第二步：长文本列（建议动作、说明、依据等）换成可换行样式。
    # 整个开标签一起替换，不能只替换 "<td style=" 前缀——那会把旧属性值留在引号外，
    # 泄漏成单元格里的可见文本
    for table in re.findall(r"<table.*?</table>", body, flags=re.S):
        headers = re.findall(r"<th[^>]*>(.*?)</th>", table, flags=re.S)
        if any(h.strip() in _WRAP_HEADERS for h in headers):
            widened = _TD_OPEN.sub(f'<td style="{_WIDE_TD}">', table)
            body = body.replace(table, widened)
    # 第三步：重点标注——动作/触发/规则状态上色块，涨跌列红涨绿跌，纯加粗段落升为小标题
    body = _highlight_tables(body)
    body = _bold_paragraphs_as_subheads(body)
    # 宽表包一层横向滚动容器，窄屏和邮件预览不炸版（QQ 剥 style 时退化为超宽，可接受）
    body = body.replace("<table", '<div class="tblwrap" style="overflow-x:auto;"><table', 999).replace("</table>", "</table></div>", 999)
    return body

_INLINE = {
    "table": "border-collapse:collapse;font-size:13px;margin:12px 0;",
    "th": "border:1px solid #e3e6ec;padding:6px 10px;background:#f4f6fa;text-align:left;font-weight:600;white-space:nowrap;",
    # wide 类的长文本单元格换成可换行内联样式（QQ 邮箱剥 class 属性后的兜底）
    "td": "border:1px solid #e3e6ec;padding:6px 10px;font-variant-numeric:tabular-nums;white-space:nowrap;",
    "h2": "font-size:16px;margin:24px 0 8px;color:#0f2440;border-left:3px solid #2f5b9c;padding-left:8px;",
    # 结论提示框（markdown 的 blockquote）：琥珀底 + 左侧强调条，比普通段落醒目
    "blockquote": "margin:12px 0;padding:10px 14px;background:#fff7e0;border-left:4px solid #e6a817;font-size:14px;",
}


def render_html(markdown_text: str, title: str) -> str:
    """markdown 报告 → 自包含 HTML。长文本列允许换行，宽表可横向滚动。"""
    body = _render_body(markdown_text)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title><style>{_CSS}</style></head>"
        f"<body><div class='wrap'>{body}</div></body></html>"
    )


def attachment_paths(settings: Settings, result: RunResult, report_md_path: Path) -> list[tuple[Path, str, str]]:
    """构造附件列表：(路径, 文件名, MIME 类型)。HTML 由落盘的 markdown 报告转换。"""
    attachments: list[tuple[Path, str, str]] = []
    if not report_md_path.exists():
        return attachments
    day = result.payload.get("date", "")
    stamp = (result.payload.get("generated_at") or "")[11:16].replace(":", "")
    base = f"{result.job_id}-{day}" + (f"-{stamp}" if stamp else "")
    html_path = report_md_path.parent / f"{base}.html"
    title = TITLES.get(result.job_id, result.job_id)
    html_path.write_text(render_html(report_md_path.read_text(encoding="utf-8"), title), encoding="utf-8")
    attachments.append((html_path, f"{base}.html", "text/html"))
    attachments.append((report_md_path, f"{base}.md", "text/markdown"))
    return attachments
