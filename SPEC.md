# SPEC — `token-billing` Hermes 插件（实现契约）

> 本文件是实现契约（contract）。`token-billing/` 下的代码、`tests/` 下的测试、`README.md` 与
> `docs/` 下的文档都必须与本文一致。若实现需要偏离本文，先改本文再改代码。

## 1. 目标（用户需求）

在 Hermes Agent 中实现一个通用插件 `token-billing`：

1. **单次用量跟踪**：每一轮对话结束后，在助手回复末尾追加本次请求的用量与费用
   （输入 / 缓存命中 / 输出 token，以及按价格计算出的合计费用）。一次对话包含多轮
   tool-calling 循环，footer 必须汇总**整轮所有 provider 请求**的用量。
2. **高峰 / 错峰计费区分**：按东八区（Asia/Shanghai）时段计价。错峰时段为
   22:00–次日 08:00，其余为忙时（高峰）。默认模型 `deepseek-v4.1-flash` 的价格
   （每百万 token，人民币）：
   - 错峰：输入 ¥1，缓存命中 ¥0.1，输出 ¥4
   - 高峰：输入 ¥2，缓存命中 ¥0.2，输出 ¥8
   价格必须可通过配置覆盖，并支持多模型。
3. **每日 00:00 自动统计前一天**的总 token 数与总费用。
4. **月度统计**：每月最后一天 23:59 做一次整月统计，并在月切换后补统计（幂等）。
5. **手动查询**：斜杠命令 `/billing ...`、CLI `hermes token-billing ...`、以及一个供模型调用的
   `billing_report` 工具。

费用币种默认人民币（CNY），单位展示为 `¥`；数据结构中字段名带 `_cny` 后缀。

## 2. 交付目录结构

本插件自包含在 `token-billing/` 一个目录里（代码、清单、文档、契约、测试、脚本同目录）。
拷整个目录到 `~/.hermes/plugins/` 即可；Hermes 只读 `plugin.yaml` 与 `__init__.py`，
`tests/`、`scripts/`、`docs/` 不影响加载。

```
token-billing/
├── plugin.yaml
├── __init__.py               # register(ctx) 入口
├── paths.py
├── tzutil.py
├── config.py
├── pricing.py
├── ledger.py
├── tracker.py
├── footer.py
├── reports.py
├── scheduler.py
├── plugin.py                 # 插件运行时对象 + hook 回调
├── commands.py
├── cli.py
├── schemas.py
├── tools.py
├── SPEC.md                   # 本文件（实现契约）
├── README.md                 # 中文主文档
├── README.en.md              # 英文文档
├── docs/
│   ├── USAGE.md              # 安装 / 使用 / 命令
│   ├── CONFIG.md             # 全部配置项
│   └── PRICING.md            # 价格表与时段规则
├── tests/                    # unittest 套件
│   ├── harness.py
│   └── test_*.py
└── scripts/
    └── smoke_test.py         # 手工端到端冒烟
```

插件目录名 `token-billing` 含连字符，因此**内部模块必须使用相对导入**
（`from . import config`），测试通过 `tests/harness.py` 用 importlib 以合法包名加载。

## 3. Hermes 接口约定（来自官方文档）

- 插件清单 `plugin.yaml` 位于 `~/.hermes/plugins/token-billing/plugin.yaml`（扁平布局）；
  用户通过 `plugins.enabled: [token-billing]` 启用。
- `__init__.py` 必须导出 `register(ctx)`，`register()` 在启动时调用一次，崩溃则插件禁用。
- Hook 回调一律接受 `**kwargs`，异常必须自行吞掉（fail-open），并 `logging` 记录。
- 使用 hook：
  - `pre_llm_call(session_id, turn_id, model, platform, ...)` → 标记当前轮开始。
  - `post_api_request(session_id, turn_id, api_request_id, model, provider, usage,
    started_at, ended_at, ...)` → 主循环每次 provider 成功请求，累计用量并写入账本。
  - `post_auxiliary_call(aux_task, session_id, task_id, api_request_id, model, provider,
    usage, error, streaming, ...)` → 辅助调用（起标题/压缩等），只记账，不进 footer。
  - `transform_llm_output(response_text, session_id, model, platform, **kwargs)` →
    返回追加了 footer 的新文本；返回 `None` 表示不改。
  - `on_session_end` / `on_session_finalize` → 清理内存轮次状态。
- 状态持久化：使用插件私有数据目录。优先 `plugins.plugin_storage.plugin_data_dir("token-billing")`，
  导入失败时回退到 `$HERMES_HOME|~/.hermes/plugin-data/token-billing`；测试用环境变量
  `HERMES_TOKEN_BILLING_DATA_DIR` 覆盖。**绝不写入插件安装目录。**
