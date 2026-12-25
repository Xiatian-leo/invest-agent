"""报告附件：markdown → HTML。

用 markdown-it-py（成熟转换库，不走模型，零 API 成本）。样式写成内联 <style> +
每个元素带 style 属性两种都上：部分邮件客户端（QQ 邮箱网页版）会剥 <style> 块。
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
_WIDE_TD = "border:1px solid #e3e6ec;padding:5px 8px;font-variant-numeric:tabular-nums;white-space:normal;min-width:160px;"

# 字体偏小是为了宽表（成员明细 9 列）在手机上不炸版；边框用浅色不喧宾夺主
_CSS = """
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#1a1a1a;
  margin:0;padding:24px;background:#ffffff;}
.wrap{max-width:860px;margin:0 auto;}
h1{font-size:20px;border-bottom:2px solid #d0d4dc;padding-bottom:8px;margin:0 0 16px;}
h2{font-size:16px;margin:24px 0 8px;color:#0f2440;}
p{font-size:13px;line-height:1.7;margin:8px 0;}
.tblwrap{overflow-x:auto;}  /* 宽表在窄屏/邮件预览里横向滚动，不炸版 */
table{border-collapse:collapse;font-size:12px;margin:12px 0;max-width:100%;}
th,td{border:1px solid #e3e6ec;padding:5px 8px;text-align:left;white-space:nowrap;}
th{background:#f4f6fa;font-weight:600;}
td{font-variant-numeric:tabular-nums;}
td.wide{white-space:normal;min-width:160px;}  /* 长文本列（建议动作、理由）换行显示 */
tr:nth-child(even) td{background:#fafbfd;}
.foot{color:#8a93a3;font-size:12px;border-top:1px solid #e3e6ec;margin-top:24px;padding-top:12px;}
"""

# 这几列是长文本：允许换行而不是把表撑出横向滚动
_WRAP_HEADERS = {"建议动作", "说明", "依据", "反方观点", "观察", "解读", "如果", "则", "理由", "watch", "备注"}

_TD_OPEN = re.compile(r"<td\s+style=\"[^\"]*\">")  # 内联样式补完后的 td 开标签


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
    # 宽表包一层横向滚动容器，窄屏和邮件预览不炸版（QQ 剥 style 时退化为超宽，可接受）
    body = body.replace("<table", '<div class="tblwrap" style="overflow-x:auto;"><table', 999).replace("</table>", "</table></div>", 999)
    return body

_INLINE = {
    "table": "border-collapse:collapse;font-size:12px;margin:12px 0;max-width:100%;",
    "th": "border:1px solid #e3e6ec;padding:5px 8px;background:#f4f6fa;text-align:left;font-weight:600;",
    # wide 类的长文本单元格换成可换行内联样式（QQ 邮箱剥 class 属性后的兜底）
    "td": "border:1px solid #e3e6ec;padding:5px 8px;font-variant-numeric:tabular-nums;white-space:nowrap;",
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
