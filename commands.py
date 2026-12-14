"""Plain-text rendering shared by the ``/billing`` slash command and the CLI.

Everything here returns a string: slash-command handlers in Hermes return their
text directly to the chat UI, and the CLI prints it.
"""

from __future__ import annotations

import logging
from typing import Mapping

from . import pricing as pricing_mod
from . import tzutil

logger = logging.getLogger(__name__)

COMMAND_NAME = "billing"

PERIOD_ALIASES = {
    "today": "today",
    "今日": "today",
    "今天": "today",
    "yesterday": "yesterday",
    "昨日": "yesterday",
    "昨天": "yesterday",
    "week": "week",
    "本周": "week",
    "7d": "week",
    "month": "month",
    "本月": "month",
    "last_month": "last_month",
    "上月": "last_month",
    "last-month": "last_month",
    "all": "all",
    "全部": "all",
    "总计": "all",
    "session": "session",
    "会话": "session",
}

TIER_NAMES = {
    pricing_mod.TIER_PEAK: "高峰",
    pricing_mod.TIER_OFF_PEAK: "错峰",
    pricing_mod.TIER_UNKNOWN: "未知",
}
SOURCE_NAMES = {"main": "主对话", "auxiliary": "辅助"}

HELP_TEXT = """\
/billing — token 用量与费用统计

用法：
  /billing                     本次会话 + 今日 + 本月概览
  /billing today               今日明细
  /billing yesterday           昨日明细
  /billing week                最近 7 天
  /billing month               本月
  /billing last_month          上一个自然月
  /billing all                 全部历史
  /billing 2026-10-18          指定日期
  /billing 2026-10            指定月份
  /billing session             当前会话累计（含本次轮次）
  /billing report day [日期]   立即归档某日（默认昨日）并写出 markdown
  /billing report month [月份] 立即归档某月（默认上月）
  /billing price [模型]        价格表（可看单个模型）
  /billing status              插件状态
  /billing help                本帮助

时段：错峰 {off_peak}（{tz}），其余为高峰。费用按配置的模型价格表计算。"""


def _money(value, plugin) -> str:
    try:
        amount = float(value or 0.0)
    except (TypeError, ValueError):
        amount = 0.0
    symbol = "¥" if str(plugin.config.currency).upper() in ("CNY", "RMB") else "$"
    return f"{symbol}{amount:.6f}"


def _int(value) -> str:
    try:
        return f"{int(round(float(value or 0))):,}"
    except (TypeError, ValueError):
        return "0"


def _bar(width: int = 18) -> str:
    return "─" * width


def format_summary(plugin, summary: Mapping, title: str | None = None) -> str:
    """Render one aggregate payload as aligned plain text."""

    period = summary.get("period") or {}
    kind = period.get("kind") or "all"
    key = period.get("key") or ""
    if title is None:
        title = {
            "day": "日报",
            "month": "月报",
            "session": "会话统计",
            "range": "区间统计",
            "week": "近 7 天",
            "all": "全部历史",
        }.get(kind, "统计")
        if kind in ("day", "month") and key:
            title = f"{title} · {key}"
        elif kind == "session":
            title = f"{title} · {str(key)[:18]}"

    lines: list[str] = []
    lines.append(f"📊 {title}")
    start, end = period.get("start"), period.get("end")
    if start or end:
        lines.append(f"区间：{start or '…'} ~ {end or '…'}（{plugin.config.get('pricing.timezone', tzutil.DEFAULT_TZ)}）")
    lines.append(
        "请求 {requests} · 合计 {tokens} tokens · 费用 {cost}".format(
            requests=_int(summary.get("requests")),
            tokens=_int(summary.get("total_tokens")),
            cost=_money(summary.get("cost_cny"), plugin),
        )
    )

    rows = [
        ("输入(未命中)", summary.get("input_uncached")),
        ("缓存命中", summary.get("cache_read")),
        ("缓存写入", summary.get("cache_write")),
        ("输出", summary.get("output")),
        ("推理(含于输出)", summary.get("reasoning")),
    ]
    lines.append(_bar(30))
    for label, value in rows:
        lines.append(f"  {label:<12}{_int(value):>14}")
    lines.append(f"  {'合计':<12}{_int(summary.get('total_tokens')):>14}")

    unpriced = int(summary.get("unpriced_requests") or 0)
    if unpriced:
        lines.append(f"⚠️ 未估价请求 {_int(unpriced)} 次（模型未配置价格，费用未计入）")

    by_model = summary.get("by_model") or []
    if by_model:
        lines.append(_bar(30))
        lines.append("按模型：")
        for item in by_model:
            model = item.get("model") or "（未知）"
            lines.append(
                f"  {model}：{_int(item.get('total_tokens'))} tokens · "
                f"{_money(item.get('cost_cny'), plugin)} · {_int(item.get('requests'))} 次"
            )

    by_tier = summary.get("by_tier") or []
    if len(by_tier) > 1:
        lines.append(_bar(30))
        parts = []
        for item in by_tier:
            tier = str(item.get("tier") or "unknown")
            parts.append(
                f"{TIER_NAMES.get(tier, tier)} {_money(item.get('cost_cny'), plugin)}"
                f"（{_int(item.get('total_tokens'))} tokens）"
            )
        lines.append("按时段：" + " · ".join(parts))

    by_source = summary.get("by_source") or []
    if len(by_source) > 1 or (by_source and by_source[0].get("source") == "auxiliary"):
        parts = []
        for item in by_source:
            source = str(item.get("source") or "main")
            parts.append(
                f"{SOURCE_NAMES.get(source, source)} {_money(item.get('cost_cny'), plugin)}"
                f"（{_int(item.get('requests'))} 次）"
            )
        lines.append("按来源：" + " · ".join(parts))
    return "\n".join(lines)


