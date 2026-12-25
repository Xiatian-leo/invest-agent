"""邮件和报告投递。

邮件正文遵守两条约定：先结论、后数据；比整盘报告简略。
完整报告始终落盘到 reports/；邮件发送失败不阻断落盘。
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

from .config import Job, Settings
from .rules import LEVEL_LABEL, RULE_NAMES, TRIGGERED, WARN, RuleResult
from .workflows import RunResult, TITLES

log = logging.getLogger(__name__)

ACTION_LABEL = {"hold": "持有", "buy": "买入", "reduce": "减仓", "exit": "退出"}
TRIGGER_LABEL = {"ok": "正常", "review": "复核线", "halve": "减半线", "exit": "退出线"}

# 正文用纯文本，不用 markdown：邮件客户端不渲染 markdown，表格会变成一堆竖线
INDENT = "　　"  # 全角空格缩进，中文正文里比两个半角空格整齐


@dataclass
class SendReport:
    ok: bool
    detail: str  # 给终端和决策日志看的一句话结果


def _pct(value, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:+.{digits}%}" if value >= 0 else f"{value:.{digits}%}"


def _rules_digest(rules: list[RuleResult]) -> str:
    lines = [f"{RULE_NAMES.get(r.rule_id, r.rule_id)}（{LEVEL_LABEL.get(r.level, r.level)}）：{r.message}" for r in rules if r.level in (WARN, TRIGGERED)]
    if not lines:
        return INDENT + "所有规则正常，无触发。"
    return "\n".join(INDENT + line for line in lines)


def build_email_body(result: RunResult, rules_digest: str) -> str:
    """邮件正文：纯文本、结论先行、数据论证在后。比 reports/ 里的整份报告短。"""
    payload = result.payload
    advisor = payload.get("advisor")
    an_states = payload.get("states") or []
    body: list[str] = [f"【结论】{result.headline}"]

    if result.job_id == "preclose_advice":
        items = payload.get("items") or []
        lines = []
        for item in items:
            action = ACTION_LABEL.get(item.get("action", ""), item.get("action", ""))
            size = f"（{item['size']}）" if item.get("size") else ""
            lines.append(f"{INDENT}· {item.get('target', '')}：{action}{size}——{item.get('basis', '')}")
        if lines:
            body += ["操作建议"] + lines
        counters = [f"{INDENT}· {item['target']}：{item['counter_view']}" for item in items if item.get("counter_view")]
        if counters:
            body += ["反方观点"] + counters
        dca_all = payload.get("dca") or []
        if dca_all:
            due = [d for d in dca_all if d.get("due")]
            if due:
                lines = []
                for d in due:
                    extra = f"（{d['dev']:+.1%} vs 成本，{d['multiplier']:.1f} 倍）" if d.get("kind") == "smart" and d.get("dev") is not None else ""
                    note = f"——{d['note']}" if d.get("note") else ""
                    lines.append(f"{INDENT}· {d['name']}：投 {d['amount']} 元{extra}{note}")
                body += ["今日定投"] + lines
            else:
                body += ["今日定投", INDENT + "今日无到期定投计划。"]
        body.append(f"场外基金 {payload.get('otc_cutoff', '15:00')} 前提交，按当日净值成交。")
    elif result.job_id == "morning_brief" and isinstance(advisor, dict):
        lines = []
        for item in (advisor.get("items") or payload.get("items") or []):
            lines.append(f"{INDENT}· {item.get('target', '')}：如果 {item.get('condition', '')}，则 {item.get('then', '')}")
        if lines:
            body += ["今日计划"] + lines
        watch = advisor.get("watch_tonight") or []
        if watch:
            body += ["今晚关注"] + [f"{INDENT}· {w}" for w in watch]
    elif result.job_id == "after_close_review":
        tomorrow = [item.get("tomorrow", "") for item in (payload.get("items") or []) if item.get("tomorrow")]
        if tomorrow:
            body += ["明天盯"] + [f"{INDENT}· {t}" for t in tomorrow]

    body.append("【数据与论证】")
    regime = payload.get("regime")
    if regime:
        body += ["大盘状态", INDENT + f"{regime.get('label', '')}：{'、'.join(regime.get('components', []))}"]
    lines = []
    for state in an_states:
        chg = "—" if state.get("chg1") is None else _pct(state["chg1"]) + (state.get("chg1_note") or "")
        dd = "—" if state.get("dd60") is None else f"{state['dd60']:.1%}"
        trigger = TRIGGER_LABEL.get(state.get("trigger", "ok"), state.get("trigger", ""))
        lines.append(f"{INDENT}· {state.get('name', '')}：当日 {chg}｜距 60 日高点 {dd}｜{trigger}")
    if lines:
        body += ["方向状态"] + lines
    body += ["规则检查", rules_digest]
    notes = payload.get("notes") or []
    if notes:
        body += ["备注"] + [f"{INDENT}· {n}" for n in notes]
    body += [f"完整报告：reports/{payload.get('date')}/{result.job_id}.md", "以上是辅助建议，不构成投资建议。"]
    return "\n\n".join("\n".join(chunk) for chunk in [body])


def build_email_subject(result: RunResult) -> str:
    title = TITLES.get(result.job_id, result.job_id)
    stamp = (result.payload.get("generated_at") or "")  # 形如 2026-12-24T17:08:33+08:00
    clock = stamp[11:16] if len(stamp) >= 16 else ""
    clock = f"（{clock}）" if clock else ""
    # 结论放进主题，在手机通知栏上就能看到；换行要清掉，邮件头不允许
    headline = " ".join(result.headline.split())
    return f"[{title}] {headline}{clock}"


def _smtp_channel(settings: Settings, force: bool = False):
    channel = settings.notify.channels.get("email")
    if not channel or not channel.from_addr or not channel.to:
        return None
    if not channel.enabled and not force:
        return None
    host = os.environ.get("SMTP_HOST")
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    if not (host and user and password):
        log.warning("邮件通道缺少 .env 的 SMTP 配置：host=%s user=%s", bool(host), bool(user))
        return None
    return channel, host, user, password


def send_email(
    settings: Settings,
    result: RunResult,
    rules_digest: str,
    *,
    force: bool = False,
    report_md_path: Path | None = None,
) -> SendReport:
    """通过 SMTP 发送。force=True 供 invest mail 测试命令用，忽略 enabled 开关。
    report_md_path 提供时把完整报告作为 HTML + MD 双附件（由落盘的 markdown 转换，不走模型）。
    失败返回 ok=False 和原因，不抛异常，不影响报告落盘。"""
    channel = _smtp_channel(settings, force)
    if channel is None:
        return SendReport(False, "邮件通道未启用或凭据不全，未发送")
    channel, host, user, password = channel
    port = int(os.environ.get("SMTP_PORT", "587"))
    message = EmailMessage()
    message["From"] = channel.from_addr  # 发件人用配置里的地址；QQ 要求与登录账号一致
    message["To"] = ", ".join(channel.to)
    message["Subject"] = build_email_subject(result)  # 中文由标准库按 RFC 编码，不要手工折行
    message["Date"] = formatdate(localtime=True)
    message.set_content(build_email_body(result, rules_digest), charset="utf-8")
    # 完整报告同时作为 HTML 正文（multipart/alternative）：QQ 邮箱对 .html 附件只给源码预览，
    # 不点附件也能直接在邮件里看到排版好的完整报告
    if report_md_path is not None and report_md_path.exists():
        try:
            from .attachment import render_html

            title = TITLES.get(result.job_id, result.job_id)
            message.add_alternative(render_html(report_md_path.read_text(encoding="utf-8"), title), subtype="html")
        except Exception as exc:
            log.warning("HTML 正文生成失败（不影响纯文本正文与附件）：%s", exc)
    attachments: list[tuple[Path, str, str]] = []
    if report_md_path is not None:
        from .attachment import attachment_paths  # 延迟导入：只有真要发附件时才转换

        try:
            attachments = attachment_paths(settings, result, report_md_path)
        except Exception as exc:  # 附件失败不阻断正文发送
            log.warning("附件生成失败：%s", exc)
    for path, filename, mime in attachments:
        data = path.read_bytes()
        maintype, subtype = mime.split("/")
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context()) as server:
                server.login(user, password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.starttls(context=ssl.create_default_context())
                server.login(user, password)
                server.send_message(message)
        return SendReport(True, f"已发送到 {', '.join(channel.to)}" + (f"，附件 {len(attachments)} 个" if attachments else ""))
    except Exception as exc:
        log.warning("邮件发送失败：%s", exc)
        return SendReport(False, f"发送失败 {type(exc).__name__}: {str(exc)[:200]}")


class Notifier:
    def __init__(self, settings: Settings):
        self.settings = settings

    def deliver(self, job: Job | None, result: RunResult, *, ignore_deadline: bool = False) -> tuple[Path, SendReport | None]:
        """报告落盘 + 按流程配置的通道发送。返回 (报告路径, 邮件结果或 None)。

        收盘前建议有硬截止：过了 deadline 还没发出去就跳过邮件、只落盘，
        免得 15:00 后邮件才到，用户照着已经过期的建议操作。
        ignore_deadline=True 供手动补跑用（invest run --ignore-deadline）：
        截止保护是给无人值守的定时任务的，人手动触发时由人判断建议是否还有效。
        """
        day = result.payload.get("date")
        path = self.settings.root / "reports" / day / f"{result.job_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(result.markdown, encoding="utf-8")

        email_report = None
        if job is not None and "email" in job.notify:
            if job.deadline and not ignore_deadline and result.payload.get("generated_at", "")[11:16] > job.deadline:
                email_report = SendReport(False, f"已过 {job.deadline} 截止时间，只落盘不发邮件（手动补跑加 --ignore-deadline）")
            else:
                email_report = send_email(self.settings, result, _rules_digest_for(result), report_md_path=path)
        return path, email_report


def _rules_digest_for(result: RunResult) -> str:
    lines = []
    for r in result.payload.get("rules") or []:
        name = RULE_NAMES.get(r.get("rule_id"), r.get("rule_id", ""))
        level = LEVEL_LABEL.get(r.get("level", ""), r.get("level", ""))
        lines.append(f"{name}（{level}）：{r.get('message', '')}")
    if not lines:
        return INDENT + "所有规则正常，无触发。"
    return "\n".join(INDENT + line for line in lines)