- 斜杠命令：`ctx.register_command(name, handler, description=...)`，handler 接收原始字符串，返回字符串。
- CLI 子命令：`ctx.register_cli_command(name="token-billing", help=..., setup_fn=..., handler_fn=...)`。
- 工具：`ctx.register_tool(name="billing_report", toolset="token_billing", schema=..., handler=...)`，
  handler 返回 JSON 字符串，签名 `(args: dict, **kwargs)`。
- 配置：`ctx.get_config("footer", default=None)` 等。所有配置读取必须可失败降级到默认值。
- 插件清单声明 `provides_hooks`、`provides_tools` 与 `provides_middleware`；`config_schema` 声明可在
  Desktop 设置页编辑的键。
- **清单字段以生产版 Hermes 的 validate 为准**（v0.22.2 实测）：
  - `hermes plugins validate <dir>` 会逐项比对「已注册 vs 已声明」，`register_middleware` 注册的
    `llm_request` **必须**出现在 `provides_middleware` 里，否则报
    「undeclared middleware registered」并判定 validation failed（插件仍能加载，但进不了目录）。
  - 该版本的 `_KNOWN_MANIFEST_FIELDS` **不认识 `provides_middleware`**，会打一条 WARNING
    「unknown manifest field(s) ignored」。这是上游的已知不对称（校验器要求声明、清单解析器不认识）；
    保留字段是正确取舍——validate 通过比少一条日志重要。`manifest_version: 2` 会让这条警告升级为
    WARNING（v1 清单只在 DEBUG 打印），因此清单**不声明 `manifest_version`**，保持 v1 兼容。
  - 不要在清单里写 `manifest_version` 以外的新版字段；新增配置一律走 `config_schema` 的 `dict` 段描述。

## 4. 配置契约（`config.py`）

`DEFAULTS` 为完整默认配置 dict（深合并用户覆盖）：

```python
DEFAULTS = {
  "enabled": True,
  "currency": "CNY",
  "footer": {
    "enabled": True,
    "language": "zh",            # zh | en
    "style": "compact",          # compact | detailed
    "separator": "———",
    "show_cache": True,
    "show_tier": True,
    "show_cumulative_today": True,
    "template": None,            # None = 内置模板；非 None 时用 str.format 占位符
  },
  "pricing": {
    "timezone": "Asia/Shanghai",
    "off_peak_start": "22:00",
    "off_peak_end": "08:00",
    "tier_labels": {},            # 覆盖时段标签，如 {"peak":"忙时","off_peak":"闲时"}；空 = 用语言内置标签
    "default_model": None,       # 未匹配模型的兜底价格 key；None = 不估价
    "models": {
      "deepseek-v4.1-flash": {
        "display_name": "DeepSeek-V4.1-flash",
        "currency": "CNY",
        "unit": 1000000,
        "match": ["deepseek-v4.1-flash", "deepseek-v4.1-flash-1017", "deepseek-v4.1"],
        "peak":     {"input": 2.0, "cache_read": 0.2, "output": 8.0},
        "off_peak": {"input": 1.0, "cache_read": 0.1, "output": 4.0},
      }
    },
  },
  "tracking": {
    "include_auxiliary": True,
    "dedupe_by_request_id": True,
    "session_summary_in_footer": True,
    "strip_footer_from_history": True,
  },
  "scheduler": {
    "enabled": True,
    "daily_time": "00:00",       # 每日统计触发点（本地时区）
    "monthly_time": "23:59",     # 月末统计触发点
    "catch_up": True,            # 启动时补统计漏掉的日期/月份
    "keep_days": 400,            # 账本保留天数，0 = 永久
  },
}
```

- `class Config`：构造 `Config(data: dict)`；`.get("footer.style", default)` 点路径读取；
  `.footer`、`.pricing`、`.tracking`、`.scheduler` 返回 dict；`.currency`；
  `.price_book` → `PriceBook`；`.model_pricing(model)` → `ModelPricing | None`；
  `.tz` → `tzinfo`；`.off_peak_window()` → `(start_minutes, end_minutes)`；
  `.enabled` → bool。
- `build_config(get_config=None, overrides=None) -> Config`：
  `get_config(path, default=...)` 形如 `ctx.get_config`；对
  `enabled/footer/currency/pricing/tracking/scheduler` 六个键逐个读取（dict 或标量），
  深合并进 `DEFAULTS`，最后再合并 `overrides`。任何读取异常都吞掉并记录。
