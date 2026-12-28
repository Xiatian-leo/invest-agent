"""Direction.trailing 校验与 lines_for 的分档解析（2026-12-28 高波动档）。"""
import pytest
from pydantic import ValidationError

from invest_agent.config import Direction, DirectionRules


def test_trailing_override_wins_and_default_falls_back():
    rules = DirectionRules()
    assert rules.lines_for(Direction(id="x", name="X", trailing=[-0.15, -0.22, -0.30])) == (-0.15, -0.22, -0.30)
    assert rules.lines_for(Direction(id="y", name="Y")) == (-0.10, -0.15, -0.20)  # 缺省走全局


@pytest.mark.parametrize(
    "bad",
    [
        [-0.15, -0.22],               # 只有两个
        [-0.15, -0.22, -0.30, -0.40],  # 四个
        [0.15, -0.22, -0.30],         # 正数不是回撤
        [-0.30, -0.22, -0.15],        # 绝对值递减：线挂反了
    ],
)
def test_trailing_override_rejects_bad_values(bad):
    with pytest.raises(ValidationError):
        Direction(id="x", name="X", trailing=bad)
