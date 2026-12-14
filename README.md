# token-billing — Hermes Agent 用量与费用统计插件

> 在每轮对话的最终回复末尾追加一行「本次花了多少 token、多少钱」；按东八区高峰 / 错峰计价；自动生成日报、月报，并支持 `/billing` 命令、CLI 与模型工具查询。

- **插件 id**：`token-billing`
- **安装位置**：`~/.hermes/plugins/token-billing/`
- **启用方式**：`~/.hermes/config.yaml` 中 `plugins.enabled: [token-billing]`
- **配置位置**：`plugins.entries.token-billing.settings`
- **依赖**：仅 Python 标准库（`sqlite3` 等），无第三方包
- **许可**：[MIT](#许可)
- **文档**：[使用指南](docs/USAGE.md) · [配置说明](docs/CONFIG.md) · [价格与时段](docs/PRICING.md) · [实现契约](SPEC.md) · [English](README.en.md)
- **官方文档**：[Hermes 插件开发指南](https://hermes-agent.nousresearch.com/docs/zh-Hans/developer-guide/plugins/)、[Observer Hooks](https://hermes-agent.nousresearch.com/docs/developer-guide/observer-hooks)

## 为什么需要它

阿里云百炼等平台按 token 用量计费，并且区分高峰与错峰价格；如果同时用缓存命中价，单轮对话的真实成本并不直观。Hermes 的会话记录关注的是上下文与工具调用，不关心账单。

`token-billing` 补上这一层：它在不改变模型行为的前提下，记录每一次 provider 请求的用量，按当前时段的单价折算成人民币，然后把这些数字回填到用户能看到的地方——最终回复的 footer、`/billing` 命令、`hermes token-billing` CLI，以及供模型自己调用的 `billing_report` 工具。所有数据只落在本地 SQLite 账本里，不发网络请求、不查询余额、不做预算拦截。

## 功能一览

- **按轮汇总**：一次对话可能包含多轮 tool-calling 循环，footer 汇总该轮**所有** provider 请求的输入、缓存命中、输出 token 与费用，而不是只算最后一次调用。
- **高峰 / 错峰计价**：默认按 `Asia/Shanghai` 时区，22:00–次日 08:00 为错峰，其余为高峰；价格可配置、可多模型。
- **自动日报 / 月报**：每日 00:00 统计前一天；每月最后一天 23:59 统计当月，并在启动时补统计漏掉的日期与月份（幂等）。
- **三种查询入口**：斜杠命令 `/billing`、CLI `hermes token-billing`、工具 `billing_report`。
- **本地账本**：SQLite（WAL）记录到插件私有数据目录，支持去重、聚合、导出 JSON / CSV。
- **上下文友好**：footer 只出现在展示层，发请求前会把历史里旧的 footer 剥掉，既不污染上下文也不虚增输入 token。
- **失败安全**：所有 hook 与中间件异常自行吞掉并记录日志，插件出问题不会影响正常对话。

## 架构流程

```mermaid
flowchart TD
    H[Hermes 主循环] -- pre_llm_call --> T[TurnTracker 开轮]
    H -- post_api_request xN --> P[BillingPlugin 计价]
    P --> T
    P --> L[(SQLite usage.db)]
    H -- transform_llm_output --> F[Footer 渲染]
    T --> F
    L -- 今日/会话累计 --> F
    F --> R[最终回复 + 用量页脚]
    S[ReportScheduler: 每日 00:00 / 月末 23:59] --> L
    S --> M[reports/*.md]
    C[billing 命令 / CLI / billing_report 工具] --> L
    W[llm_request 中间件] -- 剥离历史 footer --> H
```

一句话：**hook 采集用量 → 账本落盘 → footer / 命令 / 报告读出**。实现契约见 [SPEC.md](SPEC.md)。

## 安装与启用

### 1. 放置插件目录

插件使用扁平布局，`plugin.yaml` 直接位于插件目录下：

```bash
mkdir -p ~/.hermes/plugins
cp -r token-billing ~/.hermes/plugins/token-billing
ls ~/.hermes/plugins/token-billing/plugin.yaml
```

Windows（PowerShell）：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.hermes\plugins" | Out-Null
Copy-Item -Recurse token-billing "$env:USERPROFILE\.hermes\plugins\token-billing"
```

### 2. 在配置中启用

编辑 `~/.hermes/config.yaml`，把插件加进 `plugins.enabled`；需要改设置时再在同一处补 `entries`（完整清单见 [配置说明](docs/CONFIG.md)）：

```yaml
plugins:
  enabled:
    - token-billing
  entries:                      # 可选：覆盖默认设置
    token-billing:
      settings:
        footer:
          language: zh
        pricing:
          timezone: Asia/Shanghai
```

### 3. 重启并验证

重启 Hermes（CLI 重新进入会话，或 Desktop 重启），然后运行 `/billing status`；能看到插件开关、当前时段与错峰窗口、数据目录、账本记录数与已配置模型即安装成功。

## Footer 样例

每轮回复末尾（zh、compact 风格）：

```text
———
📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens
💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）
📅 今日累计：¥0.123456
🗂️ 会话累计：¥0.456789（12 次请求）
```

其中费用按错峰价核算：`1,234×¥1 + 1,000×¥0.1 + 567×¥4 = ¥3,602 / 1M` → `¥0.003602`（同样用量走高峰为 `¥0.007204`）。

规则要点：

- `输入` 指**未命中缓存**的输入 token；`缓存命中` 仅在命中数 > 0 时出现；`合计` 是各字段之和（未缓存输入 + 缓存命中 + 缓存写入 + 输出），不是 provider 返回的 total。
- 费用按该轮实际所处时段计算；若一轮跨越峰谷边界，括号显示 `高峰+错峰时段`；模型未配置价格时显示 `💸 本次费用：未配置价格（模型 xxx）`，配置了 `pricing.default_model` 则按兜底价格估算。
- `style: detailed` 多一行成本拆分，`footer.template` 可完全自定义文案（见 [配置说明](docs/CONFIG.md)）。
- `🗂️ 会话累计` 行由 `tracking.session_summary_in_footer`（默认 `true`）控制；`session_id` 为空或查询失败时自动省略。

英文 footer（`footer.language: en`）把标签换成 `Turn usage` / `Input` / `Cache hit` / `Output` / `Total` / `Turn cost` / `Today total` / `Session total`，标点同时切换为半角冒号与括号（`Turn usage: ...`、`(off-peak · …)`），数字与结构不变；对比样例见 [English README](README.en.md)。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `/billing` | 会话 + 今日 + 本月概览 |
| `/billing today` / `yesterday` / `week` / `month` / `last_month` / `all` | 按周期查询 |
| `/billing 2026-10-18` / `/billing 2026-10` | 按具体日期 / 月份查询 |
| `/billing session [session_id]` | 指定会话汇总（默认当前会话） |
| `/billing report day 2026-10-18` | 立即 finalize 并返回报告摘要与文件路径 |
| `/billing report month 2026-10` | 立即 finalize 月度报告 |
| `/billing price [model]` | 查看价格表（可指定模型） |
| `/billing models` | 同 `/billing price` |
| `/billing export json` / `csv` | 导出今日数据（截断 4000 字符） |
| `/billing status` | 配置状态与账本概况 |
| `/billing help` | 帮助 |

`report day` 不带日期默认「昨天」，`report month` 不带月份默认「上一个自然月」，与自动统计口径一致。中文别名可用：`今日` / `昨天` / `本周` / `本月` / `上月` / `全部` / `会话` / `状态` / `价格` / `模型` / `归档` / `导出`。

已结束的周期归档后即冻结（补写不会改写已展示的结算值）；今天 / 本月这类进行中的周期也能手动 `report`，但会标记为 `open` 并在下次调用时刷新，避免把月中快照当成月末结算。

CLI：

```bash
hermes token-billing status
hermes token-billing report --period today --write
hermes token-billing report --day 2026-10-18
hermes token-billing report --session <session_id> --json
hermes token-billing price deepseek-v4.1-flash
hermes token-billing export --format csv --out billing.csv --period month
```

`billing_report` 工具（toolset `token_billing`）参数为 `period`（`session` / `today` / `yesterday` / `week` / `month` / `last_month` / `all`）与可选的 `session_id`，返回 JSON 字符串。详见 [使用指南](docs/USAGE.md)。

## 配置速查

所有键位于 `plugins.entries.token-billing.settings` 下，未写的键使用默认值。

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `currency` | `CNY` | 展示币种，数据字段为 `*_cny` |
| `footer.enabled` | `true` | 是否追加 footer |
| `footer.language` | `zh` | `zh` / `en` |
| `footer.style` | `compact` | `compact` / `detailed` |
| `footer.separator` | `———` | 分隔线，同时用于幂等去重 |
| `footer.show_cache` | `true` | 是否展示缓存命中 token |
| `footer.show_tier` | `true` | 是否展示峰谷时段 |
| `footer.show_cumulative_today` | `true` | 是否展示今日累计费用 |
| `footer.template` | `null` | 自定义模板，`null` 用内置模板 |
| `pricing.timezone` | `Asia/Shanghai` | 峰谷判断与日/月归属所用时区 |
| `pricing.off_peak_start` | `22:00` | 错峰开始（含） |
| `pricing.off_peak_end` | `08:00` | 错峰结束（不含） |
| `pricing.tier_labels` | `{}` | 覆盖 footer 时段文案，空 = 用语言内置标签 |
| `pricing.default_model` | `null` | 未匹配模型的兜底价格 key；`null` 不估价 |
| `pricing.models` | 见下 | 价格表，按模型 key 配置 |
| `tracking.include_auxiliary` | `true` | 是否记录起标题 / 压缩等辅助调用 |
| `tracking.dedupe_by_request_id` | `true` | 按 `api_request_id` 去重 |
| `tracking.session_summary_in_footer` | `true` | 是否在 footer 末尾追加「会话累计」行 |
| `tracking.strip_footer_from_history` | `true` | 发请求前剥掉历史里的旧 footer，避免污染上下文与虚增输入 token |
| `scheduler.enabled` | `true` | 是否后台自动统计 |
| `scheduler.daily_time` | `00:00` | 每日统计触发点 |
| `scheduler.monthly_time` | `23:59` | 月末统计触发点 |
| `scheduler.catch_up` | `true` | 启动时补统计漏掉的日期 / 月份 |
| `scheduler.keep_days` | `400` | 账本保留天数，`0` 为永久 |

完整字段、模板占位符与示例见 [配置说明](docs/CONFIG.md)。

## 价格表

默认模型 `deepseek-v4.1-flash`，单位：人民币 / 每百万 token。

| 模型 | 时段 | 输入（未缓存） | 缓存命中 | 输出 |
| --- | --- | --- | --- | --- |
| `deepseek-v4.1-flash` | 错峰（22:00–08:00） | ¥1.00 | ¥0.10 | ¥4.00 |
| `deepseek-v4.1-flash` | 高峰（08:00–22:00） | ¥2.00 | ¥0.20 | ¥8.00 |

计算方式：

```text
费用 = (未缓存输入 × 输入价 + 缓存命中 × 缓存命中价
        + 缓存写入 × 缓存写入价 + 输出 × 输出价) / 1,000,000
```

- 推理（reasoning）token 由 provider 计入输出，因此**按输出价计费**，但不会在「合计」里重复累加。
- 未显式配置 `cache_write` 价格时按输入价计算（DeepSeek v4.1-flash 的隐式缓存写入即如此，不额外加价）。
- 展示统一固定 6 位小数；正值小于 `0.000001` 显示为 `<¥0.000001`。

模型匹配顺序：价格表 key 精确匹配 → `match` 子串（大小写不敏感）→ `pricing.default_model` → 未配置价格。默认条目已声明 `match: [deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4.1]`，所以 `bailian/deepseek-v4.1-flash`、`deepseek-v4.1-flash-1017`、`deepseek-v4.1` 都按同一价格计算。时段边界与更多示例见 [价格与时段](docs/PRICING.md)。

## 数据与存储

- 账本：`<data_dir>/usage.db`（SQLite / WAL，表 `usage_events`、`reports`、`meta`）；报告：`<data_dir>/reports/daily-YYYY-MM-DD.md`、`monthly-YYYY-MM.md`。
- 数据目录：`plugins.plugin_storage.plugin_data_dir("token-billing")`，不可用时回退 `$HERMES_HOME/plugin-data/token-billing`（默认 `~/.hermes/plugin-data/token-billing/`）；可用 `HERMES_TOKEN_BILLING_DATA_DIR` 覆盖。
- 插件**绝不写入安装目录** `~/.hermes/plugins/token-billing/`；`api_request_id` 非空时唯一索引去重，重放不会重复记账。

## 常见问题

| 现象 | 排查 |
| --- | --- |
| `/billing` 不存在，插件没生效 | 确认 `plugins.enabled` 含 `token-billing`、`~/.hermes/plugins/token-billing/plugin.yaml` 存在、已重启 Hermes；`register()` 抛异常会导致插件被禁用，查看日志 |
| 回复末尾没有 footer | 检查 `footer.enabled`；footer 只追加在「本轮有主请求」的最终回复上；纯辅助调用不计入 |
| 费用显示「未配置价格」 | 该模型不在 `pricing.models` 且未设置 `pricing.default_model`；补价格或设置兜底 |
| 时段判断不对 / 日报日期偏移 | `pricing.timezone` 默认 `Asia/Shanghai`，与服务器本地时区无关 |
| 峰谷边界疑惑 | 22:00 整属于错峰，08:00 整属于高峰（错峰窗口 `[22:00, 次日 08:00)`） |
| 数字与平台账单有差 | 只统计 Hermes 发出的请求；未估价请求按 0 计入总额，可看 `unpriced_requests`；以平台账单为准 |
| 数据目录找不到 | 运行 `/billing status` 查看实际路径；或检查 `HERMES_HOME` / `HERMES_TOKEN_BILLING_DATA_DIR` |

更细的排障步骤见 [使用指南](docs/USAGE.md#7-排障)。

## 开发与测试

在插件目录里运行（本插件自包含，测试与本体同目录）：

```bash
cd token-billing
python -m unittest discover -s tests -v
python scripts/smoke_test.py
```

Windows 控制台默认是 cp936，footer 与报告里的 emoji 会在 `print` 时触发 `UnicodeEncodeError`，请先切到 UTF-8：

```powershell
$env:PYTHONUTF8=1; python -m unittest discover -s tests -v
```

（或 `chcp 65001` 后再运行）

- 运行结果应为 `OK`；用例覆盖计价、footer、账本、调度器、命令与插件端到端流程。
- 只用标准库（`unittest`、`importlib`、`sqlite3`、`tempfile`），不访问 `~/.hermes`、不需要网络；插件目录名含连字符，内部模块用相对导入，由 `tests/harness.py` 以 `importlib` 加载为合法包名。

## 项目结构

本插件自包含在 `token-billing/` 一个目录里，把整个目录拷到 `~/.hermes/plugins/` 即可；`tests/`、`scripts/`、`docs/` 不会影响 Hermes 加载（它只读 `plugin.yaml` 与 `__init__.py`）。

```text
token-billing/
├── plugin.yaml         # 清单（provides_hooks / provides_tools / provides_middleware / config_schema）
├── __init__.py         # register(ctx) 入口
├── paths.py  tzutil.py  config.py  pricing.py  ledger.py
├── tracker.py  footer.py  reports.py  scheduler.py
├── plugin.py  commands.py  cli.py  schemas.py  tools.py
├── README.md / README.en.md
├── SPEC.md             # 实现契约（最高优先级）
├── docs/               # USAGE / CONFIG / PRICING
├── tests/              # unittest 套件（harness.py + 11 个 test_*.py）
└── scripts/            # smoke_test.py 手工端到端冒烟
```

配套的独立插件是 [`mimo-tts/`](https://github.com/Mapleawaa/hermes-mimo-tts)（小米免费语音合成），两者互不依赖，可同时启用。

## 许可

本项目以 MIT 许可证发布。可自由使用、修改与分发，请保留版权与许可声明。

## 独立安装

Hermes Agent 的 Token 用量与费用统计插件，支持账单查询、日报和月报。

在 Hermes 所在环境执行以下命令。已有同名目录时先备份配置和本地修改。

~~~sh
git clone https://github.com/Mapleawaa/hermes-token-billing.git ~/.hermes/plugins/token-billing
hermes plugins enable token-billing
~~~

重启 Hermes 后按下文配置验证。更新时在插件目录执行 `git pull --ff-only`。配置文件与运行数据放在插件仓库之外。