- 价格条目允许 `cache_write`（可选，缺省按 `input` 计）。`unit` 默认 1_000_000。
- `pricing.tier_labels`：`{}` 时 footer 使用语言内置标签（`zh`：高峰时段 / 错峰时段；
  `en`：peak / off-peak），用户显式配置时按键覆盖（`{"peak":"忙时","off_peak":"闲时"}`）。
  这是全插件唯一的时段文案来源，命令与报告固定用「高峰/错峰」。
- 模型匹配：`PriceBook.resolve(model)` 依次做：精确 key 匹配 → `match` 子串（大小写不敏感）
  → `default_model` 指定的 key → `None`。`model` 可能带 provider 前缀，如 `bailian/deepseek-v4.1-flash`，
  也可能带 `:tag` 后缀或快照后缀（`deepseek-v4.1-flash-1017`）。

## 5. 用量与计价契约（`pricing.py`）

```python
@dataclass(frozen=True)
class Usage:
    input_uncached: int = 0   # 未命中缓存的输入
    cache_read: int = 0       # 缓存命中读取
    cache_write: int = 0      # 缓存写入
    output: int = 0           # 输出
    reasoning: int = 0        # 推理 token（若 provider 提供；包含在 output 内，不额外计价）
    total: int = 0            # provider 报告的总量；0 时由字段求和

    @classmethod
    def from_usage(cls, usage: Mapping | None) -> "Usage"
    def to_dict(self) -> dict
    def is_empty(self) -> bool
    def summed_total(self) -> int
```

`from_usage` 兼容三种形状（键名大小写/下划线不敏感，先规范化）：
1. OpenAI 风格：`prompt_tokens`（含缓存）、`completion_tokens`、`prompt_tokens_details.cached_tokens`、
   `completion_tokens_details.reasoning_tokens`。
   → `cache_read = cached`，`input_uncached = max(0, prompt - cached)`。
2. Anthropic 风格：`input_tokens`（不含缓存）、`output_tokens`、`cache_read_input_tokens`、
   `cache_creation_input_tokens`。
   → `input_uncached = input_tokens`，`cache_read`/`cache_write` 取对应字段。
3. DeepSeek 风格：`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`（与 `prompt_tokens` 并存）。
   → 有 hit/miss 时以它们为准，`input_uncached = miss`，`cache_read = hit`。
缺失 `usage` / 空 dict → 全 0。

```python
@dataclass(frozen=True)
class PriceTier:
    input: float
    cache_read: float
    cache_write: float | None
    output: float

@dataclass(frozen=True)
class ModelPricing:
    key: str; display_name: str; currency: str; unit: float
    peak: PriceTier; off_peak: PriceTier; matches: tuple[str, ...]
    def tier(self, name: str) -> PriceTier

class PriceBook:
    def __init__(self, models: Mapping[str, dict], default_model: str | None = None)
    def resolve(self, model: str | None) -> ModelPricing | None
    def table(self) -> list[dict]        # 供 CLI/命令展示

def is_off_peak(dt_local: datetime, start: str = "22:00", end: str = "08:00") -> bool
def classify_tier(dt_local: datetime, window: tuple[str, str]) -> str   # "off_peak" | "peak"
def compute_cost(pricing: ModelPricing | None, tier: str, usage: Usage) -> float | None
```

- `is_off_peak`：支持跨零点窗口（start > end）。`start <= t` 或 `t < end` 为错峰。
  `start == end` 视为全时段错峰（特殊约定）。
- `compute_cost`：`pricing is None` → `None`；否则
  `(input_uncached*input + cache_read*cache_read + cache_write*(cache_write or input)
  + output*output) / unit`。reasoning 不单独计价。结果四舍五入到 1e-9 由调用方做展示精度。
- 时长字段：`parse_ts(value)` 把 ISO8601 字符串 / datetime / epoch 秒规范成 aware UTC datetime，
  无法解析返回 `None`（放 `tzutil.py`）。

## 6. 账本契约（`ledger.py`，SQLite）

数据文件：`<data_dir>/usage.db`（WAL，`busy_timeout=5000`，`check_same_thread=False`，线程锁保护）。

表结构（版本记录在 `meta` 表 `schema_version=1`）：

