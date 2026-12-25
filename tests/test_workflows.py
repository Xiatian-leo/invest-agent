import asyncio

from invest_agent.journal import latest
from invest_agent.workflows import run_job
from tests.conftest import NOW, REPLIES, Scripted, dumps, fake_snapshot, route

JOBS = ("morning_brief", "preclose_advice", "after_close_review")


def _run(settings, portfolio, snapshot, job_id, **kwargs):
    return asyncio.run(run_job(job_id, settings, portfolio, snapshot, now=NOW, **kwargs))


def test_three_jobs_with_model(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    model = Scripted(route(REPLIES))
    reports = {job_id: _run(settings, portfolio, snapshot, job_id, model=model) for job_id in JOBS}

    morning, preclose, review = (reports[j] for j in JOBS)
    assert all(r.llm_used for r in reports.values())
    assert all("## 今天怎么说（白话版）" in r.markdown for r in reports.values())  # 三个流程都出白话版
    assert "两市成交" not in morning.markdown  # 早盘关注的是隔夜+方向，不是盘中量能/资金
    assert "关系最直接" in morning.markdown  # 早盘白话有隔夜美股句（SOX 与半导体方向）
    assert "今天先看半导体" in morning.markdown and "## 今日计划" in morning.markdown
    assert "## 盘面解读" in preclose.markdown and "半导体减仓" in preclose.markdown
    # 盘后复盘能看到今天更早的两份记录
    assert "早盘计划" in review.markdown and "收盘前建议" in review.markdown and "## 复盘" in review.markdown
    assert all(r.payload["date"] == "2026-12-24" for r in reports.values())
    assert latest(settings.root, "2026-12-24", "preclose_advice")["headline"] == "半导体减仓"
    assert len(model.prompts) == 4 + 3 + 6  # 早盘 3 分析师+顾问；收盘前 2+1；盘后 3+复盘官+瞭望员+顾问（测试环境无历史 → 瞭望员必触发）


def test_template_mode_needs_no_model(settings, portfolio):
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "preclose_advice", use_llm=False)
    assert not result.llm_used and "模板版" in result.markdown
    assert result.headline == "1 个方向触发回撤线：半导体"
    actions = {item["target"]: item for item in result.payload["items"]}
    assert actions["半导体"]["action"] == "exit"
    assert actions["人形机器人"]["action"] == "hold"
    assert "反方观点" in result.markdown


def test_invalid_model_advice_falls_back_to_template(settings, portfolio):
    replies = dict(REPLIES)
    replies["advisor:preclose_advice"] = dumps({
        "headline": "减仓",
        "actions": [{"target": "半导体", "action": "reduce", "size": "一半", "basis": "触及减半线", "counter_view": ""}],
        "watch": [],
    })
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "preclose_advice", model=Scripted(route(replies)))
    assert result.llm_used  # 分析师的部分保留了
    assert any("顾问的输出不合格" in note and "反方观点" in note for note in result.notes)
    assert "模型版（结论为模板）" in result.markdown
    assert result.headline == "1 个方向触发回撤线：半导体"


def test_triggered_direction_cannot_be_ignored_by_model(settings, portfolio):
    replies = dict(REPLIES)
    replies["advisor:preclose_advice"] = dumps({
        "headline": "都持有",
        "actions": [{"target": "人形机器人", "action": "hold", "size": "", "basis": "未触发", "counter_view": ""}],
        "watch": [],
    })
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "preclose_advice", model=Scripted(route(replies)))
    assert result.llm_used
    actions = {item["target"]: item for item in result.payload["items"]}
    assert actions["半导体"]["action"] == "exit"  # 模型漏了，代码按规则补上
    assert any("已按规则补上" in note for note in result.notes)


def test_template_plan_states_current_trigger_first(settings, portfolio):
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "morning_brief", use_llm=False)
    plan = [(item["target"], item["condition"], item["then"]) for item in result.payload["items"]]
    semi = [row for row in plan if row[0] == "半导体"]
    assert semi[0][1] == "当前已触及退出线（回撤 -36.3%）" and semi[0][2].startswith("先减一半")
    assert semi[1][1] == "以上都没有发生"  # 退出线之后没有更高的档，不能再同时写"减半"
    robot = [row for row in plan if row[0] == "人形机器人"]
    assert len(robot) == 4 and all(row[1].startswith("收盘前较现价再跌") for row in robot[:3])
    assert robot[0][2] == "持有，收盘前复核方向逻辑" and robot[2][2].startswith("先减一半")


