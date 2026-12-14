# 配置说明 — token-billing

所有配置项位于 `~/.hermes/config.yaml` 的 `plugins.entries.token-billing.settings` 之下：

```yaml
plugins:
  enabled:
    - token-billing
  entries:
    token-billing:
      settings:
        footer:
          language: zh
```

未写出的键一律使用下文列出的默认值；写错类型不会让插件崩溃，读取失败的配置会降级为默认值并记录日志。返回 [README](../README.md)，或看 [使用指南](USAGE.md) / [价格与时段](PRICING.md)。

## 1. 完整默认配置

可直接粘进 `~/.hermes/config.yaml`（未列出的键即取下列默认值）：

```yaml
plugins:
  enabled:
    - token-billing
  entries:
    token-billing:
      settings:
        enabled: true
        currency: CNY
        footer:
          enabled: true
          language: zh            # zh | en
          style: compact          # compact | detailed
          separator: ———
          show_cache: true
          show_tier: true
          show_cumulative_today: true
          template: null          # null = 内置模板；非 null 用 str.format
        pricing:
          timezone: Asia/Shanghai
          off_peak_start: "22:00"
          off_peak_end: "08:00"
          tier_labels: {}         # 空 = 用 footer 语言的内置时段标签
          default_model: null     # 兜底价格 key；null = 未匹配则不估价
          models:
            deepseek-v4.1-flash:
              display_name: DeepSeek-V4.1-flash
              unit: 1000000
              match: [deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4.1]
              peak:     {input: 2.0, cache_read: 0.2, output: 8.0}
              off_peak: {input: 1.0, cache_read: 0.1, output: 4.0}
        tracking:
          include_auxiliary: true
          dedupe_by_request_id: true
          session_summary_in_footer: true
          strip_footer_from_history: true
        scheduler:
          enabled: true
          daily_time: "00:00"
          monthly_time: "23:59"
          catch_up: true
          keep_days: 400
```

## 2. 顶层

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enabled` | bool | `true` | 插件总开关（`Config.enabled`）。关闭后插件不应工作；日常只想关 footer 请用 `footer.enabled` |
| `currency` | string | `CNY` | 展示币种。账本字段固定为 `*_cny`，非 CNY 只是展示层约定 |

## 3. `footer` 配置

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `footer.enabled` | bool | `true` | 是否在最终回复末尾追加 footer；`false` 时 `transform_llm_output` 返回 `None` |
| `footer.language` | `zh` / `en` | `zh` | 标签语言 |
| `footer.style` | `compact` / `detailed` | `compact` | `detailed` 增加费用拆分行 |
| `footer.separator` | string | `———` | 分隔线与幂等识别标记；修改后旧 footer 不再被识别为 footer |
| `footer.show_cache` | bool | `true` | 是否展示缓存命中 token 段 |
| `footer.show_tier` | bool | `true` | 是否展示「高峰 / 错峰」时段 |
| `footer.show_cumulative_today` | bool | `true` | 是否展示「今日累计」行 |
| `footer.template` | string / null | `null` | 自定义模板，见下 |

渲染规则：`输入` 指未缓存输入；`缓存命中` 仅在命中数 > 0 且 `show_cache` 时出现；有缓存写入时追加 `· 缓存写入 N`；有推理 token 时追加 `· 推理 N`；`合计` 为各字段之和（不是 provider 报告的 total）；数字使用千分位 `,`。

费用行：无法估价时显示 `💸 本次费用：未配置价格（模型 xxx）`；本轮部分请求未估价（`bucket.priced` 为真但有未估价请求）时显示 `≥ ¥x`，表示实际费用不低于该值；一轮混合峰谷时括号为 `高峰+错峰时段`；多模型时追加 `· 2 个模型`；`show_tier: false` 时括号内省略时段。

时段括号文案取自 `pricing.tier_labels`（默认空，用语言内置标签：zh 为「高峰时段 / 错峰时段」，en 为 `peak / off-peak`）。

额外的会话累计行由 `tracking.session_summary_in_footer` 控制，见 [第 5 节](#5-tracking-配置)。

## 4. 自定义 footer 模板

`footer.template` 非 `null` 时，用 Python `str.format` 渲染，**整体替换**内置的多行 footer（用量行、费用行、拆分行、累计行都不再输出），只保留你写的内容；分隔线仍由插件自动加在最前面。占位符如下（数字均已格式化，可直接拼进句子）：

| 占位符 | 含义 |
| --- | --- |
| `{input}` | 未缓存输入 token（含千分位） |
| `{cache_read}` | 缓存命中 token |
| `{cache_write}` | 缓存写入 token |
| `{output}` | 输出 token |
| `{total}` | 合计 token |
| `{reasoning}` | 推理 token（已含在输出内） |
| `{requests}` | 本轮 provider 请求次数 |
| `{cost}` | 本轮费用，如 `¥0.003602`；未估价时为 `-` |
| `{tier}` | 时段标签，如 `错峰时段` / `高峰时段` / `高峰+错峰时段` |
| `{model}` | 模型展示名（多模型时为 `2 个模型` 之类） |
| `{currency}` | 币种符号 |

示例：

```yaml
footer:
  template: "🤖 {model} · {input} in / {cache_read} cached / {output} out = {total} tok · {cost}（{tier}）"
