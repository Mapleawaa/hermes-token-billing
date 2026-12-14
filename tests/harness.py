"""Shared test harness for the ``token-billing`` plugin.

The plugin lives in a directory whose name contains a hyphen
(``token-billing/``), so it cannot be imported with a normal ``import``
statement.  :func:`load_plugin` loads ``token-billing/__init__.py`` through
``importlib`` with ``submodule_search_locations`` pointing at that directory,
which makes the package's relative imports (``from . import pricing``) work.

Everything here is standard library only.  Tests must never touch the real
``~/.hermes`` directory: :class:`PluginTestCase` points
``HERMES_TOKEN_BILLING_DATA_DIR`` at a fresh temporary directory.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

PLUGIN_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PLUGIN_DIR.parent
PLUGIN_PACKAGE = "token_billing_pkg"
ENV_DATA_DIR = "HERMES_TOKEN_BILLING_DATA_DIR"

# Asia/Shanghai has no DST; the fixed offset is a safe fallback and avoids
# depending on the host tz database.
try:  # pragma: no cover - the runtime has zoneinfo, fallback keeps tests portable
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    from datetime import timedelta

    TZ = timezone(timedelta(hours=8))

_loaded: dict[str, Any] = {}


def load_plugin() -> Any:
    """Load the plugin package and return the top-level module.

    Raises a clear ``RuntimeError`` when the implementation is not there yet so
    a partially delivered repository fails loudly instead of silently skipping.
    """

    cached = _loaded.get(PLUGIN_PACKAGE)
    if cached is not None:
        return cached
    init = PLUGIN_DIR / "__init__.py"
    if not init.is_file():
        raise RuntimeError(
            f"plugin entrypoint not found: {init} (implementation missing?)"
        )
    # The plugin logs fail-open warnings for deliberately broken payloads used
    # by the regression tests; keep them out of the unittest output unless the
    # operator asks for them (TOKEN_BILLING_TEST_LOGS=1).
    import logging

    pkg_logger = logging.getLogger(PLUGIN_PACKAGE)
    if not os.environ.get("TOKEN_BILLING_TEST_LOGS"):
        pkg_logger.addHandler(logging.NullHandler())
        pkg_logger.propagate = False
        pkg_logger.setLevel(logging.CRITICAL + 1)
    spec = importlib.util.spec_from_file_location(
        PLUGIN_PACKAGE,
        str(init),
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot build import spec for {init}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PLUGIN_PACKAGE] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(PLUGIN_PACKAGE, None)
        raise
    _loaded[PLUGIN_PACKAGE] = module
    return module


def module(name: str) -> Any:
    """Import and return one submodule of the plugin package."""

    load_plugin()
    return importlib.import_module(f"{PLUGIN_PACKAGE}.{name}")


def plugin_available() -> bool:
    return (PLUGIN_DIR / "__init__.py").is_file()


def at(
    year: int,
    month: int,
    day: int,
    hour: int = 12,
    minute: int = 0,
    second: int = 0,
    tz=TZ,
) -> datetime:
    """Aware datetime in the billing timezone."""

    return datetime(year, month, day, hour, minute, second, tzinfo=tz)


def utc_at(
    year: int,
    month: int,
    day: int,
    hour: int = 12,
    minute: int = 0,
    second: int = 0,
    tz=TZ,
) -> datetime:
    """Aware UTC datetime corresponding to a local billing-zone wall clock."""

    return datetime(year, month, day, hour, minute, second, tzinfo=tz).astimezone(
        timezone.utc
    )


# ---------------------------------------------------------------------------
# Fake Hermes context
# ---------------------------------------------------------------------------
class FakeCtx:
    """Minimal stand-in for Hermes' plugin context.

    Records every registration so tests can assert what the plugin exposed and
    invoke the registered callbacks exactly the way Hermes would.
    """

    def __init__(self, config: Mapping[str, Any] | None = None,
                 with_middleware: bool = True):
        self.config: dict[str, Any] = _deep_copy_dict(config or {})
        self.hooks: dict[str, list[Any]] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.cli_commands: dict[str, dict[str, Any]] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.middleware: dict[str, Any] = {}
        self.registered_hook_order: list[str] = []
        self.errors: list[str] = []
        self._with_middleware = bool(with_middleware)

    # -- config ------------------------------------------------------------
    def get_config(self, path: str, default: Any = None) -> Any:
        parts = [part for part in str(path).split(".") if part]
        current: Any = self.config
        for part in parts:
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            elif isinstance(self.config, Mapping) and str(path) in self.config:
                return self.config[str(path)]
            else:
                return default
        return default if current is None else current

    # -- registration ------------------------------------------------------
    def register_hook(self, name: str, callback: Any = None, **kwargs: Any) -> Any:
        callback = callback or kwargs.get("callback") or kwargs.get("handler")
        if not callable(callback):
            self.errors.append(f"register_hook({name!r}) without callable")
            return None
        self.hooks.setdefault(str(name), []).append(callback)
        self.registered_hook_order.append(str(name))
        return callback

    def register_command(
        self,
        name: str | None = None,
        handler: Any = None,
        description: str | None = None,
        **kwargs: Any,
    ) -> None:
        name = name or kwargs.get("name")
        handler = handler or kwargs.get("handler") or kwargs.get("callback")
        description = description or kwargs.get("description")
        if name is None or not callable(handler):
            self.errors.append(f"register_command({name!r}) invalid")
            return
        self.commands[str(name)] = {"handler": handler, "description": description}

    def register_cli_command(self, *args: Any, **kwargs: Any) -> None:
        if args:
            positional = list(args)
            name = str(positional[0])
            rest = positional[1:]
        else:
            name = str(kwargs.get("name") or "")
            rest = []
        record = {
            "name": name,
            "help": kwargs.get("help") or (rest[0] if rest else None),
            "setup_fn": kwargs.get("setup_fn"),
            "handler_fn": kwargs.get("handler_fn") or kwargs.get("handler"),
            "args": rest,
            "kwargs": dict(kwargs),
        }
        if not name:
            self.errors.append("register_cli_command without name")
            return
        self.cli_commands[name] = record

    def register_tool(
        self,
        name: str | None = None,
        toolset: str | None = None,
        schema: Mapping[str, Any] | None = None,
        handler: Any = None,
        **kwargs: Any,
    ) -> None:
        name = name or kwargs.get("name")
        toolset = toolset or kwargs.get("toolset")
        schema = schema or kwargs.get("schema")
        handler = handler or kwargs.get("handler") or kwargs.get("callback")
        if name is None or not callable(handler):
            self.errors.append(f"register_tool({name!r}) invalid")
            return
        self.tools[str(name)] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "description": kwargs.get("description"),
        }

    def register_middleware(self, kind: str, callback: Any = None, **kwargs: Any) -> Any:
        """Record an ``llm_request`` style middleware registration."""

        callback = callback or kwargs.get("callback") or kwargs.get("fn")
        if not callable(callback):
            self.errors.append(f"register_middleware({kind!r}) without callable")
            return None
        self.middleware[str(kind)] = callback
        return callback

    # -- invocation --------------------------------------------------------
    def invoke_middleware(self, kind: str, **payload: Any) -> Any:
        callback = self.middleware.get(kind)
        if callback is None:
            return None
        return callback(**payload)

    def invoke_hook(self, name: str, **payload: Any) -> list[Any]:
        results = []
        for callback in self.hooks.get(name, []):
            results.append(callback(**payload))
        return results

    def invoke_hook_values(self, name: str, **payload: Any) -> list[Any]:
        """Invoke a hook and return only non-None results."""

        return [value for value in self.invoke_hook(name, **payload) if value is not None]

    def command(self, name: str) -> Any:
        return self.commands[name]["handler"]

    def tool(self, name: str) -> Any:
        return self.tools[name]["handler"]

    def call_tool(self, name: str, args: Mapping[str, Any] | None = None) -> str:
        return self.tools[name]["handler"](dict(args or {}))

    def hook_names(self) -> set[str]:
        return set(self.hooks)


def _deep_copy_dict(value: Mapping[str, Any]) -> dict:
    import copy

    return copy.deepcopy(dict(value))


class FakeCtxNoMiddleware(FakeCtx):
    """A Hermes build without the middleware registry (older releases)."""

    register_middleware = None  # type: ignore[assignment]


def make_ctx(config: Mapping[str, Any] | None = None,
             with_middleware: bool = True) -> FakeCtx:
    """Build a FakeCtx, optionally without the middleware surface."""

    if with_middleware:
        return FakeCtx(config)
    return FakeCtxNoMiddleware(config)


# ---------------------------------------------------------------------------
# Payload builders (mirror the hook signatures in SPEC §3 / §10)
# ---------------------------------------------------------------------------
def post_api_payload(
    *,
    session_id: str = "sess-1",
    turn_id: str = "turn-1",
    api_request_id: str = "req-1",
    model: str = "deepseek-v4.1-flash",
    provider: str = "bailian",
    usage: Mapping[str, Any] | None = None,
    started_at: Any = None,
    ended_at: Any = None,
    **extra: Any,
) -> dict:
    payload = {
        "session_id": session_id,
        "turn_id": turn_id,
        "api_request_id": api_request_id,
        "model": model,
        "provider": provider,
        "usage": usage,
        "started_at": started_at,
        "ended_at": ended_at,
    }
    payload.update(extra)
    return payload


def aux_payload(
    *,
    aux_task: str = "title_generation",
    session_id: str = "sess-1",
    task_id: str = "task-1",
    api_request_id: str = "aux-1",
    model: str = "deepseek-v4.1-flash",
    provider: str = "bailian",
    usage: Mapping[str, Any] | None = None,
    error: Any = None,
    streaming: bool = False,
    started_at: Any = None,
    ended_at: Any = None,
    **extra: Any,
) -> dict:
    payload = {
        "aux_task": aux_task,
        "session_id": session_id,
        "task_id": task_id,
        "api_request_id": api_request_id,
        "model": model,
        "provider": provider,
        "usage": usage,
        "error": error,
        "streaming": streaming,
        "started_at": started_at,
        "ended_at": ended_at,
    }
    payload.update(extra)
    return payload


def transform_payload(
    *,
    response_text: str = "Hello!",
    session_id: str = "sess-1",
    model: str = "deepseek-v4.1-flash",
    platform: str = "cli",
    **extra: Any,
) -> dict:
    payload = {
        "response_text": response_text,
        "session_id": session_id,
        "model": model,
        "platform": platform,
    }
    payload.update(extra)
    return payload


def pre_llm_payload(
    *,
    session_id: str = "sess-1",
    turn_id: str = "turn-1",
    model: str = "deepseek-v4.1-flash",
    platform: str = "cli",
    **extra: Any,
) -> dict:
    payload = {
        "session_id": session_id,
        "turn_id": turn_id,
        "model": model,
        "platform": platform,
    }
    payload.update(extra)
    return payload


# Provider usage payloads ---------------------------------------------------
def openai_usage(prompt: int, completion: int, cached: int = 0, reasoning: int = 0) -> dict:
    payload: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cached:
        payload["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning:
        payload["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return payload


def anthropic_usage(
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_creation: int = 0,
) -> dict:
    payload: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if cache_read:
        payload["cache_read_input_tokens"] = cache_read
    if cache_creation:
        payload["cache_creation_input_tokens"] = cache_creation
    return payload


def deepseek_usage(hit: int, miss: int, completion: int) -> dict:
    return {
        "prompt_tokens": hit + miss,
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": miss,
        "completion_tokens": completion,
        "total_tokens": hit + miss + completion,
    }


# ---------------------------------------------------------------------------
# Plugin construction helpers
# ---------------------------------------------------------------------------
def make_config(overrides: Mapping[str, Any] | None = None) -> Any:
    """Build a ``Config`` from the plugin's own defaults + overrides."""

    config_mod = module("config")
    return config_mod.build_config(overrides=dict(overrides or {}))


