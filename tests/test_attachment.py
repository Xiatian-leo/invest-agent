"""附件：markdown 转 HTML（markdown-it-py，不走模型），随邮件双附件发送。"""
from invest_agent.attachment import attachment_paths, render_html
from invest_agent.workflows import RunResult


def test_render_html_tables_and_headings():
    html = render_html("# 标题\n\n| 方向 | 当日 |\n| --- | --- |\n| 半导体 | +1.0% |\n\n- 备注", "测试")
    assert "<h1>标题</h1>" in html and "<table" in html
    assert "半导体" in html and "+1.0%" in html
    # 内联样式双保险：QQ 邮箱会剥 <style> 块，表格元素要带 style 属性
    assert '<table style=' in html and '<td style=' in html
    assert "<!doctype html><html>" in html  # 自包含文档


def test_wide_columns_do_not_leak_style_as_text():
    """2026-12-25 的事故：长文本列换行处理只替换了 "<td style=" 前缀，
    旧标签的属性值和闭合引号留在原地，泄漏成单元格里的可见文本（playwright 检出）。
    现在整开标签一起替换；泄漏的特征是 td 开标签闭合后紧跟一段裸露的旧属性文本。"""
    html = render_html(
        "| 方向 | 建议动作 |\n| --- | --- |\n| 半导体 | 先减一半；剩余 3 个交易日内收盘未收回复核线则清仓 |\n",
        "测试",
    )
    assert 'white-space:normal;min-width:160px;">半导体' in html  # wide 样式接管
    # 泄漏形态（事故时的真实输出）：…160px;">"border:1px solid …nowrap;">半导体
    assert ';">"border' not in html and '">"border' not in html
    assert html.count('">半导体') == 1  # 单元格里只有一个 "">半导体"：开标签闭合后直接是内容
    # 短文本列不受影响
    html2 = render_html("| 方向 | 当日 |\n| --- | --- |\n| 半导体 | +1.0% |\n", "测试")
    assert 'white-space:nowrap;">半导体' in html2


def test_attachment_paths_writes_html_and_keeps_md(settings, portfolio):
    import asyncio

    from tests.conftest import NOW, fake_snapshot
    from invest_agent.workflows import run_job

    result = asyncio.run(run_job("preclose_advice", settings, portfolio, fake_snapshot(settings, portfolio), use_llm=False, now=NOW))
    day = result.payload["date"]
    md_path = settings.root / "reports" / day / "preclose_advice.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(result.markdown, encoding="utf-8")

    attachments = attachment_paths(settings, result, md_path)
    stamp = (result.payload.get("generated_at") or "")[11:16].replace(":", "")
    expected = f"preclose_advice-{day}" + (f"-{stamp}" if stamp else "")
    names = [item[1] for item in attachments]
    assert names == [f"{expected}.html", f"{expected}.md"]
    assert attachments[0][2] == "text/html" and attachments[1][2] == "text/markdown"
    html = attachments[0][0].read_text(encoding="utf-8")
    assert result.headline in html and "<table" in html  # 完整报告，含规则检查表
    assert md_path.exists()  # markdown 落盘文件保留


def test_send_email_with_attachments(settings, portfolio, monkeypatch, tmp_path):
    import asyncio

    from tests.conftest import NOW, fake_snapshot
    from invest_agent.notify import send_email
    from invest_agent.workflows import run_job

    result = asyncio.run(run_job("preclose_advice", settings, portfolio, fake_snapshot(settings, portfolio), use_llm=False, now=NOW))
    md_path = tmp_path / "preclose_advice.md"
    md_path.write_text(result.markdown, encoding="utf-8")
    settings.notify.channels["email"].enabled = True
    settings.notify.channels["email"].from_addr = "from@example.com"
    settings.notify.channels["email"].to = ["to@example.com"]
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "from@example.com")
    monkeypatch.setenv("SMTP_PASS", "secret")
    report = send_email(settings, result, "", report_md_path=md_path)
    assert not report.ok and "发送失败" in report.detail  # 连不上，但附件流程已被执行且未抛异常