```sql
CREATE TABLE IF NOT EXISTS usage_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc TEXT NOT NULL,        -- ISO8601 UTC
  day TEXT NOT NULL,           -- YYYY-MM-DD（插件时区）
  month TEXT NOT NULL,         -- YYYY-MM
  session_id TEXT, turn_id TEXT, api_request_id TEXT,
  model TEXT, provider TEXT,
  tier TEXT,                   -- peak | off_peak | unknown
  source TEXT,                 -- main | auxiliary
  aux_task TEXT,
  input_uncached INTEGER DEFAULT 0,
  cache_read INTEGER DEFAULT 0,
  cache_write INTEGER DEFAULT 0,
  output INTEGER DEFAULT 0,
  reasoning INTEGER DEFAULT 0,
  total INTEGER DEFAULT 0,
  cost_cny REAL,               -- NULL = 无法估价
  pricing_version TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_usage_req ON usage_events(api_request_id)
  WHERE api_request_id IS NOT NULL AND api_request_id <> '';
CREATE INDEX IF NOT EXISTS ix_usage_day ON usage_events(day);
CREATE INDEX IF NOT EXISTS ix_usage_month ON usage_events(month);
CREATE INDEX IF NOT EXISTS ix_usage_session ON usage_events(session_id);
CREATE TABLE IF NOT EXISTS reports (
  period_type TEXT NOT NULL,   -- day | month
  period_key TEXT NOT NULL,    -- YYYY-MM-DD | YYYY-MM
  generated_at TEXT NOT NULL,
  total_cost_cny REAL NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY(period_type, period_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
```

- `UsageEvent` dataclass 字段与列一致（`cost_cny: float | None`）。
- `Ledger.record(event) -> bool`：`dedupe=True` 且 `api_request_id` 非空时 `INSERT OR IGNORE`；
  返回是否真正插入。异常记录日志后返回 False。
- `Ledger.aggregate(day: str | None = None, month: str | None = None,
  session_id: str | None = None, since: str | None = None, until: str | None = None) -> dict`
  返回统一结构：
  ```python
  {
    "period": {"kind": "day"|"month"|"session"|"range"|"all", "key": str|None,
               "start": str|None, "end": str|None},
    "requests": int,
    "input_uncached": int, "cache_read": int, "cache_write": int,
    "output": int, "reasoning": int, "total_tokens": int,
    "cost_cny": float,            # 无法估价的行按 0 计入，另给 unpriced_requests
    "unpriced_requests": int,
    "by_model": [{"model":..,"requests":..,...,"cost_cny":..}],
    "by_tier": [{"tier":..,"requests":..,...,"cost_cny":..}],
    "by_source": [{"source":..,"requests":..,...,"cost_cny":..}],
    "generated_at": str,
  }
  ```
  排序：`by_model` 按 `cost_cny` 降序再按 model；`by_tier` 固定 `peak, off_peak, unknown`；
  `by_source` 固定 `main, auxiliary`。`total_tokens = input_uncached + cache_read + cache_write + output`
  （加 `reasoning` 不计，因为 reasoning 含在 output 内；若某行 `total` 与求和差异大仍以求和为准）。
- 便捷方法：`day_summary(day)`、`month_summary(month)`、`session_summary(session_id)`、
  `range_summary(start_day, end_day)`、`all_summary()`、`today_summary(now)`、`this_month_summary(now)`。
- `finalize_period(period_type, key, now=None, tz=None)`：幂等。语义分两种：
  - **已结束的周期**：一旦 `reports` 中存有 `finalized=True` 的行就**冻结**，晚到的补写不会改写
    已展示过的结算值（`finalized` 为真才短路）。
  - **尚未结束的周期**（今天 / 本月）：`/billing report`、CLI `report --write` 仍可随时快照，
    但标记为 `finalized=False, open=True`，并在下次调用时**刷新**（`INSERT ... ON CONFLICT DO UPDATE`），
    不会把月中的快照伪装成月末结算。
  - 「是否已结束」由 `_period_has_ended()` 在计费时区里比较 `key < 今天/本月`，因此
    `pricing.timezone` 改了之后判定仍然正确。三个调用点（plugin/scheduler/cli）都传 `tz=config.tz`。
  - 若遇到旧版本写入的「未结束却标记 finalized」的行，不信任它，回落刷新（自愈）。
- `finalize_daily(day)` / `finalize_monthly(month)` 包装之（同样接受 `now` / `tz`）。
- `pending_days(now, tz, keep_days=0)`：返回 `< today`、**有账本数据**、且**没有闭口报告**
  （`reports` 中不存在 `payload.finalized=True` 的行）的 day，升序（单条查询 + `_closed_keys("day")` 过滤）。
  无数据的日期不生成报告，避免长期不用的用户被空报告淹没；但调度器的每日 tick 仍会显式
  finalize「昨天」（生成一份零值日报，这是「每天零点统计上一天」的语义）。
  `pending_months(now, tz)` 同理（`_closed_keys("month")`）。
