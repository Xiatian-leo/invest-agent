from agents import OpenAIProvider, set_default_openai_api

from invest_agent import llm
from invest_agent.config import LLM, load_settings


def _model_class() -> str:
    return type(OpenAIProvider().get_model("some-model")).__name__


def test_configure_follows_selected_api(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    try:
        base = load_settings().model_copy(update={"llm": LLM(base_url="https://example.invalid/v1", api="responses")})
        ready, status = llm.configure(base)
        assert ready and "Responses API" in status
        assert _model_class() == "OpenAIResponsesModel"  # 不再因为配了 base_url 就强制 Chat Completions

        ready, status = llm.configure(base.model_copy(update={"llm": LLM(base_url="https://example.invalid/v1", api="chat_completions")}))
        assert ready and "Chat Completions" in status
        assert _model_class() == "OpenAIChatCompletionsModel"

        no_key = base.model_copy(update={"llm": LLM(base_url="https://example.invalid/v1")})
        monkeypatch.delenv("LLM_API_KEY")
        assert llm.configure(no_key) == (False, "config.toml 配置了 llm.base_url，但没有 LLM_API_KEY（或 OPENAI_API_KEY）")
        assert llm.configure(base.model_copy(update={"llm": LLM()})) == (False, "没有找到 OPENAI_API_KEY（或 LLM_API_KEY + llm.base_url）")
    finally:
        set_default_openai_api("responses")


def test_model_name_falls_back_to_environment(monkeypatch):
    settings = load_settings()
    monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "env-model")
    assert llm.model_name(settings.model_copy(update={"llm": LLM()})) == "env-model"
    assert llm.model_name(settings.model_copy(update={"llm": LLM(model="cfg-model")})) == "cfg-model"