def test_comments_that_do_not_match_a_direction_are_dropped(settings, portfolio):
    replies = dict(REPLIES)
    replies["themes"] = dumps({
        "summary": "机器人强。",
        "per_direction": [
            {"target": "强弱排序", "view": "机器人 }, { 半导体"},
            {"target": "人形机器人", "view": "多头排列 }, {\"target\": \"x\"}"},
        ],
    })
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "preclose_advice", model=Scripted(route(replies)))
    assert result.llm_used
    assert any("方向强弱：有 1 条对不上具体方向" in note for note in result.notes)
    assert "强弱排序" not in result.markdown and "}, {" not in result.markdown
    assert "多头排列" in result.markdown
    assert any(note.startswith("模型耗时：") for note in result.notes)


def test_reviewer_hallucinated_points_are_dropped(settings, portfolio):
    replies = dict(REPLIES)
    replies["reviewer:after_close_review"] = dumps({
        "hits": ["半导体按退出线执行是对的", "批发和零售业"],   # 第二条是编造的
        "misses": ["人形机器人的强度被低估"],
        "lessons": ["K系列的热度周期比预期更长"],               # 编造的
    })
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "after_close_review", model=Scripted(route(replies)))
    assert result.llm_used
    assert any("有 2 条内容对不上行情数据" in note for note in result.notes)
    assert "半导体按退出线执行是对的" in result.markdown and "人形机器人的强度被低估" in result.markdown
    assert "批发和零售业" not in result.markdown and "K系列" not in result.markdown


def test_reviewer_markdown_dump_is_dropped(settings, portfolio):
    replies = dict(REPLIES)
    replies["reviewer:after_close_review"] = dumps({
        "hits": [],
        "misses": ["半导体回撤比预期深"],
        "lessons": ["# 复盘结论\n\n" + "半导体今日反弹。" * 80],   # 把整篇报告塞进一条
    })
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "after_close_review", model=Scripted(route(replies)))
    assert result.llm_used
    assert any("过长或夹带残片" in note for note in result.notes)
    assert "复盘结论" not in result.markdown
    assert "半导体回撤比预期深" in result.markdown  # 正常条目保留


def test_postclose_plan_is_flagged_in_compare(settings, portfolio):
    from invest_agent.journal import record
    from invest_agent.market.metrics import analyze
    from invest_agent.market.snapshot import collect_instruments
    from invest_agent.workflows import compare_section

    record(settings.root, {
        "job": "morning_brief", "date": NOW.strftime("%Y-%m-%d"),
        "generated_at": NOW.strftime("%Y-%m-%dT16:17:00+08:00"),
        "headline": "按风控规则生成的条件计划（模板版）", "llm_used": False,
    })
    an = analyze(settings, portfolio, fake_snapshot(settings, portfolio), NOW, collect_instruments(settings, portfolio))
    text = compare_section(settings, an, NOW)
    assert "盘后补跑，对照只做回看" in text


def test_unknown_job_raises(settings, portfolio):
    snapshot = fake_snapshot(settings, portfolio)
    try:
        _run(settings, portfolio, snapshot, "nope")
    except ValueError as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("should raise")


def test_context_block_lists_alias(settings, analysis):
    """别名（大摩 / 嘉实这类简称）要进专家上下文：模型用简称解读才接地。"""
    from invest_agent.config import Account, Holding, Portfolio
    from invest_agent.workflows import context_block

    portfolio = Portfolio(account=Account(invested_ratio=0.8), holdings=[
        Holding(ticker="110022", name="易方达消费行业", alias="消费", direction="semiconductor", type="otc"),
    ])
    text = context_block(settings, portfolio, analysis)
    assert "消费（易方达消费行业，场外基金，方向 半导体）" in text


def test_holdings_overview_leads_the_report(settings):
    """报告最前面是持仓一览：别名 → 方向的映射，按方向分组。"""
    from invest_agent.config import Account, Holding, Portfolio

    portfolio = Portfolio(account=Account(invested_ratio=0.8), holdings=[
        Holding(ticker="110022", name="易方达消费行业", alias="消费", direction="semiconductor", type="otc"),
        Holding(ticker="161725", name="招商中证白酒", alias="白酒", direction="a_share_compute", type="otc"),
    ])
    result = _run(settings, portfolio, fake_snapshot(settings, portfolio), "preclose_advice", use_llm=False)
    assert result.markdown.index("持仓一览") < result.markdown.index("A 股与港股盘面")  # 在最前面
    assert "消费（易方达消费行业）" in result.markdown and "| 半导体 |" in result.markdown
    assert "白酒（招商中证白酒）" in result.markdown and "| A股算力 |" in result.markdown
    # 按方向分组排序：A股算力 在 半导体 之前
    assert result.markdown.index("白酒（招商中证白酒）") < result.markdown.index("消费（易方达消费行业）")