- `is_closed(period_type, key) -> bool`：该 key 是否已有闭口报告。**行存在 ≠ 已闭口**：
  进行中周期的手动快照（`finalized=False, open=True`）不得抑制真正的 rollup，
  调度器的「昨天」守卫与月末守卫都必须用它，不能用 `report_exists`。
- `export_json(...) -> str`、`export_csv(...) -> str`。
- `prune(before_day)`：删除早于该日的 usage_events。
- `close()`：关闭连接。`Ledger(path)` 惰性建表；path 的父目录自动创建。

## 7. 轮次跟踪契约（`tracker.py`）

```python
@dataclass
class TurnBucket:
    session_id: str
    turn_id: str
    usage: Usage                 # 累计
    cost_cny: float
    priced: bool                 # 至少一次成功估价
    tiers: set[str]
    models: set[str]
    requests: int
    unpriced_requests: int
    started_at: str
    cost_breakdown: dict[str, float]   # {"input","cache_read","cache_write","output"} → 费用

class TurnTracker:
    def start_turn(self, session_id: str, turn_id: str = "") -> TurnBucket
    def add(self, session_id, turn_id, model, usage, cost, tier, *, priced=None,
            breakdown=None, started_at=None) -> TurnBucket
    def current(self, session_id: str) -> TurnBucket | None      # 仅活跃轮次
    def finish(self, session_id: str) -> None
    def note_session(self, session_id, turn_id="")
    def sessions(self) -> Iterable[str]
    def clear(self) -> None
```

- `post_api_request` 可能在 `pre_llm_call` 之前/缺失（oneshot）：若 session 未登记轮次，
  `add()` 自动创建桶，`turn_id` 取传入值或 `""`。
- 桶的 `started_at` 为首次 add 的 UTC ISO。
- **时序约束**：`transform_llm_output` 总是在 `post_llm_call` 与最终交付之前触发，
  `on_session_end` 只在一轮结束/进程退出时触发，因此 footer 渲染时桶仍然存在；
  `finish()` 直接丢弃桶即可（不保留归档，避免下一轮无请求时显示上一轮数字）。

## 8. Footer 契约（`footer.py`）

```python
FOOTER_MARKER = "———"   # 以 config.footer.separator 为准，另加固定可识别前缀

def render(bucket: TurnBucket, config: Config, *, today_cost_cny: float | None = None,
           session_total: dict | None = None) -> str
def append(response_text: str, footer: str, *, separator: str = "———") -> str
def strip(response_text: str) -> str      # 去掉已有 footer（用于幂等替换）
def contains_footer(response_text: str) -> bool
```

- 内置 markdown 输出（`zh`，compact）示例：

```
———
📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens
💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）
📅 今日累计：¥0.123456
🗂️ 会话累计：¥0.456789（12 次请求）
```

  数值示意：错峰 `1,234×¥1 + 1,000×¥0.1 + 567×¥4 = 3,602` → `¥0.003602`
  （同量高峰为 `2,468+200+4,536 = 7,204` → `¥0.007204`）。
  规则：`输入` 指 `input_uncached`；`缓存命中` 仅当 `cache_read>0` 且 `show_cache`；
  有 `cache_write` 时追加 `· 缓存写入 N`；有 reasoning 时追加 `· 推理 N`；
  `合计` 用 `summed_total()`（不是 provider total）。千分位用 `,`。
- 无法估价（`priced == False`）→ 费用行显示 `💸 本次费用：未配置价格（模型 xxx）`；
  未匹配到价格但 `default_model` 存在时按兜底价格计算。
- `style=detailed` 时额外一行按标签拆分：`输入 ¥x · 缓存命中 ¥y · 输出 ¥z`；
  该拆分由 `render()` 依据 `bucket.tiers`/`bucket.models` 记录的分段成本算，
  **需要 bucket 携带 `cost_breakdown: dict[str, float]`**（键：`input`, `cache_read`,
  `cache_write`, `output`）——`TurnTracker.add()` 必须累计该拆分。
- `show_cumulative_today=False` 或 `today_cost_cny is None` → 不输出累计行。
- `tracking.session_summary_in_footer=True` 时输出会话累计行
  `🗂️ 会话累计：¥x（N 次请求）`，数据来自 `ledger.session_summary(session_id)`；
  关闭、`session_id` 为空或查询失败 → 不输出该行（footer 已有 3 行时它排第 4 行）。
