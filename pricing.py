"""Token usage normalisation and price computation.

Prices are expressed per ``unit`` tokens (1,000,000 by default) in the price
book's currency (CNY for Alibaba Cloud Bailian / DashScope).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from .tzutil import minutes_of_day

logger = logging.getLogger(__name__)

DEFAULT_UNIT = 1_000_000

TIER_PEAK = "peak"
TIER_OFF_PEAK = "off_peak"
TIER_UNKNOWN = "unknown"
TIERS = (TIER_PEAK, TIER_OFF_PEAK, TIER_UNKNOWN)


def _as_int(value: Any) -> int:
    """Coerce provider numbers to a non-negative int; garbage becomes 0."""

    if value is None or isinstance(value, bool):
        return 0
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _pick(mapping: Mapping[str, Any], *names: str) -> Any:
    """Return the first present (non-None) value among ``names``.

    Provider payloads disagree on snake_case vs camelCase, and Hermes sanitises
    nested dicts, so every lookup is done through this helper.
    """

    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _nested(mapping: Mapping[str, Any], *path: str) -> Any:
    current: Any = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = _pick(current, key)
        if current is None:
            return None
    return current


@dataclass(frozen=True)
class Usage:
    """Normalised token usage for one provider request or an aggregated turn."""

    input_uncached: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    total: int = 0

    @classmethod
    def from_usage(cls, usage: Mapping[str, Any] | None) -> "Usage":
        """Build a :class:`Usage` from an OpenAI / Anthropic / DashScope payload.

        Recognised shapes (all optional):

        * OpenAI / DashScope OpenAI-compat:
          ``prompt_tokens``, ``completion_tokens``, ``total_tokens``,
          ``prompt_tokens_details.cached_tokens`` (a *subset* of prompt_tokens),
          ``completion_tokens_details.reasoning_tokens``
        * DashScope native:
          ``input_tokens``, ``output_tokens``, ``total_tokens``,
          ``prompt_tokens_details.cached_tokens``,
          ``output_tokens_details.reasoning_tokens``
          (cached tokens are again a subset of ``input_tokens``)
        * Anthropic-compatible:
          ``input_tokens``, ``output_tokens``, ``cache_read_input_tokens``,
          ``cache_creation_input_tokens`` (reported separately, *not* part of
          ``input_tokens``)
        * DeepSeek first-party:
          ``prompt_cache_hit_tokens``, ``prompt_cache_miss_tokens``
          (``prompt_tokens == hit + miss``)
        * Legacy DashScope (Singapore models): top-level ``cached_tokens``

        Bailian bills reasoning tokens as output and charges implicit-cache
        writes at the ordinary input rate, so ``reasoning`` never adds to the
        total and ``cache_write`` is normally 0 for DeepSeek.
        """

        if not isinstance(usage, Mapping) or not usage:
            return cls()

        prompt = _as_int(_pick(usage, "prompt_tokens", "promptTokens", "prompt"))
        input_tokens = _as_int(_pick(usage, "input_tokens", "inputTokens"))
        completion = _as_int(_pick(usage, "completion_tokens", "completionTokens", "completion"))
        output = _as_int(_pick(usage, "output_tokens", "outputTokens")) or completion
        total = _as_int(_pick(usage, "total_tokens", "totalTokens", "total"))

        cached = _as_int(
            _pick(usage, "prompt_cache_hit_tokens", "cached_tokens", "cachedTokens")
        )
        cached = max(
            cached,
            _as_int(_nested(usage, "prompt_tokens_details", "cached_tokens")),
            _as_int(_nested(usage, "promptTokensDetails", "cachedTokens")),
        )

        cache_read_reported = _as_int(
            _pick(usage, "cache_read_input_tokens", "cache_read_tokens", "cacheReadInputTokens")
        )
        cache_write = _as_int(
            _pick(
                usage,
                "cache_creation_input_tokens",
                "cache_write_tokens",
                "cacheCreationInputTokens",
            )
        )
        cache_write = max(
            cache_write,
            _as_int(_nested(usage, "prompt_tokens_details", "cache_creation",
                            "cache_creation_input_tokens")),
            _as_int(_nested(usage, "prompt_tokens_details", "cache_creation",
                            "ephemeral_5m_input_tokens")),
        )
        # Presence (not just a non-zero value) distinguishes the "cache buckets are
        # reported separately from input" shapes (Anthropic, Codex, and Hermes'
        # own CanonicalUsage payload) from the OpenAI/DashScope "cached is a
        # subset of prompt" shape.  A cache-miss-only request still reports
        # ``cache_read_tokens: 0`` / ``cache_write_tokens: 0`` keys, and treating
        # that as the subset shape would double count cache writes.
        has_separate_cache_buckets = any(
            key in usage
            for key in (
                "cache_read_input_tokens",
                "cache_read_tokens",
                "cacheReadInputTokens",
                "cache_creation_input_tokens",
                "cache_write_tokens",
                "cacheCreationInputTokens",
            )
        )

        hit = _as_int(_pick(usage, "prompt_cache_hit_tokens", "promptCacheHitTokens"))
        miss = _as_int(_pick(usage, "prompt_cache_miss_tokens", "promptCacheMissTokens"))

        reasoning = _as_int(_pick(usage, "reasoning_tokens", "reasoningTokens"))
        reasoning = max(
            reasoning,
            _as_int(_nested(usage, "completion_tokens_details", "reasoning_tokens")),
            _as_int(_nested(usage, "completionTokensDetails", "reasoningTokens")),
            _as_int(_nested(usage, "output_tokens_details", "reasoning_tokens")),
            _as_int(_nested(usage, "outputTokensDetails", "reasoningTokens")),
        )

        if hit or miss:
            # DeepSeek first-party split is authoritative when present.
            cache_read = hit
            input_uncached = miss
        elif has_separate_cache_buckets:
            # Anthropic / Codex / Hermes CanonicalUsage: input_tokens is the
            # uncached prompt and cache buckets are reported beside it.
            cache_read = cache_read_reported
            input_uncached = input_tokens or prompt
        else:
            # OpenAI / DashScope: cached_tokens is a subset of the prompt count.
            cache_read = cached
            base = prompt or input_tokens
            input_uncached = max(0, base - cache_read)

        if not output and total:
            output = max(0, total - input_uncached - cache_read - cache_write)

        return cls(
            input_uncached=input_uncached,
            cache_read=cache_read,
            cache_write=cache_write,
            output=output,
            reasoning=reasoning,
            total=total,
        )

    def to_dict(self) -> dict:
        return {
            "input_uncached": self.input_uncached,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "output": self.output,
            "reasoning": self.reasoning,
            "total": self.total,
        }

    def is_empty(self) -> bool:
        return self.summed_total() == 0

    def summed_total(self) -> int:
        """Token total computed from the individual buckets.

        ``reasoning`` is reported by providers *inside* ``output`` so it is not
        added again.  This is deliberately independent from ``total`` because
        providers disagree about what their own total counts.
        """

        return self.input_uncached + self.cache_read + self.cache_write + self.output

    def __add__(self, other: "Usage") -> "Usage":
        if not isinstance(other, Usage):
            return NotImplemented
        return Usage(
            input_uncached=self.input_uncached + other.input_uncached,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            output=self.output + other.output,
            reasoning=self.reasoning + other.reasoning,
            total=self.total + other.total,
        )


@dataclass(frozen=True)
class PriceTier:
    input: float = 0.0
    cache_read: float = 0.0
    cache_write: float | None = None
    output: float = 0.0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "PriceTier":
        data = data or {}
        cache_write = data.get("cache_write", None)
        try:
            cache_write = float(cache_write) if cache_write is not None else None
        except (TypeError, ValueError):
            cache_write = None
        return cls(
            input=_safe_float(data.get("input")),
            cache_read=_safe_float(data.get("cache_read", data.get("cache_hit"))),
            cache_write=cache_write,
            output=_safe_float(data.get("output")),
        )

    def write_price(self) -> float:
        """Price for cache-write tokens; absent prices bill at the input rate."""

        return self.input if self.cache_write is None else self.cache_write

    def to_dict(self) -> dict:
        return {
            "input": self.input,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "output": self.output,
        }


def _safe_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return number


@dataclass(frozen=True)
class ModelPricing:
    key: str
    display_name: str
    currency: str = "CNY"
    unit: float = DEFAULT_UNIT
    peak: PriceTier = field(default_factory=PriceTier)
    off_peak: PriceTier = field(default_factory=PriceTier)
    matches: tuple[str, ...] = ()

    def tier(self, name: str) -> PriceTier:
        return self.off_peak if name == TIER_OFF_PEAK else self.peak

    def to_dict(self) -> dict:
        return {
            "model": self.key,
            "display_name": self.display_name,
            "currency": self.currency,
            "unit": self.unit,
            "peak": self.peak.to_dict(),
            "off_peak": self.off_peak.to_dict(),
        }


def build_model_pricing(key: str, data: Mapping[str, Any], default_currency: str = "CNY") -> ModelPricing:
    data = data or {}
    unit = _safe_float(data.get("unit")) or DEFAULT_UNIT
    raw_matches = data.get("match") or ()
    if isinstance(raw_matches, str):
        raw_matches = (raw_matches,)
    matches = tuple(str(item) for item in raw_matches if str(item).strip())
    return ModelPricing(
        key=str(data.get("key") or key),
        display_name=str(data.get("display_name") or key),
        currency=str(data.get("currency") or default_currency),
        unit=unit,
        peak=PriceTier.from_dict(data.get("peak")),
        off_peak=PriceTier.from_dict(data.get("off_peak")),
        matches=matches,
    )


class PriceBook:
    """Resolves a model string to a :class:`ModelPricing` entry."""

    def __init__(self, models: Mapping[str, Any] | None = None,
                 default_model: str | None = None,
                 currency: str = "CNY"):
        self.currency = currency or "CNY"
        self.default_model = (default_model or "").strip() or None
        self._models: dict[str, ModelPricing] = {}
        for key, data in (models or {}).items():
            if not isinstance(data, Mapping):
                logger.warning("ignoring malformed pricing entry %r", key)
                continue
            try:
                self._models[str(key)] = build_model_pricing(str(key), data, self.currency)
            except Exception:  # noqa: BLE001 - bad user config must not break startup
                logger.warning("ignoring pricing entry %r", key, exc_info=True)

    # -- lookups -----------------------------------------------------------
    def keys(self) -> list[str]:
        return list(self._models.keys())

    def get(self, key: str | None) -> ModelPricing | None:
        if not key:
            return None
        return self._models.get(key) or self._models.get(key.lower())

    def resolve(self, model: str | None) -> ModelPricing | None:
        """Resolve ``model`` by exact key, substring match, then default entry.

        ``model`` may carry a provider prefix (``bailian/deepseek-v4.1-flash``)
        and a ``:tag`` suffix; both are tolerated.
        """

        raw = str(model or "").strip()
        if not raw:
            return self.get(self.default_model)
        direct = self.get(raw)
        if direct is not None:
            return direct
        lowered = raw.lower()
        for pricing in self._models.values():
            if pricing.key.lower() == lowered:
                return pricing
        candidates = [raw, raw.rsplit("/", 1)[-1], raw.rsplit(":", 1)[0],
                      raw.rsplit("/", 1)[-1].rsplit(":", 1)[0]]
        for candidate in candidates:
            needle = candidate.strip().lower()
            if not needle:
                continue
            for pricing in self._models.values():
                haystacks = [pricing.key.lower(), pricing.display_name.lower(), *(
                    match.lower() for match in pricing.matches
                )]
                for hay in haystacks:
                    if not hay:
                        continue
                    if hay == needle or needle == hay:
                        return pricing
                    if needle in hay or hay in needle:
                        return pricing
        return self.get(self.default_model)

    def table(self) -> list[dict]:
        return [pricing.to_dict() for pricing in self._models.values()]


# -- time tiers -----------------------------------------------------------

def is_off_peak(dt_local: datetime, start: str = "22:00", end: str = "08:00") -> bool:
    """True when ``dt_local`` falls inside the off-peak window.

    Supports windows that cross midnight (the Bailian default, 22:00–08:00).
    A window whose start equals its end is treated as "off-peak all day".
    """

    start_min = minutes_of_day(start, "22:00")
    end_min = minutes_of_day(end, "08:00")
    minute = dt_local.hour * 60 + dt_local.minute
    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= minute < end_min
    return minute >= start_min or minute < end_min


def classify_tier(dt_local: datetime, window: tuple[str, str] = ("22:00", "08:00")) -> str:
    start, end = (window or ("22:00", "08:00"))
    return TIER_OFF_PEAK if is_off_peak(dt_local, start, end) else TIER_PEAK


def tier_label(tier: str, labels: Mapping[str, str] | None = None) -> str:
    labels = labels or {}
    default = {"peak": "高峰期", "off_peak": "错峰期", "unknown": "未知时段"}
    return labels.get(tier) or default.get(tier) or tier


# -- cost -----------------------------------------------------------------

def compute_breakdown(pricing: ModelPricing | None, tier: str, usage: Usage) -> dict[str, float]:
    """Per-bucket cost in the pricing currency (unit-scaled)."""

    if pricing is None:
        return {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0}
    price = pricing.tier(tier)
    unit = pricing.unit or DEFAULT_UNIT
    return {
        "input": usage.input_uncached * price.input / unit,
        "cache_read": usage.cache_read * price.cache_read / unit,
        "cache_write": usage.cache_write * price.write_price() / unit,
        "output": usage.output * price.output / unit,
    }


def compute_cost(pricing: ModelPricing | None, tier: str, usage: Usage) -> float | None:
    """Total cost, or ``None`` when no pricing entry matches the model."""

    if pricing is None:
        return None
    parts = compute_breakdown(pricing, tier, usage)
    return sum(parts.values())


def describe_pricing(pricing: ModelPricing | None, currency: str = "CNY") -> str:
    if pricing is None:
        return "未配置价格"
    peak, off = pricing.peak, pricing.off_peak
    return (
        f"{pricing.display_name}: 高峰 输入 {peak.input:g} / 缓存命中 {peak.cache_read:g} / "
        f"输出 {peak.output:g}；错峰 输入 {off.input:g} / 缓存命中 {off.cache_read:g} / "
        f"输出 {off.output:g}（每百万 token，{pricing.currency or currency}）"
    )
