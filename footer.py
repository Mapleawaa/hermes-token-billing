"""Footer rendering for the assistant's final message.

The footer is deliberately plain text + emoji so it renders identically in the
CLI, the TUI/Desktop panes, Telegram, Discord and Slack.
"""

from __future__ import annotations

import logging
from typing import Mapping

from . import pricing as pricing_mod
from .config import Config
from .tracker import TurnBucket

logger = logging.getLogger(__name__)

DEFAULT_SEPARATOR = "———"
FOOTER_MARKER = "📊"
CURRENCY_SYMBOLS = {"CNY": "¥", "RMB": "¥", "USD": "$", "EUR": "€", "JPY": "¥"}

LABELS = {
    "zh": {
        "usage": "本次用量",
        "input": "输入",
        "cache_read": "缓存命中",
        "cache_write": "缓存写入",
        "reasoning": "推理",
        "output": "输出",
        "total": "合计",
        "cost": "本次费用",
        "today": "今日累计",
        "session": "会话累计",
        "requests": "次请求",
        "request": "次请求",
        "unpriced": "未配置价格",
        "models": "个模型",
        "tokens": "tokens",
        "peak": "高峰时段",
        "off_peak": "错峰时段",
        "mixed": "高峰+错峰时段",
        "unknown": "未知时段",
        "currency": "¥",
        "colon": "：",
        "lparen": "（",
        "rparen": "）",
        "detailed": "输入 {input_cost} · 缓存命中 {cache_cost} · 输出 {output_cost}",
    },
    "en": {
        "usage": "Turn usage",
        "input": "Input",
        "cache_read": "Cache hit",
        "cache_write": "Cache write",
        "reasoning": "Reasoning",
        "output": "Output",
        "total": "Total",
        "cost": "Turn cost",
        "today": "Today total",
        "session": "Session total",
        "requests": "requests",
        "request": "request",
        "unpriced": "no pricing for",
        "models": "models",
        "tokens": "tokens",
        "peak": "peak",
        "off_peak": "off-peak",
        "mixed": "peak+off-peak",
        "unknown": "unknown tier",
        "currency": "$",
        "colon": ": ",
        "lparen": " (",
        "rparen": ")",
        "detailed": "input {input_cost} · cache {cache_cost} · output {output_cost}",
    },
}


def currency_symbol(currency: str | None) -> str:
    code = (currency or "CNY").upper()
    return CURRENCY_SYMBOLS.get(code, "")


def format_int(value: int | float) -> str:
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return "0"


def format_cost(value: float | None, currency: str = "CNY", *, precise: bool = False) -> str:
    """Format a money amount with a fixed 6 decimals.

    A single provider request can cost a fraction of a cent (¥0.000012), so a
    fixed precision is used everywhere to keep the footer columns comparable.
    Values that would render as ``0.000000`` become ``<¥0.000001`` so a real
    cost is never displayed as free.
    """

    symbol = currency_symbol(currency)
    if value is None:
        return f"{symbol}0.000000"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return f"{symbol}0.000000"
    if amount < 0:
        amount = 0.0
    digits = 8 if precise else 6
    text = f"{amount:.{digits}f}"
    if amount > 0 and float(text) == 0.0:
        return f"<{symbol}{10 ** -digits:.{digits}f}"
    return f"{symbol}{text}"


def _labels(config: Config) -> dict:
    language = str(config.get("footer.language", "zh") or "zh").lower()
    if language not in LABELS:
        language = "zh"
    labels = dict(LABELS[language])
    labels["currency"] = currency_symbol(config.currency) or labels["currency"]
    return labels


def _tier_phrase(bucket: TurnBucket, config: Config, labels: Mapping[str, str]) -> str:
    tiers = {tier for tier in bucket.tiers if tier and tier != pricing_mod.TIER_UNKNOWN}
    custom = config.tier_labels()
    if not tiers:
        return str(labels["unknown"])
    if len(tiers) > 1:
        return str(labels["mixed"])
    tier = next(iter(tiers))
    if tier == pricing_mod.TIER_PEAK:
        return str(custom.get("peak") or labels["peak"])
    if tier == pricing_mod.TIER_OFF_PEAK:
        return str(custom.get("off_peak") or labels["off_peak"])
    return str(labels["unknown"])


def _model_phrase(bucket: TurnBucket, config: Config, labels: Mapping[str, str]) -> str:
    models = sorted(m for m in bucket.models if m)
    if not models:
        return ""
    if len(models) == 1:
        pricing = config.model_pricing(models[0])
        return pricing.display_name if pricing else models[0].rsplit("/", 1)[-1]
    return f"{len(models)} {labels['models']}"


def _cost_clause(bucket: TurnBucket, config: Config, labels: Mapping[str, str]) -> str:
    parts: list[str] = []
    if bool(config.get("footer.show_tier", True)):
        parts.append(_tier_phrase(bucket, config, labels))
    model_phrase = _model_phrase(bucket, config, labels)
    if model_phrase:
        parts.append(model_phrase)
    return " · ".join(parts)