- `show_tier=False` → 费用括号中省略时段。
- 混合时段：`tiers` 含两种 → 括号显示 `高峰+错峰时段`；只有一种按其标签。
- 多模型：括号显示 `· 2 个模型`。
- 标点随语言：`LABELS[lang]` 含 `colon` / `lparen` / `rparen` 三个键，`zh` 为 `：`/`（`/`）`，
  `en` 为 `: `/` (`/`)`。footer 所有行（用量、费用、今日、会话）都必须用这三个键，不得硬编码全角标点。
- `language=en` 输出英文标签（`Turn usage`, `Input`, `Cache hit`, `Output`, `Total`,
  `Turn cost`, `Today total`, `Session total`, `peak`, `off-peak`）。
- `template` 非 None：`str.format` 支持的占位符
  `{input} {cache_read} {cache_write} {output} {total} {cost} {tier} {model} {currency}`
  （数字已格式化），模板渲染异常时退回内置模板。
- `append`：若 `response_text` 已含 footer（`contains_footer`），先 `strip` 再追加（幂等）；
  否则用 `"\n\n" + footer` 连接。`strip` 从最后一个 `separator` 行开始截断并 `rstrip`。
- 费用格式：`format_cost(value, currency="CNY")` → 固定 6 位小数 `¥0.003602`；
  绝对值 > 0 但不是 0.000001 时显示 `<¥0.000001`。token 数字用 `format_int`（千分位）。
- 所有货币展示（footer / 命令 / 报告 / 工具输出）统一 6 位小数，便于对齐比较。

## 9. 调度器契约（`scheduler.py`）

```python
class ReportScheduler:
    def __init__(self, ledger, config, *, clock=None, on_report=None)
    def start(self) -> None       # 幂等；daemon 线程
    def stop(self) -> None
    def tick(self, now: datetime | None = None) -> dict   # 返回 {"finalized": [...], "removed": [...]}
    def next_run(self, now: datetime) -> datetime        # 最近一个待触发时刻
```

- `tick(now)` 行为（幂等、可重复调用）：
  1. `catch_up` 开启时：finalize 所有 `pending_days(now)` 与 `pending_months(now)`；
     关闭时只 finalize「昨天」与「上月」（如果已过边界）。
  2. 若当前本地时间已过 `daily_time` 且昨天未 finalize → finalize 昨天（`pending_days` 已覆盖）。
  3. 若当前月份的最后一天且本地时间已过 `monthly_time` → finalize 当月。
  4. 月切换后：finalize 上一个自然月（`pending_months` 已覆盖）。
  5. `keep_days > 0` → `prune(今天 - keep_days)`。
  6. 每次 finalize 调用 `on_report(period_type, key, payload)` 回调（用于日志/写文件）。
- 线程循环：`next_run` 返回下一个「本地 00:00:05」或「当月最后一天 23:59:05」中较早者；
  sleep 用 `threading.Event.wait(timeout)` 以便 stop 立即返回；单次 sleep 上限 3600s（防御时钟跳变）。
  线程内异常必须捕获并记录，循环继续。
- 跨进程幂等：`finalize_period` 依赖 `reports` 主键；两个进程同时 finalize 只会有一次真实写入
  （SQLite `INSERT OR IGNORE` + 先读后写需在事务内；允许竞争时后写被忽略）。

## 10. 插件运行时契约（`plugin.py` / `__init__.py`）

```python
class BillingPlugin:
    def __init__(self, ctx=None, config: Config | None = None,
                 ledger: Ledger | None = None, tracker: TurnTracker | None = None,
                 tz=None, clock=None)
    def register(self, ctx) -> None      # 读配置、建 ledger、起 scheduler、注册 hook/命令/工具/CLI
    # hooks
    def on_pre_llm_call(self, session_id="", turn_id="", model="", platform="", **kw)
    def on_post_api_request(self, session_id="", turn_id="", api_request_id="", model="",
                            provider="", usage=None, started_at=None, ended_at=None, **kw)
    def on_post_auxiliary_call(self, aux_task="", session_id="", api_request_id="",
                               model="", provider="", usage=None, error=None,
                               streaming=False, **kw)
    def on_transform_llm_output(self, response_text="", session_id="", model="",
                                platform="", **kw) -> str | None
    def on_session_end(self, session_id="", **kw)
    # helpers used by commands/CLI/tools
    def session_report(self, session_id) -> dict
    def period_report(self, period: str) -> dict      # today|yesterday|week|month|last_month|all|YYYY-MM-DD|YYYY-MM
    def status(self) -> dict
```