def make_plugin(
    data_dir: str | Path,
    config_overrides: Mapping[str, Any] | None = None,
    clock: Any = None,
    *,
    dedupe: bool | None = None,
) -> Any:
    """Construct a ``BillingPlugin`` wired to a temporary data directory.

    The plugin is *not* registered on a context: tests call its hook methods
    directly.  Use :func:`register_plugin` for the full FakeCtx flow.
    """

    pkg = load_plugin()
    config_mod = module("config")
    ledger_mod = module("ledger")
    tracker_mod = module("tracker")

    cfg = config_mod.build_config(overrides=dict(config_overrides or {}))
    if dedupe is None:
        dedupe = bool(cfg.dedupe_by_request_id)
    db_path = Path(data_dir) / "usage.db"
    ledger = ledger_mod.Ledger(str(db_path), dedupe=dedupe)
    tracker = tracker_mod.TurnTracker()
    kwargs: dict[str, Any] = {"config": cfg, "ledger": ledger, "tracker": tracker}
    if clock is not None:
        kwargs["clock"] = clock
    plugin = pkg.BillingPlugin(**kwargs)
    plugin.test_ledger = ledger  # type: ignore[attr-defined]
    plugin.test_tracker = tracker  # type: ignore[attr-defined]
    return plugin


def register_plugin(
    data_dir: str | Path,
    config: Mapping[str, Any] | None = None,
    clock: Any = None,
) -> tuple[Any, "FakeCtx"]:
    """Run the real ``register(ctx)`` entrypoint against a ``FakeCtx``.

    Returns ``(plugin, ctx)`` where ``plugin`` is the module-level singleton.
    """

    pkg = load_plugin()
    ctx = FakeCtx(config or {})
    pkg.register(ctx)
    plugin = pkg.get_plugin() if hasattr(pkg, "get_plugin") else None
    if plugin is None:  # pragma: no cover - contract violation
        raise RuntimeError("register(ctx) did not publish a plugin singleton")
    if clock is not None:
        plugin.clock = clock
        try:
            plugin.scheduler.clock = clock
        except Exception:  # noqa: BLE001 - scheduler may not exist
            pass
    return plugin, ctx


