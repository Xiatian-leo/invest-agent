"""邮件正文格式：结论先行 + 简版数据；SMTP 发送失败不影响报告落盘。"""
from invest_agent.config import load_settings, load_portfolio
from invest_agent.notify import (
    Notifier,
    SendReport,
    build_email_body,
    build_email_subject,
    send_email,
)
from invest_agent.workflows import RunResult, run_job
from tests.conftest import NOW, fake_snapshot


def _result(settings, portfolio, job_id="preclose_advice", *, now=NOW) -> RunResult:
    import asyncio

    snapshot = fake_snapshot(settings, portfolio)
    return asyncio.run(run_job(job_id, settings, portfolio, snapshot, use_llm=False, now=now))


def test_email_body_conclusion_first(settings, portfolio):
    result = _result(settings, portfolio)
    body = build_email_body(result, "所有规则正常，无触发。")
    assert body.index("【结论】") < body.index("【数据与论证】")  # 结论在前
    assert result.headline in body.split("【数据与论证】")[0]  # 标题结论出现在论证之前
    # 纯文本，不带 markdown 记号：表格竖线、标题井号、加粗星号都不出现
    assert "| ---" not in body and "##" not in body and "**" not in body
    assert "方向状态" in body and "规则检查" in body
    assert len(body) < len(result.markdown)
    # 状态是中文，不是枚举
    assert "退出线" in body


def test_email_subject_carries_the_conclusion(settings, portfolio):
    result = _result(settings, portfolio)
    subject = build_email_subject(result)
    assert subject.startswith("[收盘前建议]") and result.headline in subject
    assert not any(c in subject for c in "\r\n")  # 邮件头不允许换行


def test_send_email_without_credentials_does_nothing(settings, portfolio, monkeypatch):
    for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"):
        monkeypatch.delenv(name, raising=False)
    settings.notify.channels["email"].enabled = True
    result = _result(settings, portfolio)
    report = send_email(settings, result, "")
    assert not report.ok and "凭据不全" in report.detail


def test_send_email_disabled_channel(settings, portfolio):
    result = _result(settings, portfolio)
    report = send_email(settings, result, "")
    assert not report.ok and "未启用" in report.detail


def test_smtp_failure_is_reported_not_raised(settings, portfolio, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "from@example.com")
    monkeypatch.setenv("SMTP_PASS", "secret")
    settings.notify.channels["email"].enabled = True
    settings.notify.channels["email"].from_addr = "from@example.com"
    settings.notify.channels["email"].to = ["to@example.com"]
    result = _result(settings, portfolio)
    try:
        report = send_email(settings, result, "")
    except Exception as exc:  # 任何异常都算失败：发送环节不允许把报告流程打断
        import pytest

        pytest.fail(f"send_email raised {type(exc).__name__}: {exc}")
    assert not report.ok and "发送失败" in report.detail  # 连不上时给出原因，而不是抛异常


def test_email_carries_html_alternative_body(settings, portfolio, tmp_path, monkeypatch):
    """完整报告以 multipart/alternative 的 HTML 正文发出：QQ 邮箱附件只给源码预览的问题。"""
    md_path = tmp_path / "preclose_advice.md"
    md_path.write_text("# 收盘前建议\n\n| 方向 | 当日 |\n| --- | --- |\n| 半导体 | +1% |\n", encoding="utf-8")
    settings.notify.channels["email"].enabled = True
    settings.notify.channels["email"].from_addr = "from@example.com"
    settings.notify.channels["email"].to = ["to@example.com"]
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "from@example.com")
    monkeypatch.setenv("SMTP_PASS", "secret")
    result = _result(settings, portfolio)

    # 拦截 send_message 捕获邮件实体；假 SMTP 不联网
    captured = {}

    class FakeServer:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            pass

        def send_message(self, msg, **kw):
            captured["msg"] = msg

    import invest_agent.notify as notify_mod

    monkeypatch.setattr(notify_mod.smtplib, "SMTP", lambda *a, **kw: FakeServer())
    send_email(settings, result, "", report_md_path=md_path)

    msg = captured.get("msg")
    assert msg is not None
    # 顶层是 multipart/mixed（有附件）；alternative 是 mixed 的第一个子部分
    assert msg.get_content_type() == "multipart/mixed"
    alternative = msg.get_payload()[0]
    assert alternative.get_content_type() == "multipart/alternative"
    parts = alternative.get_payload()
    assert parts[0].get_content_type() == "text/plain"
    assert parts[1].get_content_type() == "text/html"
    assert "<table" in parts[1].get_content()  # 完整报告的表格真的在 HTML 正文里
    attachments = [p.get_filename() for p in msg.iter_attachments()]
    assert any(n and n.endswith(".html") for n in attachments) and any(n and n.endswith(".md") for n in attachments)


def test_preclose_email_is_skipped_after_deadline(settings, portfolio):
    """收盘前建议过了 14:55：报告照常落盘，但不再发邮件。"""
    import asyncio
    from datetime import datetime

    from invest_agent.clock import CN

    job = settings.job("preclose_advice")
    late = datetime(2026, 12, 24, 14, 58, tzinfo=CN)
    result = _result(settings, portfolio, now=late)
    notifier = Notifier(settings)
    path, email_report = notifier.deliver(job, result)
    assert path.exists()
    assert email_report is not None and "截止时间" in email_report.detail


def test_deadline_override_ignores_cutoff(settings, portfolio, monkeypatch):
    """--ignore-deadline：过点了也尝试发送——截止保护给无人值守任务，手动补跑由人判断。"""
    from datetime import datetime

    from invest_agent.clock import CN

    for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"):
        monkeypatch.delenv(name, raising=False)
    settings.notify.channels["email"].enabled = True
    job = settings.job("preclose_advice")
    late = datetime(2026, 12, 24, 14, 58, tzinfo=CN)
    result = _result(settings, portfolio, now=late)
    _, email_report = Notifier(settings).deliver(job, result, ignore_deadline=True)
    assert email_report is not None and "凭据" in email_report.detail  # 尝试过发送，不是被截止拦下


def test_preclose_email_sent_before_deadline(settings, portfolio, monkeypatch):
    import asyncio
    from datetime import datetime

    from invest_agent.clock import CN

    for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"):
        monkeypatch.delenv(name, raising=False)
    settings.notify.channels["email"].enabled = True
    job = settings.job("preclose_advice")
    result = _result(settings, portfolio, now=NOW)  # 14:30，早于 14:55 截止
    notifier = Notifier(settings)
    path, email_report = notifier.deliver(job, result)
    assert path.exists()
    assert email_report is not None and not email_report.ok and "凭据" in email_report.detail  # 尝试过发送