def render(
    bucket: TurnBucket | None,
    config: Config,
    *,
    today_cost_cny: float | None = None,
    session_total: Mapping[str, object] | None = None,
) -> str:
    """Render the footer block (without the leading separator)."""

    labels = _labels(config)
    colon = labels["colon"]
    lparen = labels["lparen"]
    rparen = labels["rparen"]
    currency = config.currency
    if bucket is None or bucket.requests == 0:
        return ""
    usage = bucket.usage

    pieces = [f"{labels['input']} {format_int(usage.input_uncached)}"]
    if bool(config.get("footer.show_cache", True)):
        if usage.cache_read:
            pieces.append(f"{labels['cache_read']} {format_int(usage.cache_read)}")
        if usage.cache_write:
            pieces.append(f"{labels['cache_write']} {format_int(usage.cache_write)}")
    pieces.append(f"{labels['output']} {format_int(usage.output)}")
    if usage.reasoning:
        pieces.append(f"{labels['reasoning']} {format_int(usage.reasoning)}")
    pieces.append(f"{labels['total']} {format_int(usage.summed_total())} {labels['tokens']}")
    usage_line = f"{FOOTER_MARKER} {labels['usage']}{colon}" + " · ".join(pieces)

    if bucket.priced and bucket.unpriced_requests == 0:
        cost_text = format_cost(bucket.cost_cny, currency)
        clause = _cost_clause(bucket, config, labels)
    elif bucket.priced:
        cost_text = f"≥ {format_cost(bucket.cost_cny, currency)}"
        clause = _cost_clause(bucket, config, labels)
    else:
        # Nothing in this turn had a price entry: name the model once, and keep
        # the tier phrase because it is still useful context.
        model_phrase = _model_phrase(bucket, config, labels)
        cost_text = labels["unpriced"] + (f"{lparen}{model_phrase}{rparen}" if model_phrase else "")
        tier_phrase = _tier_phrase(bucket, config, labels) if bool(
            config.get("footer.show_tier", True)) else ""
        clause = tier_phrase
    cost_line = f"💸 {labels['cost']}{colon}{cost_text}" + (
        f"{lparen}{clause}{rparen}" if clause else "")

    lines = [usage_line, cost_line]

    if bool(config.get("footer.style", "compact") == "detailed") and bucket.cost_breakdown:
        breakdown = bucket.cost_breakdown
        detailed = str(labels["detailed"]).format(
            input_cost=format_cost(breakdown.get("input", 0.0), currency),
            cache_cost=format_cost(
                float(breakdown.get("cache_read", 0.0)) + float(breakdown.get("cache_write", 0.0)),
                currency,
            ),
            output_cost=format_cost(breakdown.get("output", 0.0), currency),
        )
        lines.append(f"🧮 {detailed}")

    if bool(config.get("footer.show_cumulative_today", True)) and today_cost_cny is not None:
        lines.append(f"📅 {labels['today']}{colon}{format_cost(today_cost_cny, currency)}")

    if session_total and config.session_summary_in_footer:
        try:
            session_cost = float(session_total.get("cost_cny") or 0.0)
            requests = int(session_total.get("requests") or 0)
        except (TypeError, ValueError, AttributeError):
            session_cost, requests = 0.0, 0
        if requests:
            noun = labels.get("request") or labels["requests"]
            if requests != 1:
                noun = labels["requests"]
            lines.append(
                f"🗂️ {labels['session']}{colon}{format_cost(session_cost, currency)}"
                f"{lparen}{format_int(requests)} {noun}{rparen}"
            )

    template = config.get("footer.template", None)
    if template:
        try:
            return str(template).format(
                input=format_int(usage.input_uncached),
                cache_read=format_int(usage.cache_read),
                cache_write=format_int(usage.cache_write),
                output=format_int(usage.output),
                total=format_int(usage.summed_total()),
                reasoning=format_int(usage.reasoning),
                cost=format_cost(bucket.cost_cny, currency) if bucket.priced else "-",
                tier=_tier_phrase(bucket, config, labels),
                model=_model_phrase(bucket, config, labels),
                currency=currency_symbol(currency),
                requests=format_int(bucket.requests),
            )
        except (KeyError, IndexError, ValueError):
            logger.warning("footer.template could not be rendered; using built-in layout",
                           exc_info=True)

    return "\n".join(lines)


def separator(config: Config | None = None) -> str:
    if config is None:
        return DEFAULT_SEPARATOR
    value = str(config.get("footer.separator", DEFAULT_SEPARATOR) or "").strip()
    return value or DEFAULT_SEPARATOR


def contains_footer(response_text: str, config: Config | None = None) -> bool:
    if not response_text:
        return False
    sep = separator(config)
    lines = response_text.splitlines()
    return any(line.strip() == sep for line in lines[-10:]) or FOOTER_MARKER in "\n".join(
        lines[-6:]
    )


def strip(response_text: str, config: Config | None = None) -> str:
    """Remove a previously appended footer (idempotent re-render)."""

    if not response_text:
        return ""
    sep = separator(config)
    lines = response_text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip() == sep:
            return "\n".join(lines[:index]).rstrip()
    return response_text

def append(response_text: str, footer: str, config: Config | None = None) -> str:
    """Append ``footer`` to ``response_text``, replacing an existing one."""

    sep = separator(config)
    body = strip(response_text or "", config)
    if not footer:
        return body if body != (response_text or "") else (response_text or "")
    block = f"{sep}\n{footer.strip()}"
    if not body:
        return block
    return f"{body}\n\n{block}"
