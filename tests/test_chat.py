"""交互问答的挂载逻辑：不联网、不调真实模型。

2026-12-25 的 KeyError 事故：ANALYSTS 加了 "scout" 后 chat 启动即崩（DESCRIPTIONS 没这个键）。
这条路径当时没有任何测试——chat 是全项目唯一没被脚本模型替身覆盖的模型入口。
"""
import pytest

from invest_agent.chat import CHAT_EXCLUDED, DESCRIPTIONS, _chat_analysts
from invest_agent.experts import ANALYSTS


def test_chat_analysts_exclude_scout_and_cover_every_description():
    """挂载清单 = ANALYSTS - 排除名单；每个挂载的专家都必须有工具描述。"""
    analysts = _chat_analysts()
    assert "scout" in ANALYSTS and "scout" in CHAT_EXCLUDED  # scout 在 ANALYSTS 里（盘后复盘用）
    assert "scout" not in analysts  # 但不挂到 chat：候选池数据表喂不进通用工具
    assert analysts == [e for e in ANALYSTS if e not in CHAT_EXCLUDED]
    assert all(e in DESCRIPTIONS for e in analysts)


def test_missing_description_fails_with_expert_names(monkeypatch):
    """以后再往 ANALYSTS 加专家而忘了配描述：启动时报清楚名字，而不是裸 KeyError。"""
    monkeypatch.setattr("invest_agent.chat.ANALYSTS", (*ANALYSTS, "macro"))
    with pytest.raises(ValueError, match="macro"):
        _chat_analysts()
