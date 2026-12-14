# 价格与时段 — token-billing

本页说明计价公式、高峰 / 错峰窗口与边界、token 口径、费用精度，以及若干手算示例。配置写法见 [配置说明](CONFIG.md)，安装与命令见 [使用指南](USAGE.md)，返回 [README](../README.md)。

## 1. 计价公式

对每一次 provider 请求（一次 API 调用），取该请求**开始时刻**所在时段对应的价格，按四类 token 分别计价后求和：

```text
费用 = (input_uncached × input_rate
      + cache_read    × cache_read_rate
      + cache_write   × cache_write_rate
      + output        × output_rate) / unit
```

- `unit` 默认 `1000000`，即价格表按「每百万 token」填写。
- `cache_write_rate` 未配置时按同档 `input_rate` 计算（**不额外加价**）。`deepseek-v4.1-flash` 的隐式缓存写入即按此规则处理，因此默认价格表里不需要单列缓存写入价。
- `reasoning`（推理 token）由 provider 作为 **output 的一部分**上报，因此**按输出价计费**，但**不再次计入合计**（合计 = 未缓存输入 + 缓存命中 + 缓存写入 + 输出）。
- 结果先用浮点全精度累加，展示时再格式化，不会逐项舍入后再相加。

## 2. Token 口径

| 字段 | 含义 | 说明 |
| --- | --- | --- |
| `input_uncached` | 未命中缓存的输入 token | footer 里显示为「输入」 |
| `cache_read` | 命中缓存读取的输入 token | footer 里显示为「缓存命中」，走缓存价 |
| `cache_write` | 写入缓存的输入 token | 部分 provider 上报；未配置价格时按输入价 |
| `output` | 输出 token | 含推理 token，推理部分按输出价计费 |
| `reasoning` | 推理 token | 仅展示；已含在 `output` 内，不重复计价也不重复计入合计 |
| `total` | 各字段之和 | 未缓存输入 + 缓存命中 + 缓存写入 + 输出；**不用** provider 返回的 total |

不同 provider 的 usage 形状由插件统一归一化后再计价：

- **OpenAI 风格**：`prompt_tokens` 含缓存；`prompt_tokens_details.cached_tokens` 拆出缓存命中，`input_uncached = prompt − cached`；`completion_tokens_details.reasoning_tokens` 记推理。
- **Anthropic 风格**：`input_tokens` 不含缓存，`cache_read_input_tokens` / `cache_creation_input_tokens` 分别为命中与写入。
- **DeepSeek 风格**：`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`，有 hit/miss 时以它们为准。

键名大小写与下划线不敏感；缺失 usage 或空 dict 记为全 0，不写账本。

## 3. 峰谷窗口

默认时区 `Asia/Shanghai`，默认窗口：**错峰 22:00 – 次日 08:00**，其余时间为**高峰**。

- 窗口是左闭右开的：`[22:00, 次日 08:00)`。
- 支持跨零点窗口（`start > end` 即跨零点）。
- 特殊约定：`off_peak_start == off_peak_end` 时视为全时段错峰，等价于取消峰谷区分。
- 时段由每次请求的 `started_at` 决定；`started_at` 缺失或无法解析时用当前时钟。
- 一轮对话跨过 22:00 或 08:00 时，各请求按各自时段计价，footer 括号显示 `高峰+错峰时段`。

边界速查（`Asia/Shanghai`，默认配置）：

| 本地时间 | 时段 |
| --- | --- |
| 07:59:59 | 错峰 |
| 08:00:00 | 高峰 |
| 12:00:00 | 高峰 |
| 21:59:59 | 高峰 |
| 22:00:00 | 错峰 |
| 23:59:59 | 错峰 |
| 00:00:00 | 错峰 |
| 00:30:00 | 错峰 |

`00:30` 属于「22:00 开始的那段错峰」；日 / 月归属仍按本地日历日计算，所以 23:30 与次日 00:30 的请求落在不同日期，但都属于错峰。

## 4. 默认价格表

默认模型 `deepseek-v4.1-flash`，单位：人民币 / 每百万 token。

| 时段 | 输入（未缓存） | 缓存命中 | 缓存写入 | 输出 |
| --- | --- | --- | --- | --- |
| 错峰（22:00–08:00） | ¥1.00 | ¥0.10 | 按输入价 ¥1.00 | ¥4.00 |
| 高峰（08:00–22:00） | ¥2.00 | ¥0.20 | 按输入价 ¥2.00 | ¥8.00 |

高峰价是错峰价的 2 倍；缓存命中价是输入价的 1/10。缓存写入未显式配置，按对应时段的输入价计。

> 价格以阿里云百炼官方页面与你的实际合同价为准。官方调价后，改 `plugins.entries.token-billing.settings.pricing.models` 即可，历史数据保留当时价格，不重算。

## 5. 手算示例

### 示例 A：一轮走错峰（与 README / SPEC 一致）