def build_registered_plugin(
    data_dir: str | Path,
    ctx: "FakeCtx | None" = None,
    config_overrides: Mapping[str, Any] | None = None,
    clock: Any = None,
) -> tuple[Any, "FakeCtx"]:
    """Build a plugin with an injected clock, then register it on a FakeCtx.

    Unlike :func:`register_plugin` the clock is known *before* the scheduler is
    constructed, so every time-dependent code path is deterministic.
    """

    pkg = load_plugin()
    config_mod = module("config")
    ledger_mod = module("ledger")
    tracker_mod = module("tracker")

    ctx = ctx or FakeCtx()
    cfg = config_mod.build_config(overrides=dict(config_overrides or {}))
    ledger = ledger_mod.Ledger(
        str(Path(data_dir) / "usage.db"), dedupe=bool(cfg.dedupe_by_request_id)
    )
    plugin = pkg.BillingPlugin(
        ctx=ctx,
        config=cfg,
        ledger=ledger,
        tracker=tracker_mod.TurnTracker(),
        clock=clock,
    )
    plugin.test_ledger = ledger  # type: ignore[attr-defined]
    plugin.register(ctx)
    # Mirror ``token_billing_pkg.register()``: the module-level singleton is what
    # commands / CLI / the billing_report tool resolve at call time (SPEC §10).
    plugin_mod = module("plugin")
    try:
        plugin_mod._PLUGIN = plugin  # noqa: SLF001 - documented singleton
    except Exception:  # pragma: no cover - defensive
        pass
    return plugin, ctx


