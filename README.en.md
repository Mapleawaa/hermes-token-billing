# token-billing — token usage & cost tracking for Hermes Agent

> Appends a per-turn usage and cost footer to the final assistant message, prices it with peak / off-peak rates for `Asia/Shanghai`, rolls up a daily and monthly report automatically, and exposes `/billing` commands, a CLI, and a model-callable tool.

- **Plugin id**: `token-billing`
- **Install path**: `~/.hermes/plugins/token-billing/`
- **Enable with**: `plugins.enabled: [token-billing]` in `~/.hermes/config.yaml`
- **Settings**: `plugins.entries.token-billing.settings`
- **Dependencies**: Python standard library only (`sqlite3`, ...); no third-party packages
- **License**: [MIT](#license)
- **Docs**: [Usage](docs/USAGE.md) · [Configuration](docs/CONFIG.md) · [Pricing](docs/PRICING.md) · [Implementation contract](SPEC.md) · [中文](README.md)
- **Official docs**: [Hermes plugin guide](https://hermes-agent.nousresearch.com/docs/zh-Hans/developer-guide/plugins/), [Observer hooks](https://hermes-agent.nousresearch.com/docs/developer-guide/observer-hooks)

## Why

Providers such as Alibaba Cloud Bailian (Model Studio) bill by token, with different rates for peak and off-peak hours and a separate cache-hit price. A Hermes session log tells you about context and tool calls, not about money.

`token-billing` fills that gap without changing model behaviour: it records the usage of every provider request, prices it with the rate that was in effect at that moment, and surfaces the numbers where you already look — the footer of the final reply, `/billing`, `hermes token-billing`, and the `billing_report` tool. Everything stays in a local SQLite ledger. No network calls, no balance checks, no budget blocking.

## Features

- **Per-turn aggregation**: one user turn may run several tool-calling iterations; the footer sums **all** provider requests in that turn, not just the last one.
- **Peak / off-peak pricing**: 22:00–08:00 next day is off-peak in the configured time zone (`Asia/Shanghai` by default); everything else is peak. Prices are configurable and support multiple models.
- **Automatic daily & monthly rollups**: daily report at 00:00 for the previous day; monthly report on the last day at 23:59, plus catch-up on startup for missed periods (idempotent).
- **Three ways to query**: `/billing` slash commands, `hermes token-billing` CLI, and the `billing_report` tool.
- **Local ledger**: SQLite (WAL) in the plugin data directory, with dedupe, aggregation, and JSON / CSV export.
- **Context friendly**: the footer is presentation only — earlier footers are stripped from the outgoing request so they never pollute the transcript context or inflate input tokens.
- **Fail-open**: every hook and middleware swallows its own exceptions and logs them; a broken plugin never breaks a conversation.

## Architecture

```mermaid
flowchart TD
    H[Hermes main loop] -- pre_llm_call --> T[TurnTracker: start turn]
    H -- post_api_request xN --> P[BillingPlugin: price + record]
    P --> T
    P --> L[(SQLite usage.db)]
    H -- transform_llm_output --> F[Footer render]
    T --> F
    L -- today / session totals --> F
    F --> R[Final reply + usage footer]
    S[ReportScheduler: 00:00 daily / 23:59 month end] --> L
    S --> M[reports/*.md]
    C[billing command / CLI / billing_report tool] --> L
    W[llm_request middleware] -- strips old footers --> H
```

In short: **hooks collect usage → ledger persists it → footer / commands / reports read it**. The implementation contract lives in [SPEC.md](SPEC.md).

## Install & enable

### 1. Copy the plugin directory

The plugin uses a flat layout: `plugin.yaml` sits directly in the plugin directory.

```bash
mkdir -p ~/.hermes/plugins
cp -r token-billing ~/.hermes/plugins/token-billing
ls ~/.hermes/plugins/token-billing/plugin.yaml
```

Windows (PowerShell):

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.hermes\plugins" | Out-Null
Copy-Item -Recurse token-billing "$env:USERPROFILE\.hermes\plugins\token-billing"
```

### 2. Enable it in the config

Edit `~/.hermes/config.yaml`: add the plugin to `plugins.enabled`, and override settings under `entries` if needed (full list in [docs/CONFIG.md](docs/CONFIG.md)):

```yaml
plugins:
  enabled:
    - token-billing
  entries:                      # optional overrides
    token-billing:
      settings:
        footer:
          language: en
        pricing:
          timezone: Asia/Shanghai
```

### 3. Restart and verify

Restart Hermes (re-enter the CLI session, or restart Desktop), then:

```text
/billing status
```

If you see the plugin toggle, current tier and off-peak window, data directory, ledger row count, and configured models, you are done.

## Footer sample

End of every turn (zh, `compact` style — the default):

```text
———
📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens
💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）
📅 今日累计：¥0.123456
🗂️ 会话累计：¥0.456789（12 次请求）
```

The off-peak arithmetic behind that cost: `1,234×¥1 + 1,000×¥0.1 + 567×¥4 = ¥3,602 / 1M` → `¥0.003602` (the same volume at peak rates is `¥0.007204`).

English footer (`footer.language: en`) swaps labels and switches to ASCII punctuation:

```text
———
📊 Turn usage: Input 1,234 · Cache hit 1,000 · Output 567 · Total 2,801 tokens
💸 Turn cost: ¥0.003602 (off-peak · DeepSeek-V4.1-flash)
📅 Today total: ¥0.123456
🗂️ Session total: ¥0.456789 (12 requests)
```

Rules worth knowing:

- `Input` means **uncached** input tokens; `Cache hit` appears only when the hit count is greater than zero; `Total` is the sum of the fields (uncached input + cache read + cache write + output), not the provider-reported total.
- Cost uses the tier that was active for that request; a turn crossing the boundary shows `peak+off-peak`. If the model has no configured price, the line reads `Turn cost: no pricing for (model)` in English (`未配置价格` in Chinese); set `pricing.default_model` to fall back to another price entry.
- `style: detailed` adds a cost breakdown line, and `footer.template` replaces the built-in block entirely — see [docs/CONFIG.md](docs/CONFIG.md).
- The `🗂️ Session total` line is controlled by `tracking.session_summary_in_footer` (default `true`) and is skipped when `session_id` is empty or the query fails; a single request renders `(1 request)`, more than one `(N requests)`.

## Commands

| Command | Purpose |
| --- | --- |
| `/billing` | Session + today + this month overview |
| `/billing today` / `yesterday` / `week` / `month` / `last_month` / `all` | Period query |
| `/billing 2026-10-18` / `/billing 2026-10` | Query a specific day / month |
| `/billing session [session_id]` | Session summary (current session by default) |
| `/billing report day 2026-10-18` | Finalize now and return the report summary plus file path |
| `/billing report month 2026-10` | Finalize the monthly report now |
| `/billing price [model]` | Show the price table (optionally for one model) |
| `/billing models` | Same as `/billing price` |
| `/billing export json` / `csv` | Export today's data (truncated to 4000 chars) |
| `/billing status` | Config status and ledger stats |
| `/billing help` | Help |

CLI:

```bash
hermes token-billing status
hermes token-billing report --period today
hermes token-billing report --day 2026-10-18 --write
hermes token-billing report --session <session_id> --json
hermes token-billing price deepseek-v4.1-flash
hermes token-billing export --format json --out billing.json
hermes token-billing export --format csv --out billing.csv --period month
```

The `billing_report` tool (toolset `token_billing`) takes `period` (`session`, `today`, `yesterday`, `week`, `month`, `last_month`, `all`) and an optional `session_id`, and returns a JSON string. `report day` without a key defaults to **yesterday**, `report month` to the **previous calendar month**, matching the automatic schedule. See [docs/USAGE.md](docs/USAGE.md) for details.

Once a period has ended, its report is frozen: later backfills never rewrite a statement you already saw. A period that is still running (today, the current month) can still be reported on demand, but it is marked `open` and refreshed on the next call, so a mid-month snapshot is never mistaken for the closing statement.

## Configuration at a glance

All keys live under `plugins.entries.token-billing.settings`; anything omitted keeps its default.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Master switch |
| `currency` | `CNY` | Display currency; data fields use a `*_cny` suffix |
| `footer.enabled` | `true` | Append the footer |
| `footer.language` | `zh` | `zh` / `en` |
| `footer.style` | `compact` | `compact` / `detailed` |
| `footer.separator` | `———` | Separator line, also used for idempotent stripping |
| `footer.show_cache` | `true` | Show cache-hit tokens |
| `footer.show_tier` | `true` | Show the peak / off-peak tier |
| `footer.show_cumulative_today` | `true` | Show today's cumulative cost |
| `footer.template` | `null` | Custom template; `null` uses the built-in one |
| `pricing.timezone` | `Asia/Shanghai` | Time zone for tier and day/month attribution |
| `pricing.off_peak_start` | `22:00` | Off-peak start (inclusive) |
| `pricing.off_peak_end` | `08:00` | Off-peak end (exclusive) |
| `pricing.tier_labels` | `{}` | Override footer tier wording; empty = language built-ins |
| `pricing.default_model` | `null` | Fallback price key for unmatched models; `null` disables pricing |
| `pricing.models` | see below | Price table keyed by model |
| `tracking.include_auxiliary` | `true` | Record auxiliary calls (titles, compaction, ...) |
| `tracking.dedupe_by_request_id` | `true` | Dedupe by `api_request_id` |
| `tracking.session_summary_in_footer` | `true` | Append the session cumulative line to the footer |
| `tracking.strip_footer_from_history` | `true` | Strip earlier footers from outgoing history so they never pollute context or inflate input tokens |
| `scheduler.enabled` | `true` | Background rollups |
| `scheduler.daily_time` | `00:00` | Daily rollup trigger |
| `scheduler.monthly_time` | `23:59` | Month-end rollup trigger |
| `scheduler.catch_up` | `true` | Catch up missed days / months on startup |
| `scheduler.keep_days` | `400` | Ledger retention in days; `0` keeps forever |

Full field list, template placeholders, and examples: [docs/CONFIG.md](docs/CONFIG.md).

## Pricing

Default model `deepseek-v4.1-flash`, CNY per 1M tokens.

| Model | Tier | Input (uncached) | Cache hit | Output |
| --- | --- | --- | --- | --- |
| `deepseek-v4.1-flash` | Off-peak (22:00–08:00) | ¥1.00 | ¥0.10 | ¥4.00 |
| `deepseek-v4.1-flash` | Peak (08:00–22:00) | ¥2.00 | ¥0.20 | ¥8.00 |

```text
cost = (input_uncached * input_rate + cache_read * cache_read_rate
        + cache_write * cache_write_rate + output * output_rate) / 1,000,000
```

- Reasoning tokens are reported inside output, so they are **billed at the output rate**, but they are not added to the total a second time.
- When no `cache_write` rate is configured, the input rate is used — true for DeepSeek v4.1-flash implicit-cache writes, with no surcharge.
- Amounts are displayed with a fixed 6 decimals; positive values below `0.000001` render as `<¥0.000001`.

Model resolution order: exact key in the price table → `match` substring (case-insensitive) → `pricing.default_model` → unpriced. The default entry declares `match: [deepseek-v4.1-flash, deepseek-v4.1-flash-1017, deepseek-v4.1]`, so `bailian/deepseek-v4.1-flash`, `deepseek-v4.1-flash-1017` and `deepseek-v4.1` all resolve to the same price entry. Boundaries and worked examples: [docs/PRICING.md](docs/PRICING.md).

## Data & storage

- Ledger: `<data_dir>/usage.db` (SQLite / WAL, tables `usage_events`, `reports`, `meta`); reports: `<data_dir>/reports/daily-YYYY-MM-DD.md`, `monthly-YYYY-MM.md`.
- Data dir: `plugins.plugin_storage.plugin_data_dir("token-billing")`, falling back to `$HERMES_HOME/plugin-data/token-billing` (usually `~/.hermes/plugin-data/token-billing/`); override with `HERMES_TOKEN_BILLING_DATA_DIR`.
- The plugin **never writes into its install directory** `~/.hermes/plugins/token-billing/`; a unique index on a non-empty `api_request_id` keeps replays from being recorded twice.

## FAQ

| Symptom | Check |
| --- | --- |
| `/billing` is unknown, plugin seems absent | `plugins.enabled` contains `token-billing`; `~/.hermes/plugins/token-billing/plugin.yaml` exists; Hermes was restarted; a raising `register()` disables the plugin — check the log |
| No footer at the end of a reply | `footer.enabled`; footers only appear on final replies of turns that had a main request; auxiliary-only turns are skipped |
| Cost says the model is unpriced | The model is not in `pricing.models` and `pricing.default_model` is unset — add a price entry or a fallback |
| Wrong tier or shifted daily dates | `pricing.timezone` defaults to `Asia/Shanghai` and is independent of the host time zone |
| Boundary confusion | 22:00 belongs to off-peak, 08:00 belongs to peak; the window is `[22:00, 08:00)` |
| Numbers differ from the provider bill | Only Hermes requests are counted; unpriced rows count as 0 in the total — see `unpriced_requests`; the provider bill is authoritative |
| Cannot find the data dir | Run `/billing status` for the real path; inspect `HERMES_HOME` / `HERMES_TOKEN_BILLING_DATA_DIR` |

Troubleshooting steps: [docs/USAGE.md](docs/USAGE.md#7-排障).

## Development & tests

Run from inside the plugin directory (this plugin is self-contained: code, docs, tests and scripts live together):

```bash
cd token-billing
python -m unittest discover -s tests -v
python scripts/smoke_test.py
```

A default Windows console is cp936 and will raise `UnicodeEncodeError` when tests print footers or reports containing emoji — switch it to UTF-8 first:

```powershell
$env:PYTHONUTF8=1; python -m unittest discover -s tests -v
```

(or run `chcp 65001` beforehand)

- The run should end with `OK`; coverage spans pricing, footer, ledger, scheduler, commands, and end-to-end plugin flow.
- Tests use the standard library only (`unittest`, `importlib`, `sqlite3`, `tempfile`), never touch `~/.hermes`, and need no network.
- Each test points the ledger at a temp directory, via env var or constructor argument.
- The plugin directory name contains a hyphen, so modules use relative imports; `tests/harness.py` loads the package via `importlib` under a valid package name.

## Project layout

This plugin is self-contained in `token-billing/` — copy that one directory into `~/.hermes/plugins/`. `tests/`, `scripts/` and `docs/` do not affect loading (Hermes only reads `plugin.yaml` and `__init__.py`).

```text
token-billing/
├── plugin.yaml         # manifest (provides_hooks / provides_tools / provides_middleware / config_schema)
├── __init__.py         # register(ctx) entry point
├── paths.py  tzutil.py  config.py  pricing.py  ledger.py
├── tracker.py  footer.py  reports.py  scheduler.py
├── plugin.py  commands.py  cli.py  schemas.py  tools.py
├── README.md / README.en.md
├── SPEC.md             # implementation contract (authoritative)
├── docs/               # USAGE / CONFIG / PRICING
├── tests/              # unittest suite (harness.py + 11 test_*.py)
└── scripts/            # smoke_test.py manual end-to-end check
```

The companion plugin is [`mimo-tts/`](https://github.com/Mapleawaa/hermes-mimo-tts/blob/main/README.en.md) (free Xiaomi speech synthesis); the two are independent and can be enabled together.

## Documentation

- [Usage guide](docs/USAGE.md) — install, commands, CLI, tool, troubleshooting
- [Configuration](docs/CONFIG.md) — every key, templates, multi-model prices
- [Pricing & tiers](docs/PRICING.md) — formula, boundaries, examples
- [Implementation contract](SPEC.md) — authoritative behaviour
- [中文主文档](README.md)
- Official: [Hermes plugin guide](https://hermes-agent.nousresearch.com/docs/zh-Hans/developer-guide/plugins/), [Observer hooks](https://hermes-agent.nousresearch.com/docs/developer-guide/observer-hooks)

## License

Released under the MIT license. Use, modify and redistribute freely; keep the copyright and license notice.


## Standalone installation

Back up any existing installation before cloning. Keep configuration and runtime data outside the checkout.

~~~sh
git clone https://github.com/Mapleawaa/hermes-token-billing.git ~/.hermes/plugins/token-billing
hermes plugins enable token-billing
~~~

Restart Hermes after enabling the plugin.
