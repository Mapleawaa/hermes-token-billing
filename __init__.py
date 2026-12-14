"""token-billing — per-turn token usage and cost accounting for Hermes Agent.

The plugin answers three questions without leaving the conversation:

1. *What did this turn cost?* — a footer appended to the assistant's final
   message with input / cache-hit / output tokens and the computed cost of the
   whole turn (including every provider request inside a tool-calling loop).
2. *Was that peak or off-peak?* — pricing follows the Alibaba Cloud Bailian
   (DashScope) peak/off-peak schedule evaluated in Asia/Shanghai: off-peak is
   22:00–08:00, everything else is peak.
3. *What did yesterday / last month cost?* — a background scheduler finalises
   the previous day at 00:00 and the calendar month at 23:59 on its last day,
   writes markdown reports, and catches up on periods missed while Hermes was
   not running.

Everything is stored in a local SQLite ledger under the plugin data directory;
no data leaves the machine.

Docs: see ``README.md`` in the repository root.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

__version__ = "1.0.0"

__all__ = [
    "register",
    "BillingPlugin",
    "get_plugin",
    "Config",
    "DEFAULTS",
    "Ledger",
    "TurnTracker",
    "Usage",
    "PriceBook",
    "ReportScheduler",
]


def get_plugin():
    """Return the live plugin instance (``None`` before ``register()`` ran)."""

    from .plugin import get_plugin as _get

    return _get()


def register(ctx) -> None:
    """Hermes entry point — called exactly once at plugin load.

    A failure here disables the plugin but never breaks the agent, and it also
    must not take other plugins down, so the whole body is guarded.
    """

    try:
        from .plugin import create_plugin

        plugin = create_plugin(ctx)
        plugin.register(ctx)
        try:
            from . import paths

            logger.info("token-billing %s loaded (data dir: %s)", __version__, paths.data_dir())
        except Exception:  # noqa: BLE001
            logger.info("token-billing %s loaded", __version__)
    except Exception:  # noqa: BLE001 - keep the agent alive
        logger.warning("token-billing failed to initialise", exc_info=True)


def __getattr__(name):
    """Lazily expose the public classes without importing SQLite at discovery time."""

    if name == "BillingPlugin":
        from .plugin import BillingPlugin

        return BillingPlugin
    if name == "Config":
        from .config import Config

        return Config
    if name == "DEFAULTS":
        from .config import DEFAULTS

        return DEFAULTS
    if name == "Ledger":
        from .ledger import Ledger

        return Ledger
    if name == "TurnTracker":
        from .tracker import TurnTracker

        return TurnTracker
    if name == "Usage":
        from .pricing import Usage

        return Usage
    if name == "PriceBook":
        from .pricing import PriceBook

        return PriceBook
    if name == "ReportScheduler":
        from .scheduler import ReportScheduler

        return ReportScheduler
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