def clear_package_singleton() -> None:
    try:
        plugin_mod = module("plugin")
    except Exception:  # noqa: BLE001 - plugin not importable
        return
    try:
        plugin_mod._PLUGIN = None  # noqa: SLF001 - documented singleton
    except Exception:  # pragma: no cover
        pass


# ---------------------------------------------------------------------------
# Footer adapters
#
# ``footer.render/append/strip/contains_footer`` accept either a ``config``
# object (implementation) or an explicit ``separator=`` keyword (SPEC); these
# adapters accept the Config and forward it in whichever form is supported so
# the tests exercise real behaviour without pinning an incidental signature.
# ---------------------------------------------------------------------------
def footer_module() -> Any:
    return module("footer")


def _call_with_config(fn: Any, args: tuple, config: Any = None, **kwargs: Any) -> Any:
    import inspect

    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):  # pragma: no cover - builtins only
        return fn(*args, **kwargs)
    names = set(signature.parameters)
    if config is not None and "config" in names:
        return fn(*args, config=config, **kwargs)
    if config is not None and "separator" in names:
        return fn(*args, separator=_separator(config), **kwargs)
    return fn(*args, **kwargs)


def _separator(config: Any) -> str:
    try:
        value = str(config.get("footer.separator", "———") or "———").strip()
    except Exception:  # noqa: BLE001
        return "———"
    return value or "———"


def render_footer(
    bucket: Any,
    config: Any,
    *,
    today_cost_cny: float | None = None,
    session_total: Mapping[str, Any] | None = None,
) -> str:
    fn = footer_module().render
    assert callable(fn)
    kwargs: dict[str, Any] = {"today_cost_cny": today_cost_cny}
    if session_total is not None:
        kwargs["session_total"] = session_total
    return fn(bucket, config, **kwargs)


def append_footer(text: str, block: str, config: Any = None) -> str:
    return _call_with_config(footer_module().append, (text, block), config)


def strip_footer(text: str, config: Any = None) -> str:
    return _call_with_config(footer_module().strip, (text,), config)


def contains_footer(text: str, config: Any = None) -> bool:
    try:
        return bool(_call_with_config(footer_module().contains_footer, (text,), config))
    except TypeError:  # pragma: no cover - older signature
        return bool(footer_module().contains_footer(text))


