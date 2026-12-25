"""LLM 专家：每位专家是一个 OpenAI Agents SDK 的 Agent，带结构化输出，不带工具。

所有需要的数据由代码算好后放进消息里，专家只做一次回答，延迟和费用都可控。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel
from agents import Agent, Model

from .config import Settings


# ---------- 结构化输出 ----------


class Comment(BaseModel):
    target: str
    view: str


class Implication(BaseModel):
    direction: str
    effect: Literal["正面", "负面", "中性"]
    reason: str


class TapeView(BaseModel):
    summary: str
    points: list[str]


class ThemesView(BaseModel):
    summary: str
    per_direction: list[Comment]


class OverseasView(BaseModel):
    summary: str
    drivers: list[str]
    implications: list[Implication]


class TrendView(BaseModel):
    per_direction: list[Comment]


class RiskView(BaseModel):
    concerns: list[str]


class ReviewView(BaseModel):
    hits: list[str]
    misses: list[str]
    lessons: list[str]


class ScoutComment(BaseModel):
    bucket: str  # 候选类别名，原样照抄数据表里的
    verdict: Literal["candidate", "duplicate", "watch"]  # 值得候选 / 与持仓一回事 / 继续观察
    reason: str


class ScoutOut(BaseModel):
    summary: str
    comments: list[ScoutComment]


class PlanItem(BaseModel):
    target: str
    condition: str
    then: str
    basis: str


class DayPlan(BaseModel):
    headline: str
    items: list[PlanItem]
    watch_tonight: list[str]


class Action(BaseModel):
    target: str
    action: Literal["hold", "buy", "reduce", "exit"]
    size: str
    basis: str
    counter_view: str  # 反方观点：每条非持有建议都必填


class Advice(BaseModel):
    headline: str
    actions: list[Action]
    watch: list[str]


class ReviewSummary(BaseModel):
    headline: str
    tomorrow: list[str]


ANALYSTS = ("overseas", "tape", "themes", "trend", "risk", "scout")
OUTPUT_TYPES = {
    "overseas": OverseasView,
    "tape": TapeView,
    "themes": ThemesView,
    "trend": TrendView,
    "risk": RiskView,
    "reviewer": ReviewView,
    "scout": ScoutOut,
}
ADVISOR_OUTPUT = {
    "morning_brief": DayPlan,
    "preclose_advice": Advice,
    "after_close_review": ReviewSummary,
}


# ---------- 提示词 ----------

RULES = """工作规则：
1. 只使用【行情数据】里出现的数字；不要给出数据里没有的价格或百分比。
2. 本版本没有接入新闻和公告。不要编造涨跌的消息面原因；需要消息面验证的判断，写成"需核实"。
3. 用中文，先结论后理由，每条不超过两句话。
4. 你没有工具，需要的信息都在这条消息里，直接给出结果。
5. 提到方向时，名字必须和【你的情况】里列出的完全一致；只评价这些方向。"""

TASKS = {
    "overseas": "任务：复盘最近一个交易日（隔夜）的美股，说明主要驱动因素，并判断它对每个关注方向是正面、负面还是中性。implications 里每个方向单独一条，direction 原样写【你的情况】里列出的方向名。",
    "tape": "任务：只看 A 股和港股，概括当前盘面的强弱、量能和风格（大盘还是小盘强、成长还是价值强）。",
    "themes": "任务：本版本没有全市场的板块涨跌和资金流向，只能用【行情数据】里各方向的持仓净值与代理标的判断强弱。per_direction 里每个方向单独一条：target 原样写【你的情况】里列出的方向名，view 用一两句话说明它今天是走强还是走弱、是延续还是轮动迹象。不要把几个方向合并成一条，不要推断数据之外的板块。",
    "trend": "任务：趋势指标（均线、回撤、触发线距离）已经由代码算好。per_direction 里每个方向单独一条：target 原样写【你的情况】里列出的方向名，view 用一两句话说明它处在什么阶段、离哪条触发线最近。",
    "risk": "任务：结合规则检查结果和仓位，指出当前最需要防范的 2–3 个风险。否决和仓位上限由代码强制执行，你只负责说清楚原因。",
    "reviewer": "任务：对照今天的早盘计划、收盘前建议和实际收盘结果，找出判断出入最大的地方，以及可能反复出现的系统性偏差。"
                  "每一条都是一句话到两句话的短句，不要写 markdown 标题，不要把整段报告塞进一条；"
                  "每条必须点名数据里出现过的方向名、标的名或规则名（例如“半导体”“通信ETF”“方向回撤线”“总仓位”），"
                  "泛泛而谈的教训、以及数据里没有的内容会被系统丢弃。",
    "scout": "任务：数据表里是候选池的动量、回撤和与当前持仓的相关性（全部由代码算好）。逐行给出判断。"
               "输出要求：(1) 每个类别一条 comments，共 N 条（N = 表的行数，一行不能漏）；"
               "(2) bucket 原样照抄该行“类别”列的值，例如“银行”“医药”“油气”，一个字都不能改，改了会被系统丢弃；"
               "(3) verdict 三选一：candidate（值得进入轮换候选：动量为正、回撤不深、相关性低）、"
               "duplicate（与你现有持仓是一回事：相关性标了（重叠），或逻辑上高度同类）、"
               "watch（暂不明确，继续观察）；(4) reason 一两句话，必须引用该行的具体数字。"
               "summary 用两三句话点出最值得关注的 1-2 个类别和最应该排除的类别，不要说“候选池为空”。",
}

ADVISOR_TASKS = {
    "morning_brief": (
        "任务：把分析师的意见综合成【今日计划】。每一条都必须是'如果…则…'的条件句，"
        "条件只能用数据里出现的价格或百分比（例如'较现价再跌 x%'）。没有触发条件时的默认动作是持有。"
    ),
    "preclose_advice": (
        "任务：给出【收盘前的操作建议】。规则检查是硬约束：某方向已触发减半线或退出线时，"
        "必须给出对应的减仓或退出动作；没有规则触发、盘面也没有明显异常时，默认持有。"
        "每一条非持有建议都必须写明依据和反方观点。"
    ),
    "after_close_review": "任务：把复盘结论收成一段：一句话总结今天，以及明天要盯的最多 3 件事。",
}


def agent(expert_id: str, settings: Settings, job_id: str, model: str | Model | None = None, extra_context: str = "") -> Agent:
    """按 config.toml 里的专家配置构造 Agent。advisor 的输出类型随流程变化。"""
    output_type = ADVISOR_OUTPUT[job_id] if expert_id == "advisor" else OUTPUT_TYPES[expert_id]
    expert = settings.expert(expert_id)
    focus = expert.focus if expert and expert.focus else ""
    name = (expert.name if expert and expert.name else expert_id) if expert_id != "advisor" else "顾问"
    task = ADVISOR_TASKS[job_id] if expert_id == "advisor" else TASKS[expert_id]
    role = f"【角色：{expert_id}】" + (f"【流程：{job_id}】" if expert_id in ("advisor", "reviewer", "scout") else "")
    lines = [role, f"你是{name}。", f"职责：{focus}" if focus else "", task, extra_context, RULES]
    return Agent(
        name=name,
        instructions="\n".join(line for line in lines if line),
        model=model,
        output_type=output_type,
    )