- 记账流程（`on_post_api_request`）：
  1. `usage = Usage.from_usage(usage)`；`is_empty()` → 直接返回（不写账本）。
  2. 时间：`dt = parse_ts(started_at) or clock.now(tz)`；`dt_local = dt.astimezone(tz)`；
     `tier = classify_tier(dt_local, window)`；`pricing = config.model_pricing(model)`；
     `cost = compute_cost(pricing, tier, usage)`（可为 None）。
  3. 构造 `UsageEvent`（`day=dt_local:%Y-%m-%d`，`month=%Y-%m`，`source="main"`，
     `pricing_version="v1"`），`ledger.record(...)`；之后无论是否 dedupe 命中，
     只有 `record` 返回 True 时才累加 tracker（避免重复计入）。
  4. tracker 累加：`add(session_id, turn_id, model, usage, cost, tier, priced, breakdown)`。
     成本拆分在 plugin 里通过 `compute_breakdown(pricing, tier, usage)` 计算（可选函数放 pricing.py）。
  5. 全部异常吞掉并记录日志。
- `on_post_auxiliary_call`：`include_auxiliary` 关闭 / `error` 非空 / `streaming` 为真 / usage 为空
  → 跳过。否则写 `source="auxiliary"`、`aux_task`，不累加 tracker。
  辅助调用时间戳缺失时用当前时钟。
- `on_transform_llm_output`：
  1. `footer.enabled` 为 False → None。
  2. 取 `tracker.current(session_id)`；无桶或 `requests == 0` → None。
  3. `today_cost = ledger.today_summary(now)["cost_cny"]`（异常则 None；`show_cumulative_today` 关闭时跳过查询）；
     `session_total = ledger.session_summary(session_id)`（`session_summary_in_footer` 关闭或 session_id 为空时跳过）。
  4. `render` → `append`；返回新文本。任何异常 → 记录并返回 None。
  5. 不修改 `turn` 状态（footer 可在流式/重放时多次调用，必须幂等）。
- `on_session_end` / `on_session_finalize`：`tracker.finish(session_id)`。
- `register(ctx)`：
  - 创建 `BillingPlugin(ctx)`；`ctx.get_config` 读取配置；
  - `ctx.register_hook` 注册 5 个 hook：`pre_llm_call`, `post_api_request`,
    `post_auxiliary_call`, `transform_llm_output`, `on_session_end`（+ `on_session_finalize`）；
  - `ctx.register_command("billing", ...)`；
  - `ctx.register_cli_command("token-billing", ...)`；
  - `ctx.register_tool("billing_report", toolset="token_billing", schema, handler)`；
  - 若 `ctx.register_middleware` 存在（Hermes 中间件接口），注册 `llm_request` 中间件
    `on_llm_request`；不存在时静默跳过（footer 仍工作，只是历史里会带 footer）；
  - `scheduler.start()`（`scheduler.enabled`）。
  - `register()` 内部任何失败都不得抛出（顶层 try/except）。
- **历史清理中间件** `on_llm_request(**kwargs)`：`transform_llm_output` 的返回值会写入会话历史，
  若不处理，footer 会在之后每一轮作为 assistant 消息被重新发送（污染上下文并虚增输入 token，
  从而让本插件统计的费用偏离真实账单）。因此默认在**发出的请求**里剥掉历史 assistant 消息中的
  footer（`footer.strip`），会话存储保持不变。做法：
  - 兼容 `request["messages"]`（Chat Completions）与 `request["input"]`（Responses API）；
  - 只处理 `role in {"assistant", "model"}` 的消息；`content` 为字符串或
    `[{"type":"text","text":...}]` 列表两种形态；
  - 无改动返回 `None`；有改动返回
    `{"request": new_request, "source": "token-billing", "reason": "..."}`；
  - `tracking.strip_footer_from_history=False` 时整体跳过；
  - 任何异常 → 记录并返回 `None`（fail-open）。
- 单例：模块级 `_PLUGIN` 保存实例，供命令/工具/CLI 使用；`get_plugin()` 返回它。
- 测试注入：`BillingPlugin(clock=lambda: datetime(...))`；`clock` 可为 callable 或 None。

## 11. 命令 / CLI / 工具契约