def make_bucket(
    tracker_mod: Any,
    *,
    session_id: str = "sess-1",
    turn_id: str = "turn-1",
    requests: tuple[dict[str, Any], ...] = (),
) -> Any:
    """Build a ``TurnBucket`` by replaying add() calls."""

    tracker = tracker_mod.TurnTracker()
    tracker.start_turn(session_id, turn_id)
    for request in requests:
        tracker.add(
            session_id,
            turn_id,
            request.get("model", "deepseek-v4.1-flash"),
            request["usage"],
            request.get("cost"),
            request.get("tier", "off_peak"),
            request.get("priced", request.get("cost") is not None),
            request.get("breakdown"),
            request.get("started_at"),
        )
    return tracker.current(session_id)


def stop_plugin(plugin: Any) -> None:
    """Best-effort shutdown of scheduler/hooks for a plugin instance."""

    if plugin is None:
        return
    for attribute in ("scheduler", "_scheduler"):
        scheduler = getattr(plugin, attribute, None)
        if scheduler is not None and hasattr(scheduler, "stop"):
            try:
                scheduler.stop()
            except Exception:  # noqa: BLE001 - cleanup must never fail a test
                pass
    for method in ("shutdown", "close", "stop"):
        fn = getattr(plugin, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
            break


class PluginTestCase(unittest.TestCase):
    """Base class: per-test temp data dir, env isolation, plugin cleanup."""

    _old_env: str | None = None
    _tmp: tempfile.TemporaryDirectory | None = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="token-billing-test-")
        self.tmpdir = Path(self._tmp.name)
        self.data_dir = self.tmpdir
        self._old_env = os.environ.get(ENV_DATA_DIR)
        os.environ[ENV_DATA_DIR] = str(self.tmpdir)
        self._plugins: list[Any] = []
        self._ledgers: list[Any] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for plugin in reversed(self._plugins):
            stop_plugin(plugin)
        for ledger in reversed(self._ledgers):
            try:
                ledger.close()
            except Exception:  # noqa: BLE001
                pass
        clear_package_singleton()
        if self._old_env is None:
            os.environ.pop(ENV_DATA_DIR, None)
        else:
            os.environ[ENV_DATA_DIR] = self._old_env
        if self._tmp is not None:
            self._tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def make_plugin(self, overrides: Mapping[str, Any] | None = None, clock: Any = None) -> Any:
        plugin = make_plugin(self.tmpdir, overrides, clock)
        self._plugins.append(plugin)
        self._ledgers.append(plugin.test_ledger)
        return plugin

    def make_config(self, overrides: Mapping[str, Any] | None = None) -> Any:
        return make_config(overrides)

    def register_plugin(
        self, config: Mapping[str, Any] | None = None, clock: Any = None
    ) -> tuple[Any, FakeCtx]:
        plugin, ctx = register_plugin(self.tmpdir, config, clock)
        self._plugins.append(plugin)
        ledger = getattr(plugin, "ledger", None)
        if ledger is not None:
            self._ledgers.append(ledger)
        return plugin, ctx

    def make_registered_plugin(
        self,
        config_overrides: Mapping[str, Any] | None = None,
        clock: Any = None,
        ctx: "FakeCtx | None" = None,
    ) -> tuple[Any, FakeCtx]:
        """Plugin built with an injected clock and then registered on FakeCtx."""

        plugin, ctx = build_registered_plugin(
            self.tmpdir, ctx=ctx, config_overrides=config_overrides, clock=clock
        )
        self._plugins.append(plugin)
        self._ledgers.append(plugin.test_ledger)
        return plugin, ctx

    def latest_ledger(self) -> Any:
        return self._ledgers[-1] if self._ledgers else None

    def read_text(self, path: str | Path) -> str:
        return Path(path).read_text(encoding="utf-8")


__all__ = [
    "CST",
    "ENV_DATA_DIR",
    "FakeCtx",
    "FakeCtxNoMiddleware",
    "PLUGIN_DIR",
    "PLUGIN_PACKAGE",
    "PluginTestCase",
    "REPO_ROOT",
    "TZ",
    "anthropic_usage",
    "at",
    "aux_payload",
    "deepseek_usage",
    "load_plugin",
    "make_config",
    "make_plugin",
    "module",
    "append_footer",
    "aux_payload",
    "build_registered_plugin",
    "contains_footer",
    "deepseek_usage",
    "footer_module",
    "load_plugin",
    "make_bucket",
    "make_config",
    "make_ctx",
    "make_plugin",
    "module",
    "openai_usage",
    "plugin_available",
    "post_api_payload",
    "pre_llm_payload",
    "register_plugin",
    "render_footer",
    "stop_plugin",
    "strip_footer",
    "transform_payload",
    "utc_at",
]
