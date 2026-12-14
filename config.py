"""Configuration handling.

Everything lives under ``plugins.entries.token-billing.settings`` in
``~/.hermes/config.yaml``.  The defaults below are the complete, documented
schema; user values are deep-merged on top so a partial override never loses a
nested default.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Callable, Mapping

from . import pricing as pricing_mod
from .tzutil import DEFAULT_TZ, minutes_of_day, resolve_tz

logger = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "currency": "CNY",
    "footer": {
        "enabled": True,
        "language": "zh",
        "style": "compact",
        "separator": "———",
        "show_cache": True,
        "show_tier": True,
        "show_cumulative_today": True,
        "template": None,
    },
    "pricing": {
        "timezone": DEFAULT_TZ,
        "off_peak_start": "22:00",
        "off_peak_end": "08:00",
        "tier_labels": {},  # empty = use the footer language's built-in labels
        "default_model": None,
        "models": {
            "deepseek-v4.1-flash": {
                "display_name": "DeepSeek-V4.1-flash",
                "currency": "CNY",
                "unit": 1000000,
                "match": [
                    "deepseek-v4.1-flash",
                    "deepseek-v4.1-flash-1017",
                    "deepseek-v4.1",
                ],
                "peak": {"input": 2.0, "cache_read": 0.2, "output": 8.0},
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
        "daily_time": "00:00",
        "monthly_time": "23:59",
        "catch_up": True,
        "keep_days": 400,
    },
}

_TOP_LEVEL_KEYS = ("enabled", "currency", "footer", "pricing", "tracking", "scheduler")


def deep_merge(base: dict, override: Mapping[str, Any] | None) -> dict:
    """Recursively merge ``override`` into a copy of ``base``."""

    result = copy.deepcopy(base)
    if not isinstance(override, Mapping):
        return result
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on", "y"):
            return True
        if lowered in ("0", "false", "no", "off", "n"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Config:
    """Read-only view over the merged configuration."""

    def __init__(self, data: Mapping[str, Any] | None = None):
        self._data = deep_merge(DEFAULTS, data)
        self._tz = None
        self._price_book = None

    # -- generic access ----------------------------------------------------
    def get(self, path: str, default: Any = None) -> Any:
        current: Any = self._data
        for part in str(path).split("."):
            if not isinstance(current, Mapping):
                return default
            if part not in current:
                return default
            current = current[part]
        return default if current is None else current

    def to_dict(self) -> dict:
        return copy.deepcopy(self._data)

    # -- typed sections ----------------------------------------------------
    @property
    def enabled(self) -> bool:
        return _coerce_bool(self._data.get("enabled"), True)

    @property
    def currency(self) -> str:
        return str(self._data.get("currency") or "CNY")

    @property
    def footer(self) -> dict:
        return dict(self._data.get("footer") or {})

    @property
    def pricing(self) -> dict:
        return dict(self._data.get("pricing") or {})

    @property
    def tracking(self) -> dict:
        return dict(self._data.get("tracking") or {})

    @property
    def scheduler(self) -> dict:
        return dict(self._data.get("scheduler") or {})

    # -- pricing helpers ---------------------------------------------------
    @property
    def price_book(self) -> "pricing_mod.PriceBook":
        if self._price_book is None:
            section = self.pricing
            models = section.get("models") or {}
            if not isinstance(models, Mapping):
                models = {}
            self._price_book = pricing_mod.PriceBook(
                models=models,
                default_model=section.get("default_model"),
                currency=self.currency,
            )
        return self._price_book

    def model_pricing(self, model: str | None):
        return self.price_book.resolve(model)

    @property
    def tz(self):
        if self._tz is None:
            self._tz = resolve_tz(self.pricing.get("timezone"))
        return self._tz

    def off_peak_window(self) -> tuple[str, str]:
        section = self.pricing
        start = str(section.get("off_peak_start") or "22:00")
        end = str(section.get("off_peak_end") or "08:00")
        return start, end

    def off_peak_minutes(self) -> tuple[int, int]:
        start, end = self.off_peak_window()
        return minutes_of_day(start, "22:00"), minutes_of_day(end, "08:00")

    def tier_labels(self) -> dict:
        labels = self.pricing.get("tier_labels") or {}
        return dict(labels) if isinstance(labels, Mapping) else {}

    def classify(self, dt_local) -> str:
        return pricing_mod.classify_tier(dt_local, self.off_peak_window())

    # -- feature flags -----------------------------------------------------
    @property
    def include_auxiliary(self) -> bool:
        return _coerce_bool(self.tracking.get("include_auxiliary"), True)

    @property
    def dedupe_by_request_id(self) -> bool:
        return _coerce_bool(self.tracking.get("dedupe_by_request_id"), True)

    @property
    def session_summary_in_footer(self) -> bool:
        return _coerce_bool(self.tracking.get("session_summary_in_footer"), True)

    @property
    def strip_footer_from_history(self) -> bool:
        return _coerce_bool(self.tracking.get("strip_footer_from_history"), True)

    @property
    def footer_enabled(self) -> bool:
        return _coerce_bool(self.footer.get("enabled"), True)

    @property
    def scheduler_enabled(self) -> bool:
        return _coerce_bool(self.scheduler.get("enabled"), True)

    @property
    def catch_up(self) -> bool:
        return _coerce_bool(self.scheduler.get("catch_up"), True)

    @property
    def keep_days(self) -> int:
        return max(0, _coerce_int(self.scheduler.get("keep_days"), 400))

    @property
    def daily_time(self) -> str:
        return str(self.scheduler.get("daily_time") or "00:00")

    @property
    def monthly_time(self) -> str:
        return str(self.scheduler.get("monthly_time") or "23:59")


def build_config(
    get_config: Callable[..., Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    config: Config | Mapping[str, Any] | None = None,
) -> Config:
    """Assemble a :class:`Config` from ``ctx.get_config`` + explicit overrides.

    ``get_config`` is Hermes' plugin-scoped reader with the signature
    ``get_config(path, default=...)``.  Every read is isolated so a broken
    settings block degrades to defaults instead of disabling the plugin.
    """

    if isinstance(config, Config):
        return config
    if isinstance(config, Mapping):
        return Config(deep_merge(DEFAULTS, config))

    user: dict[str, Any] = {}
    if callable(get_config):
        for key in _TOP_LEVEL_KEYS:
            try:
                value = get_config(key, None)
            except TypeError:
                try:
                    value = get_config(key)
                except Exception:  # noqa: BLE001
                    logger.debug("get_config(%r) failed", key, exc_info=True)
                    continue
            except Exception:  # noqa: BLE001
                logger.debug("get_config(%r) failed", key, exc_info=True)
                continue
            if value is None:
                continue
            if key in ("footer", "pricing", "tracking", "scheduler") and not isinstance(value, Mapping):
                logger.warning("ignoring non-mapping config section %r", key)
                continue
            user[key] = value
    if overrides:
        user = deep_merge(user, overrides)
    return Config(deep_merge(DEFAULTS, user))