def format_overview(plugin) -> str:
    """Default ``/billing`` output: session + today + month."""

    lines = [f"🧾 token-billing · 费用概览（{plugin.config.get('pricing.timezone', tzutil.DEFAULT_TZ)}）"]
    session_id = getattr(plugin, "_last_session_id", "") or ""
    if session_id:
        try:
            session = plugin.session_report(session_id)
        except Exception:  # noqa: BLE001
            session = None
        if session and session.get("requests"):
            bucket = session.get("current_turn") or {}
            lines.append(
                f"本次会话：{_int(session.get('total_tokens'))} tokens · "
                f"{_money(session.get('cost_cny'), plugin)} · {_int(session.get('requests'))} 次请求"
            )
            if bucket.get("requests"):
                usage = bucket.get("usage") or {}
                turn_tokens = sum(int(usage.get(k) or 0) for k in
                                  ("input_uncached", "cache_read", "cache_write", "output"))
                lines.append(
                    f"本次轮次：{_int(turn_tokens)} tokens · "
                    f"{_money(bucket.get('cost_cny'), plugin)} · {_int(bucket.get('requests'))} 次请求"
                )
    for label, period in (("今日", "today"), ("本月", "month")):
        summary = plugin.period_report(period)
        lines.append(
            f"{label}：{_int(summary.get('total_tokens'))} tokens · "
            f"{_money(summary.get('cost_cny'), plugin)} · {_int(summary.get('requests'))} 次请求"
        )
    lines.append("")
    tier_now = plugin.config.classify(plugin.local_now())
    lines.append("时段：错峰 " + "–".join(plugin.config.off_peak_window())
                 + f"（当前{'错峰' if tier_now == pricing_mod.TIER_OFF_PEAK else '高峰'}）")
    lines.append("输入 /billing help 查看全部命令。")
    return "\n".join(lines)


def format_price(plugin, model: str | None = None) -> str:
    book = plugin.config.price_book
    currency = plugin.config.currency
    if model:
        pricing = book.resolve(model)
        if pricing is None:
            return (f"未找到模型 {model} 的价格配置。已配置：{', '.join(book.keys()) or '（空）'}")
        return pricing_mod.describe_pricing(pricing, currency)

    lines = ["💵 价格表（每百万 token）", _bar(46)]
    lines.append(f"{'模型':<26}{'时段':<6}{'输入':>7}{'缓存':>7}{'输出':>7}")
    for key in book.keys():
        pricing = book.get(key)
        if pricing is None:
            continue
        for tier_name, tier_label in ((pricing_mod.TIER_OFF_PEAK, "错峰"),
                                      (pricing_mod.TIER_PEAK, "高峰")):
            tier = pricing.tier(tier_name)
            lines.append(
                f"{key:<26}{tier_label:<6}{tier.input:>7g}{tier.cache_read:>7g}"
                f"{tier.output:>7g}"
            )
    lines.append(_bar(46))
    if book.default_model:
        lines.append(f"兜底模型：{book.default_model}（未匹配到模型时按此计价）")
    else:
        lines.append("未设置兜底模型：未匹配的模型不计价（footer 显示“未配置价格”）。")
    lines.append(f"币种：{currency}；时段：错峰 " + "–".join(plugin.config.off_peak_window())
                 + f"（{plugin.config.get('pricing.timezone', tzutil.DEFAULT_TZ)}）")
    return "\n".join(lines)