用量：未缓存输入 1,234、缓存命中 1,000、输出 567。

```text
错峰：1,234×1 + 1,000×0.1 + 567×4 = 1,234 + 100 + 2,268 = 3,602
      3,602 / 1,000,000 = ¥0.003602
高峰：2,468 + 200 + 4,536 = 7,204
      7,204 / 1,000,000 = ¥0.007204
```

合计 token 数为 `1,234 + 1,000 + 567 = 2,801`（footer 中的「合计」）。

### 示例 B：缓存带来的差距

同样是 100,000 个输入 token、高峰时段：

```text
全部未缓存：100,000 × 2.0 / 1e6 = ¥0.200000
全部命中缓存：100,000 × 0.2 / 1e6 = ¥0.020000
```

即命中缓存部分便宜 10 倍。缓存命中率高时，footer 费用会显著低于「输入 × 输入价」的粗算。

### 示例 C：缓存写入按输入价（DeepSeek 隐式缓存）

错峰下写入 5,000 个缓存 token，未配置 `cache_write`（`deepseek-v4.1-flash` 的默认情形）：

```text
5,000 × 1.0（继承 input）/ 1e6 = ¥0.005000
```

即隐式缓存写入不额外加价，只按普通输入价计一次。

### 示例 D：一次完整回合

高峰下 3 次请求：2,000 未缓存 + 8,000 命中 + 500 输出；5,000 未缓存 + 20,000 命中 + 800 输出；1,000 未缓存 + 0 命中 + 300 输出。

```text
未缓存合计 8,000，命中合计 28,000，输出合计 1,600
8,000×2 + 28,000×0.2 + 1,600×8 = 16,000 + 5,600 + 12,800 = 34,400
=> ¥0.034400
```

footer 只显示这一轮的总量，不逐次列出；需要明细时用 `/billing report` 或直接查账本。

## 6. 费用精度与格式

- 内部按浮点全精度累加。
- 展示**统一固定 6 位小数**：`¥0.003602`、`¥0.100000`、`¥0.000000`；命令与报告同样使用 6 位小数，便于横向对齐。
- 正值小于 `0.000001` 时显示为 `<¥0.000001`，避免看起来像 0。
- 无法估价的请求 `cost_cny` 记为 `NULL`；聚合时按 0 计入总费用，同时给出 `unpriced_requests` 计数。

## 7. 未估价与兜底

`PriceBook.resolve(model)` 的顺序：

1. 与 `pricing.models` 的 key 精确匹配；
2. `match` 子串匹配（大小写不敏感，容忍 `provider/model` 前缀、`:tag` 后缀与快照后缀）；
3. `pricing.default_model` 指定的兜底 key；
4. 仍未匹配 → 未估价。

默认条目声明的 `match` 为 `["deepseek-v4.1-flash", "deepseek-v4.1-flash-1017", "deepseek-v4.1"]`，因此下列模型名都会命中同一个价格条目：

| 传入的模型名 | 匹配方式 |
| --- | --- |
| `deepseek-v4.1-flash` | 精确 key / `match` |
| `deepseek-v4.1-flash-1017` | `match`（快照 id） |
| `deepseek-v4.1` | `match` |
| `bailian/deepseek-v4.1-flash` | 去 provider 前缀后命中 |
| `deepseek-v4.1-flash:latest` | 去 `:tag` 后缀后命中 |
| `other-model` | 未匹配 → `default_model` 或未估价 |

未估价时 footer 显示 `💸 本次费用：未配置价格（模型 xxx）`，报告里计入 `unpriced_requests`。若设置了 `default_model`，则按兜底价格估算，并照常显示金额——此时金额是估算值，跨供应商混用时要留意。

## 8. 与平台账单的差异

- 插件只统计经过 Hermes 的请求；平台账单可能包含其他客户端、重试、后台任务。
- 平台可能有最低计费单位、阶梯价、免费额度或代金券，插件按线性单价计算，不建模这些规则。
- 时段以本地时钟为准；平台结算时区若不同，边界附近的请求可能归入不同档。
- 结论：footer 用于**单轮成本感知与趋势观察**，最终以平台账单为准。

## 9. 修改价格

在 `~/.hermes/config.yaml` 更新对应模型条目，重启 Hermes 后用 `/billing price` 核对：

```yaml
plugins:
  entries:
    token-billing:
      settings:
        pricing:
          models:
            deepseek-v4.1-flash:
              peak:
                input: 2.0
                cache_read: 0.2
                output: 8.0
              off_peak:
                input: 1.0
                cache_read: 0.1
                output: 4.0
```

多模型、`unit`、`match` 与 `cache_write` 的完整写法见 [配置说明](CONFIG.md#62-模型价格)。

修改 `pricing.tier_labels` 只会改变 footer 里的时段文案（例如改成「忙时 / 闲时」），不影响命令与报告中的「高峰 / 错峰」，也不影响计价。`tier_labels` 留空即使用 `footer.language` 的内置标签。
