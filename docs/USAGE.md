# 使用指南 — token-billing

本页覆盖安装、启用、日常使用（footer / 命令 / CLI / 工具）、数据位置与排障。配置项见 [配置说明](CONFIG.md)，计价规则见 [价格与时段](PRICING.md)。返回 [README](../README.md)。

> 插件机制参考官方文档：[Hermes 插件开发指南](https://hermes-agent.nousresearch.com/docs/zh-Hans/developer-guide/plugins/)。本插件以只读的 observer hooks 采集用量，不改 system prompt、不注入上下文；唯一的请求侧动作是可选的 `llm_request` 中间件——剥离历史 assistant 消息里的旧 footer（见 [4.1](#41-footer-不会污染后续上下文)）。Hook 参考：[Observer Hooks](https://hermes-agent.nousresearch.com/docs/developer-guide/observer-hooks)。

## 1. 安装

Hermes 插件使用扁平布局：`plugin.yaml` 直接位于插件目录下，目录名即插件 id。

```bash
# 从仓库根目录复制到用户插件目录
mkdir -p ~/.hermes/plugins
cp -r token-billing ~/.hermes/plugins/token-billing
```

Windows（PowerShell）：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.hermes\plugins" | Out-Null
Copy-Item -Recurse token-billing "$env:USERPROFILE\.hermes\plugins\token-billing"
```

复制完成后应存在 `~/.hermes/plugins/token-billing/plugin.yaml` 与 `__init__.py`。升级时直接覆盖该目录（账本不在其中，不会丢数据）。

## 2. 启用

编辑 `~/.hermes/config.yaml`。最小配置只需一行：

```yaml
plugins:
  enabled:
    - token-billing
```

需要改设置时，在同一文件补 `plugins.entries.token-billing.settings`：

```yaml
plugins:
  enabled:
    - token-billing
  entries:
    token-billing:
      settings:
        footer:
          style: detailed
        pricing:
          default_model: deepseek-v4.1-flash
```

重启 Hermes 后生效。`register()` 在启动时调用一次，若抛出异常插件会被禁用——本插件内部对注册过程做了捕获，但配置写坏（例如 YAML 语法错误）仍会导致整个配置加载失败，请先确认 YAML 可解析。

## 3. 验证

```text
/billing status
```

输出包含插件开关与 footer 状态、当前时段与错峰窗口、数据目录 / 账本 / 报告目录路径、账本记录数、调度器状态与已配置模型。若命令不存在，见文末[排障](#7-排障)。

## 4. Footer

每当一轮对话结束、最终回复生成时，插件通过 `transform_llm_output` 在文本末尾追加 footer。默认样式（zh / compact）：

```text
———
📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens
💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）
📅 今日累计：¥0.123456
🗂️ 会话累计：¥0.456789（12 次请求）
```

- **本次用量**：本轮的 `输入`（未缓存输入）、`缓存命中`、`缓存写入`（若发生）、`输出`、`推理`（若 provider 提供），以及 `合计`。合计是各字段之和；一轮内多次 provider 请求（tool-calling 循环）会累加。
- **本次费用**：本轮累计费用与所处时段；混合时段显示 `高峰+错峰时段`，多模型显示 `· 2 个模型`。
- **今日累计**：`show_cumulative_today` 为 `true` 时展示当日总费用。
- **会话累计**：`tracking.session_summary_in_footer` 为 `true` 时展示本会话总费用与请求数。

`footer.style: detailed` 时额外输出一行费用拆分（形如 `输入 ¥x · 缓存命中 ¥y · 输出 ¥z`）：

```text
———
📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens
💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）
🧮 输入 ¥0.001234 · 缓存命中 ¥0.000100 · 输出 ¥0.002268
📅 今日累计：¥0.123456
🗂️ 会话累计：¥0.456789（12 次请求）
```

footer 是幂等的：同一轮被渲染多次（流式重放等）不会重复追加，已有的 footer 会先被移除再写入。自定义模板与标签见 [配置说明](CONFIG.md#4-自定义-footer-模板)。

英文 footer（`footer.language: en`）把标签换成英文，并把冒号、括号换成半角；`style: detailed` 时同样多一行拆分：

```text
———
📊 Turn usage: Input 1,234 · Cache hit 1,000 · Output 567 · Total 2,801 tokens
💸 Turn cost: ¥0.003602 (off-peak · DeepSeek-V4.1-flash)
🧮 input ¥0.001234 · cache ¥0.000100 · output ¥0.002268
📅 Today total: ¥0.123456
🗂️ Session total: ¥0.456789 (12 requests)
```

上方中文样例的标点不变（`：`、`（）`），英文用半角 `: ` 与 ` (…)`；数字、结构与行序完全一致。

### 4.1 Footer 不会污染后续上下文

footer 会被写入会话记录，但插件默认在**每次发请求前**把历史 assistant 消息里的 footer 剥掉（`tracking.strip_footer_from_history: true`，通过 `llm_request` 中间件）。所以你看到的历史消息里仍有 footer，而模型实际收到的上下文里没有——既不会虚增输入 token，也不会让模型把旧的费用数字当成对话内容。细节见 [配置说明](CONFIG.md#51-为什么要清理历史里的-footer)。

## 5. 命令

命令返回纯文本，直接进入聊天窗口。

| 命令 | 说明 |
| --- | --- |
| `/billing` | 会话 + 今日 + 本月概览 |
| `/billing today` | 今日 |
| `/billing yesterday` | 昨日 |
| `/billing week` | 最近 7 天 |
| `/billing month` | 本月 |
| `/billing last_month` | 上个月 |
| `/billing all` | 全部历史 |
| `/billing session [session_id]` | 会话累计（默认当前会话） |
| `/billing 2026-10-18` | 指定日期（`YYYY-MM-DD`） |
| `/billing 2026-10` | 指定月份（`YYYY-MM`） |
| `/billing report day [日期]` | 立即 finalize 日报（默认昨天），返回摘要与报告文件路径 |
| `/billing report month [月份]` | 立即 finalize 月报（默认上一个自然月） |
| `/billing price [model]` | 价格表（可指定模型） |
| `/billing models` | 等价于 `/billing price` |
| `/billing export json` / `export csv` | 导出今日数据（截断 4000 字符） |
| `/billing status` | 开关、时区、时段、数据目录、账本概况 |
| `/billing help` | 帮助 |

`report day` / `report month` 不带 key 时分别默认「昨天」和「上一个自然月」，与自动统计口径一致。

**归档（finalize）语义**：已经结束的周期一旦归档就**冻结**——之后即使账本里又出现该周期的补写，报告数字也不会改变，你可以放心把它当作结算快照。尚未结束的周期（今天 / 本月）同样可以手动 `report`，但会标记为 `open`（JSON 中 `finalized: false`），并在下次调用时用最新数据刷新，不会把月中的快照当成月末结算。

查询结果的典型字段：请求数、输入（未缓存）、缓存命中、缓存写入、输出、合计 tokens、费用、未估价请求数，以及按模型 / 时段 / 来源的分组。

中文别名同样可用：`今日`、`昨天`、`本周`、`本月`、`上月`、`全部`、`会话`、`状态`、`价格`、`模型`、`归档`、`导出`。

## 6. CLI 与工具

### CLI

```bash
hermes token-billing status
hermes token-billing price
hermes token-billing price deepseek-v4.1-flash
hermes token-billing report --period today
hermes token-billing report --day 2026-10-18
hermes token-billing report --month 2026-10 --write
hermes token-billing report --session <session_id> --json
hermes token-billing export --format json --out usage.json
hermes token-billing export --format csv --out usage.csv --period month
```

- `report` 不带 `--write` 时只打印；带 `--write` 会把 markdown 报告写入 `<data_dir>/reports/`，并打印文件路径。
- `report --json` 输出原始 JSON（便于脚本处理）；`report --session <id>` 直接看某个会话。
- `export` 默认输出到标准输出；`--out` 写文件，`--period` 限定范围（同样接受 `today` / `YYYY-MM-DD` / `YYYY-MM` 等写法）。
- 所有子命令都只在本地读账本，不联网。

### 工具 `billing_report`

供模型在对话中调用（toolset `token_billing`），参数：

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `period` | string | `session` / `today` / `yesterday` / `week` / `month` / `last_month` / `all` |
| `session_id` | string（可选） | 指定会话；缺省为当前会话 |

返回 `json.dumps(report, ensure_ascii=False)`，字段与 `ledger.aggregate()` 一致：`period`、`requests`、各项 token、`total_tokens`、`cost_cny`、`unpriced_requests`、`by_model`、`by_tier`、`by_source`、`generated_at`。适合让模型自己回答「今天花了多少钱」。

## 7. 排障

**`/billing` 命令不存在，插件没生效**

1. 确认 `~/.hermes/plugins/token-billing/plugin.yaml` 存在，且目录名就是 `token-billing`。
2. 确认 `~/.hermes/config.yaml` 中 `plugins.enabled` 含 `token-billing`（列表项，不是字符串）。
3. 完全重启 Hermes 后重试；桌面端需要重启应用而非只开新会话。
4. 查看日志中是否有 `token-billing` 相关异常。`register()` 抛错会让插件被禁用。

**回复末尾没有 footer**

- `footer.enabled` 是否为 `false`。
- 本轮是否有主请求：纯辅助调用（起标题、压缩）不会产生 footer。
- 该回复是否经过 `transform_llm_output`；某些导出/复制路径可能只取原始文本。
- 模型是否真的返回了 usage：usage 为空时不会记账，也就没有 footer。
- 当前 Hermes 是否支持 `llm_request` 中间件不影响 footer 显示，只影响历史清理。

**费用显示「未配置价格」**

模型名未命中价格表。两种修法：在 `pricing.models` 下新增该模型，或把 `pricing.default_model` 指向一个已有价格 key（如 `deepseek-v4.1-flash`）作为兜底。带 provider 前缀（`bailian/deepseek-v4.1-flash`）或 `:tag` 后缀通常可由 `match` 子串匹配，若未配置就补 `match`。

**时段判断不对 / 日期归属偏移**

峰谷与日/月归属都使用 `pricing.timezone`（默认 `Asia/Shanghai`），与操作系统时区无关。若你的实际计费时区不同，改这一项即可，历史数据不会被重算。

**数字和平台账单对不上**

- 本插件只统计经过 Hermes 的请求；平台控制台可能包含其他客户端或重试流量。
- 未估价请求按 0 计入总费用，但会计入 `unpriced_requests`。
- 账单以平台为准，本插件用于趋势观察与单轮成本感知。

**找不到数据目录**

```text
/billing status
```

会打印真实路径。默认 `~/.hermes/plugin-data/token-billing/`；Windows 上若未设置 `HERMES_HOME`，Hermes 主目录为 `%LOCALAPPDATA%\hermes`，数据目录即 `%LOCALAPPDATA%\hermes\plugin-data\token-billing\`。设置了 `HERMES_TOKEN_BILLING_DATA_DIR` 时以它为准。

## 8. 数据与备份

| 内容 | 路径 |
| --- | --- |
| SQLite 账本 | `<data_dir>/usage.db`（含 WAL 附属文件） |
| 日报 | `<data_dir>/reports/daily-YYYY-MM-DD.md` |
| 月报 | `<data_dir>/reports/monthly-YYYY-MM.md` |

备份只需复制整个 `data_dir`；恢复时停止 Hermes 再覆盖，避免 WAL 状态不一致。清理历史数据可用 `scheduler.keep_days`，或直接操作账本（不建议手工改表）。
