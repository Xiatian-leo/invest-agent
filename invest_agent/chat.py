"""交互问答：顾问带着几位分析师（以工具形式挂载），回答盘面和方向上的问题。需要模型。"""
from __future__ import annotations

from agents import Agent, Model, Runner

from .config import Portfolio, Settings
from .experts import ANALYSTS, RULES, agent
from .market.metrics import analyze
from .market.snapshot import collect_instruments
from .rules import evaluate
from .workflows import context_block, direction_section, overseas_table, rules_table, tape_table

DESCRIPTIONS = {
    "overseas": "隔夜美股复盘及其对各方向的影响",
    "tape": "A 股和港股盘面的强弱、量能与风格",
    "themes": "各方向今天是走强还是走弱",
    "trend": "各方向的趋势阶段和触发线距离",
    "risk": "当前最需要防范的风险",
}
# 瞭望员不挂在 chat 里：它的判断需要候选池数据表（相关性/动量），通用 digest 喂不出有用结论
CHAT_EXCLUDED = {"scout"}


def _chat_analysts() -> list[str]:
    """chat 可挂载的分析师。缺描述的专家启动即报清楚名字，而不是裸 KeyError。"""
    missing = [e for e in ANALYSTS if e not in CHAT_EXCLUDED and e not in DESCRIPTIONS]
    if missing:
        raise ValueError(f"这些分析师没有 chat 工具描述（invest_agent/chat.py 的 DESCRIPTIONS）：{'、'.join(missing)}")
    return [e for e in ANALYSTS if e not in CHAT_EXCLUDED]


async def chat_loop(settings: Settings, portfolio: Portfolio, snapshot, model: str | Model | None = None) -> None:
    an = analyze(settings, portfolio, snapshot, instruments=collect_instruments(settings, portfolio))
    rules = evaluate(settings, portfolio, an, an.now)
    context = context_block(settings, portfolio, an)
    digest = "【最新行情】\n" + "\n\n".join(
        [overseas_table(an), tape_table(an), direction_section(an, settings), rules_table(rules)]
    )
    experts = {
        expert_id: agent(expert_id, settings, "preclose_advice", model, extra_context=f"{context}\n\n{digest}")
        for expert_id in _chat_analysts()
    }
    lead = Agent(
        name="顾问",
        instructions="\n".join([
            "你是投资顾问，回答用户关于自己持仓、盘面和方向的问题。",
            context,
            digest,
            "需要更细的判断时调用分析师；行情数字以【最新行情】为准。",
            RULES,
        ]),
        model=model,
        tools=[
            experts[expert_id].as_tool(tool_name=f"{expert_id}_analyst", tool_description=DESCRIPTIONS[expert_id])
            for expert_id in _chat_analysts()
        ],
    )

    print("直接输入问题，exit 退出。")
    history: list = []
    while True:
        try:
            user = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user:
            continue
        if user.lower() in {"exit", "quit", "q", "退出"}:
            break
        history.append({"role": "user", "content": user})
        try:
            result = await Runner.run(lead, history, max_turns=6)
            history = result.to_input_list()
            print(f"\n顾问> {result.final_output}")
        except Exception as exc:
            history.pop()
            print(f"\n顾问> 这一轮没有回答成功：{type(exc).__name__}: {exc}")