```

注意：模板里不要写分隔线（`———`），插件会自动加。模板渲染异常（占位符拼错等）时自动退回内置模板，不会影响回复。

## 5. `tracking` 配置

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `tracking.include_auxiliary` | bool | `true` | 是否记录辅助调用（起标题、上下文压缩等）。辅助调用只入账本、进统计，不进 footer |
| `tracking.dedupe_by_request_id` | bool | `true` | 按 `api_request_id` 唯一去重，防止 hook 重放或重试导致重复记账 |
| `tracking.session_summary_in_footer` | bool | `true` | 在 footer 中追加会话累计行 `🗂️ 会话累计：¥x（N 次请求）`；`session_id` 为空或查询失败时自动省略 |
| `tracking.strip_footer_from_history` | bool | `true` | 在**发出的请求**里剥掉历史 assistant 消息中的旧 footer；会话存储不变。设为 `false` 则原样回放 footer |

footer 行数随开关变化：基础 2 行（用量、费用），加今日累计、加会话累计最多 4 行。

### 5.1 为什么要清理历史里的 footer

`transform_llm_output` 的返回值会被 Hermes 写入会话记录，footer 因此随 assistant 消息一起被持久化。若不处理，之后每一轮都会把之前所有 footer 当作对话历史重新发送：既污染上下文，又虚增输入 token——而输入 token 正是本插件计费的对象，会让统计系统性偏高。

插件因此在 `ctx.register_middleware` 可用时注册 `llm_request` 中间件，只在**即将发出的请求**里剥离 `assistant` / `model` 消息末尾的 footer 块（兼容 `messages` 与 Responses API 的 `input`，字符串与 content-block 两种形态），会话存储保持不变。接口不存在时静默跳过；只做剥离、不改其他字段；无改动返回 `None`。

## 6. `pricing` 配置

### 6.1 时段

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `pricing.timezone` | string | `Asia/Shanghai` | 峰谷判断与日 / 月归属所用时区（IANA 名称） |
| `pricing.off_peak_start` | `HH:MM` | `22:00` | 错峰开始时刻，含 |
| `pricing.off_peak_end` | `HH:MM` | `08:00` | 错峰结束时刻，不含 |
| `pricing.tier_labels` | map | `{}` | 覆盖 footer 的时段标签，如 `{peak: 忙时, off_peak: 闲时}`。空 = 用 `footer.language` 的内置标签（zh：高峰时段 / 错峰时段；en：peak / off-peak）。命令与报告始终用「高峰 / 错峰」，不受此项影响 |

窗口 `22:00`–`08:00` 跨零点：`t >= 22:00` 或 `t < 08:00` 为错峰。若 `off_peak_start == off_peak_end`，视为全天错峰（特殊约定，等价于取消峰谷区分）。边界细节与示例见 [价格与时段](PRICING.md)。

### 6.2 模型价格

`pricing.models` 是以模型 key 为键的映射，每个条目的字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `display_name` | string | 否 | footer / 报告中的展示名，缺省用 key |
| `currency` | string | 否 | 该模型计价币种，缺省继承顶层 `currency` |
| `unit` | number | 否 | 计价单位，默认 `1000000`（每百万 token） |
| `match` | string 列表 | 否 | 额外匹配子串（大小写不敏感），用于解析 `provider/model`、`:tag` 与快照后缀 |
| `{peak,off_peak}.input` | number | 是 | 未缓存输入价 |
| `{peak,off_peak}.cache_read` | number | 是 | 缓存命中价 |
| `{peak,off_peak}.cache_write` | number | 否 | 缓存写入价，缺省按同档 `input` |
| `{peak,off_peak}.output` | number | 是 | 输出价（推理 token 也按此价计） |

价格单位是「每个 `unit` token 的金额」，默认即「每百万 token 的人民币金额」，可以是小数，不做取整。

示例（新增一个模型，并让未匹配模型回退到它）：

```yaml
pricing:
  default_model: my-model
  models:
    my-model:
      display_name: My Model
      unit: 1000000
      match: [my-model, my-model-v2]
      peak:
        input: 3.0
        cache_read: 0.3
        cache_write: 3.75
        output: 12.0
      off_peak:
        input: 1.5
        cache_read: 0.15
        output: 6.0