### 斜杠命令 `/billing`
```
/billing                  → 会话 + 今日 + 本月概览（纯文本）
/billing today|yesterday|week|month|last_month|all
/billing 2026-10-18 | 2026-10
/billing session [session_id]        → 会话累计（默认当前会话）
/billing models                      → 同 /billing price
/billing report day|month [key]     → 立即 finalize 并返回报告摘要与文件路径
/billing export json|csv             → 今日原始记录（截断 4000 字符）
/billing price [model]              → 价格表
/billing status                     → 配置状态（开关、时区、时段、数据目录、账本条数）
/billing help
```
中文别名同样可用：`今日/昨天/本周/本月/上月/全部/会话/状态/价格/模型/归档/导出`。
`report day` 不带日期默认「昨天」，`report month` 不带月份默认「上一个自然月」。
输出为纯文本（命令返回值直接进聊天），token 千分位，货币固定 6 位小数。

### CLI `hermes token-billing`
```
status
price [model]
report [--period today|yesterday|week|month|last_month|all|YYYY-MM-DD|YYYY-MM]
       [--day YYYY-MM-DD] [--month YYYY-MM] [--session SESSION_ID]
       [--json] [--write]
export [--format json|csv] [--out PATH] [--period ...]
help
```
`--write` 会把报告写入 `<data_dir>/reports/` 并在输出末尾打印路径。

### 工具 `billing_report`
schema `{"type":"object","properties":{"period":{"type":"string","enum":[...]},"session_id":{...}}}`
（枚举含 `session, today, yesterday, week, month, last_month, all`）；handler 返回
`json.dumps(report, ensure_ascii=False)`。

## 12. 报告文件契约（`reports.py`）

- 目录：`<data_dir>/reports/`；文件名 `daily-YYYY-MM-DD.md`、`monthly-YYYY-MM.md`。
- 内容（中文 markdown）：标题、统计区间（含时区）、请求数、输入（未缓存）/缓存命中/缓存写入/
  输出/合计 tokens、总费用、未估价请求数、按模型表、按时段表、按来源表。
- `render_markdown(period_type, key, payload, *, timezone_name="Asia/Shanghai") -> str`；
  `write(period_type, key, payload, directory, *, timezone_name=...) -> Path`。
  报告头部「统计区间」后的时区名取自 `pricing.timezone`（三个调用点都传），不是硬编码。
- 报告写入失败只记录日志，不影响调度。

## 13. 测试契约（`tests/`，unittest，无第三方依赖）

- `tests/harness.py`：
  - `load_plugin() -> module`：用 importlib 以包名 `token_billing_pkg` 加载 `token-billing/__init__.py`
    （`spec_from_file_location(..., submodule_search_locations=[plugin_dir])`），返回模块。
  - 提供 `FakeCtx`：实现 `register_hook/register_command/register_cli_command/register_tool/get_config`，
    记录注册结果；`get_config(path, default=None)` 从初始 dict 按点路径取值。
  - `make_plugin(tmpdir, config_overrides=None, clock=None)`。
  - hook payload 构造器：`post_api_payload(...)`、`aux_payload(...)`、`transform_payload(...)`。
- 测试范围（至少）：
  - 价格解析 / 时段判断（22:00、08:00 边界、跨零点、00:30）；`Usage.from_usage` 三种形状；
    费用计算精度（1,234 uncached + 1,000 cache + 567 output 错峰 = ¥0.003602；
    高峰 = ¥0.007204；缓存写入按 input 计价）。
  - footer 渲染（zh/en、compact/detailed、未估价、混合时段、幂等 append/strip）。
  - tracker 多请求累加与重置。
  - ledger 记录/去重（同 api_request_id 只记一次）、日/月/会话聚合、finalize 幂等、export。
  - 插件端到端（FakeCtx）：模拟一轮 3 次 API 请求 + 一次工具循环 → transform 返回文本含合计与费用；
    重复调用 transform 不重复追加；`footer.enabled=False` 返回 None。
  - 调度器：`tick(now)` 在跨天时 finalize 昨天；月末 23:59 后 finalize 当月；重复 tick 幂等；
    `catch_up` 补多天；`next_run` 在 00:00 之前返回正确时刻。
  - 命令：`/billing today`、`/billing price`、`/billing help` 返回非空字符串且不抛异常。
  - 回归：所有 hook 收到异常 payload（usage=None、started_at 乱码、model 未知）不抛异常。
- 运行：`python -m unittest discover -s tests -v`（工作目录为仓库根）。
  测试不得访问 `~/.hermes`（必须用 `HERMES_TOKEN_BILLING_DATA_DIR` 或直接传 tmp 路径）。

## 14. 非目标

- 不做真实余额查询、不调用百炼 API、不做预算拦截（可后续扩展）。
- 不修改 system prompt、不注入上下文、不改变除最终回复文本外的任何行为。
- 不依赖第三方 Python 包（只用标准库；SQLite 用 `sqlite3`）。
