"""配置加载：config.toml、portfolio.toml 和 .env，读进来就做类型校验。"""
from __future__ import annotations

import os
import tomllib
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(os.environ.get("INVEST_AGENT_ROOT") or Path(__file__).resolve().parent.parent)


def load_env(root: Path = ROOT) -> None:
    """把 .env 里还没设置的变量补进环境（KEY=VALUE，每行一条）。密钥只放 .env，不进配置表。"""
    path = root / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Profile(_Base):
    markets: list[str] = ["CN", "HK", "US"]
    mode: str = "advisory"
    use_cases: list[str] = []
    portfolio_style: str = ""
    base_currency: str = "CNY"


class Direction(_Base):
    id: str
    name: str
    style: Literal["offensive", "defensive"] = "offensive"
    status: Literal["active", "watchlist", "inactive"] = "active"
    markets: list[str] = []
    risk_factors: list[str] = []
    max_weight: float | None = None
    watchpoints: list[str] = []
    notes: str = ""
    proxies: dict[str, list[str]] = {}
    trailing: list[float] | None = None  # 方向专属回撤线 [复核, 减半, 退出]；缺省用全局 direction_rules

    @field_validator("trailing")
    @classmethod
    def _check_trailing(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and (len(value) != 3 or any(v >= 0 for v in value) or not value[0] > value[1] > value[2]):
            raise ValueError("trailing 需要 3 个绝对值递增的负数：[复核, 减半, 退出]，如 [-0.15, -0.22, -0.30]")
        return value


class LadderStep(_Base):
    drawdown: float
    max_invested: float
    action: str = "advise_reduce"


class DirectionRules(_Base):
    trailing_lookback_days: int = 60
    trailing_review: float = -0.10
    trailing_halve: float = -0.15
    trailing_exit: float = -0.20
    near_high: float = -0.05  # 距 60 日高点在这个范围内
    hot_20d: float = 0.10  # 且 20 日涨幅超过这个值 → 高位区（追涨拦截）

    def lines_for(self, direction: "Direction") -> tuple[float, float, float]:
        """该方向生效的回撤线（复核, 减半, 退出）：方向的 trailing 覆盖优先，否则全局默认。

        分档背景（2026-12-28）：统一百分比线对不同波动率资产含义不同——对高波动主题，
        全局线落在其正常波动带内、常年触发（警报疲劳）；对低波动资产反而是真信号。"""
        if direction.trailing:
            return tuple(direction.trailing)  # type: ignore[return-value]
        return self.trailing_review, self.trailing_halve, self.trailing_exit


class Rotation(_Base):
    min_days_between: int = 10
    max_turnover: float = 0.30


class EntryExit(_Base):
    scale_batches: int = 3
    max_single_trade: float = 0.10
    otc_order_cutoff: str = "15:00"
    otc_min_holding_days: int = 7


class RiskPolicy(_Base):
    status: str = "draft"
    invested_band: tuple[float, float] = (0.50, 0.90)
    offensive_cap: float = 0.70
    defensive_floor: float = 0.10
    portfolio_drawdown_ladder: list[LadderStep] = []
    direction_rules: DirectionRules = Field(default_factory=DirectionRules)
    rotation: Rotation = Field(default_factory=Rotation)
    entry_exit: EntryExit = Field(default_factory=EntryExit)


class Expert(_Base):
    id: str
    name: str = ""
    focus: str = ""


class ScoutCandidate(_Base):
    code: str
    name: str = ""
    bucket: str = ""


class Scout(_Base):
    enabled: bool = True
    every_n_trading_days: int = 5
    correlation_threshold: float = 0.70
    lookback_days: int = 60
    candidates: list[ScoutCandidate] = []


class Job(_Base):
    id: str
    name: str = ""
    schedule: str | None = None
    deadline: str | None = None
    purpose: str = ""
    code_steps: list[str] = []
    experts: list[str] = []
    notify: list[str] = []
    enabled: bool = True
    interval_minutes: int | None = None


class NotifyChannel(_Base):
    enabled: bool = False
    provider: str | None = None
    redact_amounts: bool = True
    from_addr: str | None = Field(default=None, alias="from")
    to: list[str] = []


class Notify(_Base):
    always_send: bool = True
    channels: dict[str, NotifyChannel] = {}


class Workflows(_Base):
    timezone: str = "Asia/Shanghai"
    jobs: list[Job] = []


class LLM(_Base):
    model_name: str = Field(default="", alias="model")
    base_url: str = ""
    # responses 是 SDK 的默认；服务商只实现了 /chat/completions 时才需要改成 chat_completions
    api: Literal["responses", "chat_completions"] = "responses"


class Settings(_Base):
    profile: Profile = Field(default_factory=Profile)
    directions: list[Direction] = []
    risk_policy: RiskPolicy = Field(default_factory=RiskPolicy)
    experts: list[Expert] = []
    scout: Scout = Field(default_factory=Scout)
    workflows: Workflows = Field(default_factory=Workflows)
    notify: Notify = Field(default_factory=Notify)
    llm: LLM = Field(default_factory=LLM)
    root: Path = ROOT

    def direction(self, direction_id: str) -> Direction | None:
        return next((d for d in self.directions if d.id == direction_id), None)

    def job(self, job_id: str) -> Job | None:
        return next((j for j in self.workflows.jobs if j.id == job_id), None)

    def expert(self, expert_id: str) -> Expert | None:
        return next((e for e in self.experts if e.id == expert_id), None)

    def tracked_directions(self) -> list[Direction]:
        """配置表里参与的方向：active 和 watchlist。"""
        return [d for d in self.directions if d.status in ("active", "watchlist")]


def active_directions(settings: Settings, portfolio: Portfolio) -> list[Direction]:
    """持仓驱动：有持仓的方向才进日常分析（买入即激活，不看 status）。

    录了持仓时零持仓的方向一律静音——不再每天用代理标的分析、给建议，只在
    报告备注里点名，由瞭望员定期从外面补充视野。还没录持仓时退回
    tracked_directions 按代理标的分析（新用户看的就是配置表里关注的方向）。
    """
    held = {h.direction for h in portfolio.holdings if h.direction}
    if held:
        return [d for d in settings.directions if d.id in held]
    return settings.tracked_directions()


# ---------- 持仓 ----------


class Holding(_Base):
    ticker: str
    name: str = ""
    alias: str = ""  # 简称（如 大摩 / 嘉实 / 黄金）：报告和对话里优先用，接地校验也认它
    market: str = ""
    direction: str = ""
    type: Literal["etf", "otc"] = "etf"
    shares: float | None = None
    cost: float | None = None
    weight: float | None = None  # 占总资产的比例；没填时按 市值 / 总资产 计算
    purchase_date: date | None = None
    dca: "DcaPlan | None" = None  # 定投计划


class DcaPlan(_Base):
    kind: Literal["fixed", "smart"] = "fixed"  # fixed 固定金额；smart 涨跌幅模式（低于成本多投，倍率 0.5–2）
    schedule: str = "daily"  # daily / friday
    amount: float = 0.0  # 约定基准金额（元）


class Trade(_Base):
    date: date
    ticker: str
    side: Literal["buy", "sell"]
    shares: float
    price: float
    note: str = ""


class Account(_Base):
    base_currency: str = "CNY"
    invested_ratio: float | None = None
    total_equity: float | None = None
    cash: float | None = None


class Portfolio(_Base):
    as_of: date | None = None
    account: Account = Field(default_factory=Account)
    holdings: list[Holding] = []
    trades: list[Trade] = []


Holding.model_rebuild()  # 解析 dca 的前向引用


def load_settings(root: Path = ROOT) -> Settings:
    # 新克隆还没有个人配置时用示例配置兜底，开箱即可跑（含测试）；正式使用请复制为 config.toml 再改
    path = root / "config.toml"
    if not path.exists():
        path = root / "config.example.toml"
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return Settings.model_validate({**data, "root": root})


def load_portfolio(root: Path = ROOT) -> Portfolio:
    path = root / "portfolio.toml"
    if not path.exists():
        return Portfolio()
    with path.open("rb") as fh:
        return Portfolio.model_validate(tomllib.load(fh))