def format_status(plugin) -> str:
    info = plugin.status()
    lines = ["⚙️ token-billing 状态", _bar(40)]
    lines.append(f"插件启用：{'是' if info.get('enabled') else '否'}；footer："
                 f"{'开' if info.get('footer_enabled') else '关'}")
    lines.append(f"当前时段：{TIER_NAMES.get(str(info.get('tier_now')), info.get('tier_now'))}"
                 f"（错峰 {'–'.join(info.get('off_peak_window') or [])}）")
    lines.append(f"数据目录：{info.get('data_dir')}")
    lines.append(f"账本：{info.get('db_path')}")
    lines.append(f"报告目录：{info.get('reports_dir')}")
    lines.append(f"账本记录：{_int(info.get('ledger_rows'))} 条；已归档报告："
                 f"{_int(info.get('report_count'))} 份")
    if info.get("earliest_day"):
        lines.append(f"最早数据：{info.get('earliest_day')}")
    lines.append(f"调度器：{'运行中' if info.get('scheduler_running') else '未运行'}"
                 f"（每日 {plugin.config.daily_time} / 月末 {plugin.config.monthly_time}）")
    lines.append(f"统计辅助调用：{'是' if info.get('include_auxiliary') else '否'}；"
                 f"去重：{'是' if plugin.config.dedupe_by_request_id else '否'}")
    lines.append(f"已配置模型：{', '.join(info.get('models') or []) or '（空）'}")
    return "\n".join(lines)


def _period_arg(plugin, token: str) -> str | None:
    lowered = token.strip().lower()
    if lowered in PERIOD_ALIASES:
        return PERIOD_ALIASES[lowered]
    if tzutil.parse_day(token) or tzutil.parse_month(token):
        return token
    return None


def handle(plugin, raw_args: str) -> str:
    """Slash-command entry point. Never raises."""

    text = (raw_args or "").strip()
    try:
        if not text or text.lower() in ("overview", "概览"):
            return format_overview(plugin)
        parts = text.split()
        head = parts[0].lower()
        rest = parts[1:]

        if head in ("help", "-h", "--help", "?"):
            return HELP_TEXT.format(
                off_peak="–".join(plugin.config.off_peak_window()),
                tz=plugin.config.get("pricing.timezone", tzutil.DEFAULT_TZ),
            )
        if head == "price":
            return format_price(plugin, rest[0] if rest else None)
        if head in ("status", "状态"):
            return format_status(plugin)
        if head in ("report", "归档", "finalize"):
            period_type = (rest[0].lower() if rest else "day")
            key = rest[1] if len(rest) > 1 else None
            if period_type in ("month", "月", "monthly"):
                period_type = "month"
            else:
                period_type = "day"
            payload = plugin.finalize_report(period_type, key)
            label = "月报" if period_type == "month" else "日报"
            body = format_summary(plugin, payload, title=f"已归档{label} · {payload.get('period', {}).get('key')}")
            if payload.get("report_path"):
                body += f"\n\n📄 报告文件：{payload['report_path']}"
            return body
        if head in ("export", "导出"):
            target = rest[0].lower() if rest else "json"
            summary = plugin.period_report("today")
            if target == "csv":
                return plugin.ledger.export_csv(summary)[:4000]
            return plugin.ledger.export_json(summary)[:4000]
        if head in ("session", "会话"):
            session_id = rest[0] if rest else getattr(plugin, "_last_session_id", "")
            if not session_id:
                return ("当前没有活跃会话。用法：/billing session [session_id]\n"
                        "提示：会话 ID 可在 ~/.hermes/sessions 中查看。")
            return format_summary(plugin, plugin.session_report(session_id), title="会话统计")
        if head in ("models", "model", "模型"):
            return format_price(plugin)

        period = _period_arg(plugin, text)
        if period is None:
            return f"未知参数：{text}\n\n" + HELP_TEXT.format(
                off_peak="–".join(plugin.config.off_peak_window()),
                tz=plugin.config.get("pricing.timezone", tzutil.DEFAULT_TZ),
            )
        return format_summary(plugin, plugin.period_report(period))
    except Exception:  # noqa: BLE001 - a command must never crash the session
        logger.warning("/billing command failed for %r", text, exc_info=True)
        return "读取用量统计失败，详情见 ~/.hermes/logs/agent.log"
