# invest_agent 演进路线图

> 2026-12-25 制定。目标：从"后台批处理 + 邮件推送"演进为"数据有地基、交互有平台"的个人投资系统。
> 铁律不变：**数字归代码，解读归模型**——web 层只做展示和录入，不碰计算与风控否决权。

## 总览

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| P0 | 用起来：`invest chat` 交互问答（已存在） | ✅ 可用 |
| P1 | 数据层：SQLite 承接持仓/交易/运行记录 + `invest stats` | 待开工 |
| P2 | 管理平台：`invest web`（仪表盘/图表/录入/网页对话） | 待开工 |
| P3 | 多档案：`--profile` 目录隔离（不做账号体系） | 可选 |

依赖关系：P2 的每一屏数据都来自 P1，所以 **P1 先行**。

---

## P1 · 数据层（SQLite）

### 动机

portfolio.toml 的交易记录只增不减、journal/ 检索统计只能翻 JSON、web 平台需要可编辑的数据源。
纯配置（方向/规则/专家/流程）**留在 TOML**：低频改动、需要注释、git diff 有价值。

### 存储边界

| 数据 | 归宿 | 说明 |
| --- | --- | --- |
| 方向、风控规则、专家、流程时间表 | TOML（不动） | 人是第一编辑者 |
| 持仓、交易、定投计划与执行 | SQLite | 高频追加、要统计、web 要编辑 |
| 运行记录（现 journal/*.json） | SQLite | 建议质量回测、历史曲线的数据源 |
| 报告 md/html、净值缓存 | 文件系统（不动） | 本来就是文件形态 |

### 新模块 `invest_agent/store.py`

SQLite（WAL 模式，单文件 `invest.db`，标准库 sqlite3，零服务零运维；图形查看用 DB Browser for SQLite）。

```sql
CREATE TABLE meta        (key TEXT PRIMARY KEY, value TEXT);            -- schema_version 等
CREATE TABLE account     (id INTEGER PRIMARY KEY CHECK (id=1),
                          base_currency TEXT, total_equity REAL, cash REAL, invested_ratio REAL);
CREATE TABLE holdings    (ticker TEXT PRIMARY KEY, name TEXT, alias TEXT, direction TEXT,
                          type TEXT, market TEXT, shares REAL, cost REAL,
                          nav REAL, nav_date TEXT, updated_at TEXT);
CREATE TABLE trades      (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, ticker TEXT,
                          side TEXT CHECK (side IN ('buy','sell')), shares REAL, price REAL,
                          note TEXT, created_at TEXT);
CREATE TABLE dca_plans   (ticker TEXT PRIMARY KEY REFERENCES holdings(ticker),
                          kind TEXT CHECK (kind IN ('fixed','smart')), schedule TEXT, amount REAL);
CREATE TABLE dca_log     (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, ticker TEXT,
                          amount REAL, multiplier REAL, dev REAL, note TEXT);   -- 实际执行记录
CREATE TABLE runs        (id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT, date TEXT,
                          generated_at TEXT, llm_used INTEGER, version TEXT, headline TEXT,
                          model_usage TEXT,      -- JSON：token 用量
                          payload TEXT);         -- JSON：完整结构化结果（专家原始输出在内）
CREATE TABLE advice_log  (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER REFERENCES runs(id),
                          target TEXT, action TEXT, size TEXT, basis TEXT, counter_view TEXT,
                          outcome TEXT);         -- 建议质量回测：次日该方向涨跌 + 是否验证
```

### 关键设计

1. **无缝换底**：`config.load_portfolio()` 改为从 store 读（返回同样的 `Portfolio` 对象）——
   rules/workflows/dca 等消费方**零改动**。这是现有分层的红利。
2. **journal.record() 双写过渡**：先 SQLite + 文件双写一个版本，验证后停写文件（reports/ 的 md 不受影响）。
3. **迁移命令** `invest migrate`：portfolio.toml + journal/*.json 一次性导入；幂等（按日期+时刻去重）；
   迁移后 TOML 保留为备份不再作为数据源。
4. **写入路径**：`invest trade add / invest holding set / invest dca ...`——终端里的最小编辑命令，
   同时也是 web 录入接口的底层。
5. **并发**：WAL 模式下多读单写足够（schedule 常驻 + 手动 run + web 同时在也不会互锁）。

### `invest stats` v1（数据层的第一份回报）

- **建议质量**：每条历史减仓/退出建议 vs 次日方向净值变动 → 分动作类型的胜率与平均规避跌幅
- **方向盈亏**：按桶聚合 `shares × (nav − cost)`，含已实现部分（trades）
- **定投统计**：各计划累计投入 vs 当前市值、smart 倍率的历史分布

### 里程碑与验收

| # | 内容 | 验收 |
| --- | --- | --- |
| 1.1 | store.py + schema + `:memory:` 单测 | 表结构测试全绿 |
| 1.2 | `invest migrate`（幂等） | 真实 portfolio.toml + journal 导入后 `invest check` 结果与迁移前一致 |
| 1.3 | load_portfolio 换底 + journal 双写 | 全部现有测试不改动即通过 |
| 1.4 | `invest trade/holding/dca` 编辑命令 | 增删改查 + 校验（方向存在性、日期格式） |
| 1.5 | `invest stats` | 三张统计表输出；对拍一次手工计算 |
| 1.6 | 停止 journal 文件写入，README 更新 | 历史可从 SQLite 完整读回 |

---

## P2 · 管理平台（`invest web`）

### 形态

FastAPI + **无构建步骤**的单页静态前端（原生 JS + ECharts CDN，不用 npm/React 工具链）。
只监听 `127.0.0.1`，单用户本机使用，**不做登录**（不暴露到局域网；要暴露再加鉴权）。

### 页面与 API

| 页面 | API | 数据源 |
| --- | --- | --- |
| 仪表盘 | `GET /api/dashboard` | 实时快照：方向×触发线距离、大盘状态、今日结论、规则触发表 |
| 图表 | `GET /api/directions/{id}/history?days=N` | 净值缓存 → 净值/回撤曲线；runs → 触发线历史 |
| 持仓交易 | `GET/POST /api/holdings` `GET/POST /api/trades` | P1 的 store（网页录入替代手编 TOML） |
| 运行历史 | `GET /api/runs?job=&days=` | runs 表：报告浏览、专家原始输出查看 |
| 对话 | `POST /api/chat`（SSE 流式） | 复用 experts + context；会话历史存 SQLite |
| 统计 | `GET /api/stats` | P1 的三张统计 |

### 里程碑与验收

| # | 内容 | 验收 |
| --- | --- | --- |
| 2.1 | FastAPI 骨架 + 静态壳 + 仪表盘 | `invest web` 打开能看到今日触发距离 |
| 2.2 | 方向历史图表 | 六个方向的回撤曲线 + 触发线横线叠加 |
| 2.3 | 持仓/交易网页录入 | 网页记一笔交易 → `invest check` 立即反映 |
| 2.4 | 运行历史浏览器 | 翻任意一天的报告与专家原始输出 |
| 2.5 | 网页对话（SSE） | 流式回答；会话可延续；Scripted 模型可离线测 |
| 2.6 | 统计页 + 移动端适配收尾 | 手机浏览器打开不炸版 |

测试策略：httpx TestClient + Scripted 模型替身，全部离线（延续本项目的可测试性传统）。

---

## P3 · 多档案（可选，需要时半天）

`invest --profile <name> run ...` → 数据根目录切到 `~/.invest-agent/<name>/`（config/portfolio/db/journal 各自独立）。
默认不传 profile 时行为不变（当前项目目录）。**不做账号体系**：单机工具，目录隔离已覆盖"给朋友试用"的场景。

## 明确不做的事（防过度设计）

- 账号/权限体系（单用户本机）
- 云同步、多端（数据在本机，备份 = 复制 invest.db）
- React/Vue 构建链（单人维护不动前端工程化）
- WebSocket（SSE 已够流式，且更简单）
- 把方向/规则配置搬进数据库（TOML 的注释与 git diff 是特性不是缺陷）
