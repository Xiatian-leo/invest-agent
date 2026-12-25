"""诊断脚本：单独跑一次复盘官，打印它的结构化输出。用法 .venv/bin/python scripts/diag_reviewer.py"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import set_tracing_disabled

from invest_agent import llm
from invest_agent.config import load_env, load_portfolio, load_settings
from invest_agent.experts import agent
from invest_agent.market.metrics import analyze
from invest_agent.market.snapshot import Snapshot, collect_instruments
from invest_agent.rules import evaluate
from invest_agent.workflows import compare_section, context_block, direction_section, rules_table, tape_table

set_tracing_disabled(True)
ROOT = Path(__file__).resolve().parent.parent


async def main() -> int:
    settings = load_settings(ROOT)
    load_env(ROOT)  # 和 CLI 一样：先补 .env 再配模型
    portfolio = load_portfolio(ROOT)
    snapshot = Snapshot.load(ROOT / "data/snapshot.json")
    llm.configure(settings)
    an = analyze(settings, portfolio, snapshot, instruments=collect_instruments(settings, portfolio))
    rules = evaluate(settings, portfolio, an, an.now)
    prompt = (
        f"{context_block(settings, portfolio, an)}\n\n【今天的预期与结果】\n{compare_section(settings, an, an.now)}"
        f"\n\n【行情数据】\n{tape_table(an)}\n\n{direction_section(an, settings)}\n\n{rules_table(rules)}"
    )
    reviewer = agent("reviewer", settings, "after_close_review", model=llm.model_name(settings))
    from agents import Runner

    result = await Runner.run(reviewer, prompt, max_turns=2)
    print("== 原始输出 ==")
    print(json.dumps(result.final_output.model_dump(), ensure_ascii=False, indent=2))
    return 0


raise SystemExit(asyncio.run(main()))
