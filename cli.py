"""``hermes token-billing`` subcommand.

Registered through ``ctx.register_cli_command``; also importable on its own so the
logic can be exercised in tests without a Hermes runtime.
"""

from __future__ import annotations

import json
import logging
import sys

from . import commands as commands_mod
from . import reports

logger = logging.getLogger(__name__)


def _plugin():
    from . import plugin as plugin_mod

    instance = plugin_mod.get_plugin()
    if instance is None:
        instance = plugin_mod.create_plugin(None)
    return instance


def setup_argparse(subparser) -> None:
    """Build the ``hermes token-billing`` argparse tree."""

    sub = subparser.add_subparsers(dest="token_billing_command")
    sub.add_parser("status", help="Show plugin state, paths and ledger size")
    price = sub.add_parser("price", help="Show the configured price table")
    price.add_argument("model", nargs="?", help="Only show this model")

    report = sub.add_parser("report", help="Aggregate a period and optionally write it")
    report.add_argument("--period", default="today",
                        help="today|yesterday|week|month|last_month|all|YYYY-MM-DD|YYYY-MM")
    report.add_argument("--day", dest="day", help="Explicit day key YYYY-MM-DD")
    report.add_argument("--month", dest="month", help="Explicit month key YYYY-MM")
    report.add_argument("--json", action="store_true", help="Print JSON instead of text")
    report.add_argument("--write", action="store_true",
                        help="Finalize the period and write <data_dir>/reports/*.md")
    report.add_argument("--session", dest="session", help="Session id to aggregate")

    export = sub.add_parser("export", help="Export raw usage rows")
    export.add_argument("--format", choices=("json", "csv"), default="json")
    export.add_argument("--out", help="Write to this path instead of stdout")
    export.add_argument("--period", default="all",
                        help="today|yesterday|week|month|last_month|all|YYYY-MM-DD|YYYY-MM")

    sub.add_parser("help", help="Show usage")
    subparser.set_defaults(func=handle_cli)


def handle_cli(args) -> int:
    """Entry point; returns a process exit code."""

    command = getattr(args, "token_billing_command", None) or "help"
    try:
        plugin = _plugin()
    except Exception:  # noqa: BLE001
        logger.warning("token-billing CLI could not initialise the plugin", exc_info=True)
        print("token-billing: 插件未加载（无法访问账本）", file=sys.stderr)
        return 1

    try:
        if command == "status":
            print(commands_mod.format_status(plugin))
            return 0
        if command == "price":
            print(commands_mod.format_price(plugin, getattr(args, "model", None)))
            return 0
        if command == "report":
            return _cmd_report(plugin, args)
        if command == "export":
            return _cmd_export(plugin, args)
        print(__doc__)
        print(commands_mod.HELP_TEXT.format(
            off_peak="–".join(plugin.config.off_peak_window()),
            tz=plugin.config.get("pricing.timezone", "Asia/Shanghai"),
        ))
        return 0
    except Exception:  # noqa: BLE001
        logger.warning("token-billing CLI failed", exc_info=True)
        print("token-billing: 命令执行失败，详情见 ~/.hermes/logs/agent.log", file=sys.stderr)
        return 1


def _cmd_report(plugin, args) -> int:
    if getattr(args, "session", None):
        summary = plugin.session_report(args.session)
        if getattr(args, "json", False):
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(commands_mod.format_summary(plugin, summary, title="会话统计"))
        return 0

    if getattr(args, "day", None):
        summary = plugin.ledger.day_summary(args.day)
        if getattr(args, "write", False):
            payload = plugin.ledger.finalize_daily(args.day, now=plugin.now(), tz=plugin.config.tz)
            path = reports.write("day", args.day, payload, plugin.status()["reports_dir"],
                                timezone_name=plugin.status()["timezone"])
            summary = payload
            summary["report_path"] = str(path)
    elif getattr(args, "month", None):
        summary = plugin.ledger.month_summary(args.month)
        if getattr(args, "write", False):
            payload = plugin.ledger.finalize_monthly(args.month, now=plugin.now(), tz=plugin.config.tz)
            path = reports.write("month", args.month, payload, plugin.status()["reports_dir"],
                                  timezone_name=plugin.status()["timezone"])
            summary = payload
            summary["report_path"] = str(path)
    else:
        summary = plugin.period_report(getattr(args, "period", "today"))
        if getattr(args, "write", False):
            period_type = "month" if len(str(getattr(args, "period", ""))) == 7 else "day"
            key = summary.get("period", {}).get("key")
            if key:
                payload = plugin.finalize_report(period_type, key)
                summary = payload

    if getattr(args, "json", False):
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(commands_mod.format_summary(plugin, summary))
    path = summary.get("report_path")
    if path:
        print(f"\n📄 报告文件：{path}")
    return 0


def _cmd_export(plugin, args) -> int:
    summary = plugin.period_report(getattr(args, "period", "all"))
    fmt = getattr(args, "format", "json")
    text = plugin.ledger.export_json(summary) if fmt == "json" else plugin.ledger.export_csv(summary)
    out = getattr(args, "out", None)
    if out:
        from pathlib import Path

        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"已导出 {fmt.upper()} → {path}")
    else:
        print(text)
    return 0
