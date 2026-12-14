"""Tool handlers (``billing_report``).

Handlers must always return a JSON string and never raise — the rules Hermes
documents for every plugin tool.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)


def billing_report(plugin, args: dict, **kwargs) -> str:
    """Return an aggregate payload for the requested period as JSON."""

    try:
        args = args or {}
        period = str(args.get("period") or "today").strip().lower()
        session_id = str(args.get("session_id") or "").strip()

        if period in ("session", "会话"):
            session_id = session_id or getattr(plugin, "_last_session_id", "") or ""
            if not session_id:
                return json.dumps(
                    {"error": "no active session; pass session_id explicitly"},
                    ensure_ascii=False,
                )
            summary = plugin.session_report(session_id)
            summary["session_id"] = session_id
            return json.dumps(summary, ensure_ascii=False)

        summary = plugin.period_report(period)
        return json.dumps(summary, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - tool rules forbid raising
        logger.warning("billing_report tool failed", exc_info=True)
        return json.dumps({"error": f"billing report failed: {exc}"}, ensure_ascii=False)
