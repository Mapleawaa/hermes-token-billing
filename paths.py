"""Filesystem locations used by the plugin.

Runtime state must never live inside the plugin install directory (``hermes
plugins update`` / ``remove`` would destroy it).  The sanctioned home is the
per-plugin data root below ``<HERMES_HOME>/plugin-data/``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

PLUGIN_ID = "token-billing"
ENV_DATA_DIR = "HERMES_TOKEN_BILLING_DATA_DIR"

_hermes_plugin_data_dir = None


def _resolve_plugin_data_dir():
    """Best-effort import of Hermes' storage helper.

    Imported lazily so the plugin stays importable outside a Hermes runtime
    (tests, CLI tooling, packaging checks).
    """

    global _hermes_plugin_data_dir
    if _hermes_plugin_data_dir is not None:
        return _hermes_plugin_data_dir
    try:  # pragma: no cover - only available inside Hermes
        from plugins.plugin_storage import plugin_data_dir as _pdd  # type: ignore

        _hermes_plugin_data_dir = _pdd
    except Exception:  # noqa: BLE001 - optional integration
        _hermes_plugin_data_dir = False
    return _hermes_plugin_data_dir


def hermes_home() -> Path:
    """Return the active Hermes home directory (profile aware via env)."""

    override = os.environ.get("HERMES_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if os.name == "nt" and local:
        return Path(local) / "hermes"
    return Path.home() / ".hermes"


def data_dir() -> Path:
    """Return (and create) the plugin data directory.

    Resolution order:
    1. ``HERMES_TOKEN_BILLING_DATA_DIR`` environment variable (tests, advanced users)
    2. Hermes' ``plugins.plugin_storage.plugin_data_dir`` helper
    3. ``<HERMES_HOME>/plugin-data/token-billing``
    """

    override = os.environ.get(ENV_DATA_DIR, "").strip()
    if override:
        path = Path(override).expanduser()
    else:
        helper = _resolve_plugin_data_dir()
        if helper:
            try:  # pragma: no cover - only available inside Hermes
                path = Path(helper(PLUGIN_ID))
            except Exception:  # noqa: BLE001
                logger.debug("plugin_data_dir() failed, falling back", exc_info=True)
                path = hermes_home() / "plugin-data" / PLUGIN_ID
        else:
            path = hermes_home() / "plugin-data" / PLUGIN_ID
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning("cannot create plugin data dir %s", path, exc_info=True)
    return path


def db_path() -> Path:
    return data_dir() / "usage.db"


def reports_dir() -> Path:
    path = data_dir() / "reports"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning("cannot create reports dir %s", path, exc_info=True)
    return path
