"""Markdown rendering and persistence of daily / monthly reports.

Reports are written next to the ledger (``<data_dir>/reports/``) so a user can
diff, archive or attach them without touching the database.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from . import pricing as pricing_mod
from . import tzutil

logger = logging.getLogger(__name__)

PERIOD_TITLES = {"day": "日报", "month": "月报"}
TIER_NAMES = {
    pricing_mod.TIER_PEAK: "高峰时段",
    pricing_mod.TIER_OFF_PEAK: "错峰时段",
    pricing_mod.TIER_UNKNOWN: "未知时段",
}
SOURCE_NAMES = {"main": "主对话", "auxiliary": "辅助调用"}


def format_int(value) -> str:
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return "0"


def format_money(value, symbol: str = "¥") -> str:
    try:
        amount = float(value or 0.0)
    except (TypeError, ValueError):
        amount = 0.0
    return f"{symbol}{amount:.6f}"


def _period_heading(period_type: str, key: str) -> str:
    kind = PERIOD_TITLES.get(period_type, period_type)
    if period_type == "day":
        return f"# Hermes 用量{kind} · {key}"
    if period_type == "month":
        return f"# Hermes 用量{kind} · {key}"
    return f"# Hermes 用量报告 · {key}"


def render_markdown(
    period_type: str,
    key: str,
    payload: Mapping,
    *,
    timezone_name: str = tzutil.DEFAULT_TZ,
) -> str:
    """Render a stored/aggregated payload as a Chinese markdown report."""

    payload = payload or {}
    period = payload.get("period") or {}
    lines: list[str] = []
    lines.append(_period_heading(period_type, key))
    lines.append("")

    start, end = period.get("start"), period.get("end")
    if period_type == "month" and len(str(key)) == 7:
        year, month = str(key)[:4], str(key)[5:7]
        try:
            start, end = tzutil.month_bounds(int(year), int(month))
        except (TypeError, ValueError):
            pass
    scope = f"{start} ~ {end}" if start and end else str(key)
    generated = payload.get("generated_at") or tzutil.iso_utc(datetime.now(timezone.utc))
    lines.append(f"- 统计区间：{scope}（{timezone_name or tzutil.DEFAULT_TZ}）")
    lines.append(f"- 生成时间：{generated}")
    lines.append(f"- 请求数：{format_int(payload.get('requests', 0))}")
    if payload.get("finalized"):
        lines.append("- 状态：已归档（周期已结束，数值不再变化）")
    lines.append("")

    lines.append("## 用量")
    lines.append("")
    lines.append("| 项目 | Tokens |")
    lines.append("| --- | ---: |")
    lines.append(f"| 输入（未命中缓存） | {format_int(payload.get('input_uncached', 0))} |")
    lines.append(f"| 缓存命中 | {format_int(payload.get('cache_read', 0))} |")
    lines.append(f"| 缓存写入 | {format_int(payload.get('cache_write', 0))} |")
    lines.append(f"| 输出 | {format_int(payload.get('output', 0))} |")
    lines.append(f"| 推理（含在输出内） | {format_int(payload.get('reasoning', 0))} |")
    lines.append(f"| **合计** | **{format_int(payload.get('total_tokens', 0))}** |")
    lines.append("")

    lines.append("## 费用")
    lines.append("")
    lines.append(f"- 总费用：**{format_money(payload.get('cost_cny', 0.0))}**")
    unpriced = int(payload.get("unpriced_requests") or 0)
    if unpriced:
        lines.append(f"- 未估价请求：{format_int(unpriced)}（该模型未配置价格，费用未计入）")
    lines.append("")

    by_model = payload.get("by_model") or []
    if by_model:
        lines.append("## 按模型")
        lines.append("")
        lines.append("| 模型 | 请求 | 输入 | 缓存命中 | 输出 | 合计 | 费用 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for item in by_model:
            lines.append(
                "| {model} | {requests} | {input} | {cache} | {output} | {total} | {cost} |".format(
                    model=item.get("model") or "（未知）",
                    requests=format_int(item.get("requests", 0)),
                    input=format_int(item.get("input_uncached", 0)),
                    cache=format_int(item.get("cache_read", 0)),
                    output=format_int(item.get("output", 0)),
                    total=format_int(item.get("total_tokens", 0)),
                    cost=format_money(item.get("cost_cny", 0.0)),
                )
            )
        lines.append("")

    by_tier = payload.get("by_tier") or []
    if by_tier:
        lines.append("## 按时段")
        lines.append("")
        lines.append("| 时段 | 请求 | 合计 Tokens | 费用 |")
        lines.append("| --- | ---: | ---: | ---: |")
        for item in by_tier:
            tier = str(item.get("tier") or pricing_mod.TIER_UNKNOWN)
            lines.append(
                f"| {TIER_NAMES.get(tier, tier)} | {format_int(item.get('requests', 0))} | "
                f"{format_int(item.get('total_tokens', 0))} | "
                f"{format_money(item.get('cost_cny', 0.0))} |"
            )
        lines.append("")

    by_source = payload.get("by_source") or []
    if by_source:
        lines.append("## 按来源")
        lines.append("")
        lines.append("| 来源 | 请求 | 合计 Tokens | 费用 |")
        lines.append("| --- | ---: | ---: | ---: |")
        for item in by_source:
            source = str(item.get("source") or "main")
            lines.append(
                f"| {SOURCE_NAMES.get(source, source)} | {format_int(item.get('requests', 0))} | "
                f"{format_int(item.get('total_tokens', 0))} | "
                f"{format_money(item.get('cost_cny', 0.0))} |"
            )
        lines.append("")

    lines.append("---")
    lines.append("由 token-billing 插件自动生成。价格按配置中的模型价格表与高峰/错峰时段计算。")
    return "\n".join(lines).rstrip() + "\n"


def filename_for(period_type: str, key: str) -> str:
    prefix = {"day": "daily", "month": "monthly"}.get(period_type, period_type)
    safe = str(key).replace("/", "-")
    return f"{prefix}-{safe}.md"


def write(
    period_type: str,
    key: str,
    payload: Mapping,
    directory: str | Path,
    *,
    timezone_name: str = tzutil.DEFAULT_TZ,
) -> Path:
    """Write a report file and return its path."""

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename_for(period_type, key)
    text = render_markdown(period_type, key, payload, timezone_name=timezone_name)
    path.write_text(text, encoding="utf-8")
    return path
