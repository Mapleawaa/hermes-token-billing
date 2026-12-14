"""Tool schema exposed to the LLM.

The agent can answer "how much did I spend today?" without the user typing a
slash command.  The description spells out the accepted period values because
the model has to choose one.
"""

from __future__ import annotations

BILLING_REPORT = {
    "name": "billing_report",
    "description": (
        "Report Hermes token usage and cost (CNY) from the local billing ledger. "
        "Use this whenever the user asks how many tokens were used or how much a "
        "conversation, day, week or month cost. Returns request count, input / "
        "cache-hit / output tokens, total tokens, cost, and breakdowns by model, "
        "pricing tier (peak / off-peak) and call source."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "period": {
                "type": "string",
                "enum": [
                    "session",
                    "today",
                    "yesterday",
                    "week",
                    "month",
                    "last_month",
                    "all",
                ],
                "description": (
                    "Time range to aggregate. 'session' needs session_id; "
                    "'week' means the last 7 days; 'month' is the current "
                    "calendar month; 'last_month' is the previous one."
                ),
                "default": "today",
            },
            "session_id": {
                "type": "string",
                "description": (
                    "Conversation id for period='session'. Omit to use the "
                    "current session."
                ),
            },
        },
        "required": [],
    },
}
