"""模型接入。

默认走 OpenAI；也可以指向任何兼容 OpenAI 的第三方接口（config.toml 的 [llm] base_url）。
接口协议默认 Responses（SDK 的默认，服务商支持时官方也推荐它）；服务商只有 /chat/completions 时，
在 [llm] api 里改成 chat_completions。密钥只从环境变量读（建议放 .env）。
"""
from __future__ import annotations

import asyncio
import os

from openai import AsyncOpenAI
from agents import Agent, Runner, set_default_openai_api, set_default_openai_client, set_default_openai_key, set_tracing_disabled

from .config import Settings

API_LABEL = {"responses": "Responses API", "chat_completions": "Chat Completions"}


def configure(settings: Settings) -> tuple[bool, str]:
    """配置全局默认模型接入，返回 (是否可用, 说明)。"""
    # tracing 会把提示词上传到 OpenAI 平台；默认关掉，确认需要再用 INVEST_TRACING=1 打开
    tracing = os.environ.get("INVEST_TRACING") == "1"
    set_tracing_disabled(not tracing)

    key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if settings.llm.base_url:
        if not key:
            return False, "config.toml 配置了 llm.base_url，但没有 LLM_API_KEY（或 OPENAI_API_KEY）"
        set_default_openai_client(AsyncOpenAI(base_url=settings.llm.base_url, api_key=key), use_for_tracing=tracing)
        where = f"自定义接口 {settings.llm.base_url}"
    elif os.environ.get("OPENAI_API_KEY"):
        set_default_openai_key(os.environ["OPENAI_API_KEY"], use_for_tracing=tracing)
        where = "OpenAI"
    else:
        return False, "没有找到 OPENAI_API_KEY（或 LLM_API_KEY + llm.base_url）"
    set_default_openai_api(settings.llm.api)
    return True, f"{where}，协议 {API_LABEL[settings.llm.api]}"


def model_name(settings: Settings) -> str | None:
    """没配置就返回 None，SDK 会用它内置的默认模型。"""
    return settings.llm.model_name or os.environ.get("OPENAI_DEFAULT_MODEL") or None


async def ping(model: str | None, timeout: float = 30.0) -> str:
    """用当前配置发一条最短的消息，确认接口、密钥和模型名都可用。失败会抛异常。"""
    agent = Agent(name="连通性检查", instructions="只回复两个字母：OK", model=model)
    result = await asyncio.wait_for(Runner.run(agent, "ping", max_turns=1), timeout)
    return str(result.final_output).strip()