```

### 6.3 模型匹配顺序

`PriceBook.resolve(model)` 依次尝试：

1. **精确 key**：与 `pricing.models` 的键完全相同。
2. **`match` 子串 / 修饰名匹配**：大小写不敏感；先去掉 `provider/model` 前缀与 `:tag` 后缀再匹配，所以 `bailian/deepseek-v4.1-flash`、`deepseek-v4.1-flash:latest`、`deepseek-v4.1-flash-1017` 都能命中 `deepseek-v4.1-flash` 条目。
3. **`pricing.default_model`**：指定的兜底价格 key。
4. 都失败 → 未估价，账本 `cost_cny` 记为 `NULL`，报告中计入 `unpriced_requests`。

> 注意顺序是「先匹配、后兜底」：只要模型名能命中任何条目（含 `match`），就不会走 `default_model`。兜底只对完全陌生的模型名生效。

`pricing.default_model` 为 `null`（默认）时不估价。设为 `deepseek-v4.1-flash` 可让所有未知模型按该价格粗略估算——若你混用多家供应商，建议显式配置价格而非依赖兜底。

## 7. `scheduler` 配置

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `scheduler.enabled` | bool | `true` | 是否启动后台统计线程；`false` 时只能手动 `/billing report` 或 CLI `--write` |
| `scheduler.daily_time` | `HH:MM` | `00:00` | 每日统计触发点（`pricing.timezone` 本地时间） |
| `scheduler.monthly_time` | `HH:MM` | `23:59` | 月末统计触发点 |
| `scheduler.catch_up` | bool | `true` | 启动时补统计所有缺失的日期 / 月份；`false` 时只处理昨天与上月 |
| `scheduler.keep_days` | int | `400` | 账本保留天数，超期事件被清理；`0` 表示永久保留。同时限制补统计窗口 |

调度行为要点：

- 每日统计的对象是**前一天**，月统计对象是**当月**（月末 23:59 触发）；跨月后补统计仍未生成的月份。
- `catch_up` 补统计只处理**账本里有数据**且未归档的日期 / 月份——不会为空白日期生成一堆零值报告；「昨天」的统计每天都会跑一次。
- 统计是幂等的：`reports` 表以 `(period_type, period_key)` 为主键，重复 tick 或两个进程同时统计只会真正写入一次。
- 报告写入 `<data_dir>/reports/`，写入失败只记日志，不影响后续调度。
- 补统计范围受 `keep_days` 约束（默认 400 天内），避免历史空窗口造成长启动。
- 调度线程是 daemon 线程，单次 sleep 上限 3600 秒（防御系统时钟跳变），`stop()` 可立即唤醒退出。

## 8. 环境变量与数据目录

| 变量 | 作用 |
| --- | --- |
| `HERMES_TOKEN_BILLING_DATA_DIR` | 覆盖插件数据目录（账本与报告），测试与多实例场景使用 |
| `HERMES_HOME` | Hermes 主目录，默认 `~/.hermes`（Windows 无此变量时为 `%LOCALAPPDATA%\hermes`） |

数据目录优先级：`HERMES_TOKEN_BILLING_DATA_DIR` > `plugins.plugin_storage.plugin_data_dir("token-billing")` > `$HERMES_HOME/plugin-data/token-billing`。插件**从不写入安装目录** `~/.hermes/plugins/token-billing/`。

## 9. 生效时机与 Desktop 设置页

`footer.*`、`pricing.*`、`tracking.*`、`scheduler.*` 都在 `register()` 时一次性读入并合并成 `Config`，改动后需**重启 Hermes** 才生效，运行中不热加载；账本与历史数据不因配置变化而重算，已记录的 `cost_cny` 保留当时价格。

插件清单的 `config_schema` 声明了可在 Hermes Desktop 设置页直接编辑的键（footer 开关与语言、时区与峰谷时段等，以 `token-billing/plugin.yaml` 为准）。设置页写入位置与手工编辑 YAML 相同，两种方式可混用，以最后一次写入为准。
