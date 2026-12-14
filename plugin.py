"""Plugin runtime: hook handlers, bookkeeping and reporting helpers.

Everything in here is **fail-open**.  A hook callback that raises would be
logged by Hermes and skipped, but a slow or crashing plugin degrades the user
experience, so every callback is wrapped in a defensive try/except of its own.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from . import footer as footer_mod
from . import paths, pricing as pricing_mod, reports, tzutil
from .config import Config, build_config
from .ledger import Ledger, UsageEvent
from .scheduler import ReportScheduler
from .tracker import TurnTracker

logger = logging.getLogger(__name__)

PRICING_VERSION = "v1"
SOURCE_MAIN = "main"
SOURCE_AUX = "auxiliary"


def _usage_from(payload: Mapping[str, Any] | None) -> pricing_mod.Usage:
    try:
        return pricing_mod.Usage.from_usage(payload)
    except Exception:  # noqa: BLE001 - malformed provider payload
        logger.debug("cannot parse usage payload", exc_info=True)
        return pricing_mod.Usage()


class BillingPlugin:
    """Owns the ledger, the per-turn tracker and the scheduler."""

    def __init__(
        self,
        ctx=None,
        config: Config | Mapping[str, Any] | None = None,
        ledger: Ledger | None = None,
        tracker: TurnTracker | None = None,
        clock: Callable[[], datetime] | None = None,
        scheduler: ReportScheduler | None = None,
    ):
        self.ctx = ctx
        self.config = build_config(
            get_config=(getattr(ctx, "get_config", None) if ctx is not None else None),
            config=config,
        )
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.tracker = tracker or TurnTracker()
        self._ledger = ledger
        self._scheduler = scheduler
        self._owns_ledger = ledger is None
        self._owns_scheduler = scheduler is None
        self._last_session_id = ""

    # -- lazy infrastructure ----------------------------------------------
    @property
    def ledger(self) -> Ledger:
        if self._ledger is None:
            self._ledger = Ledger(paths.db_path(), dedupe=self.config.dedupe_by_request_id)
        return self._ledger

    @property
    def scheduler(self) -> ReportScheduler:
        if self._scheduler is None:
            self._scheduler = ReportScheduler(
                self.ledger,
                self.config,
                clock=self.clock,
                on_report=self._on_period_finalized,
                reports_dir=paths.reports_dir(),
            )
        return self._scheduler

    def now(self) -> datetime:
        try:
            value = self.clock()
        except Exception:  # noqa: BLE001
            logger.debug("clock failed; using system time", exc_info=True)
            value = datetime.now(timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    def local_now(self) -> datetime:
        return self.now().astimezone(self.config.tz)

    # -- registration ------------------------------------------------------
    def register(self, ctx) -> None:
        """Wire hooks, commands, CLI subcommand and the reporting tool."""

        self.ctx = ctx
        registrations = (
            ("pre_llm_call", self.on_pre_llm_call),
            ("post_api_request", self.on_post_api_request),
            ("post_auxiliary_call", self.on_post_auxiliary_call),
            ("transform_llm_output", self.on_transform_llm_output),
            ("on_session_end", self.on_session_end),
            ("on_session_finalize", self.on_session_end),
        )
        for hook, callback in registrations:
            try:
                ctx.register_hook(hook, callback)
            except Exception:  # noqa: BLE001
                logger.warning("failed to register hook %s", hook, exc_info=True)

        # Middleware is a separate registry from hooks. If this Hermes build has
        # no middleware surface, the footer still works; it just stays in the
        # replayed history.
        register_middleware = getattr(ctx, "register_middleware", None)
        if callable(register_middleware):
            try:
                register_middleware("llm_request", self.on_llm_request)
            except Exception:  # noqa: BLE001
                logger.warning("failed to register llm_request middleware", exc_info=True)

        from . import commands as commands_mod
        from . import schemas, tools

        try:
            ctx.register_command(
                commands_mod.COMMAND_NAME,
                lambda raw: commands_mod.handle(self, raw),
                description="查看 token 用量与费用（today / month / price / report / help）",
            )
        except Exception:  # noqa: BLE001
            logger.warning("failed to register /billing command", exc_info=True)

        try:
            from . import cli as cli_mod

            ctx.register_cli_command(
                name="token-billing",
                help="Inspect token usage and cost accounting",
                setup_fn=cli_mod.setup_argparse,
                handler_fn=cli_mod.handle_cli,
            )
        except Exception:  # noqa: BLE001
            logger.warning("failed to register CLI command", exc_info=True)

        try:
            ctx.register_tool(
                name="billing_report",
                toolset="token_billing",
                schema=schemas.BILLING_REPORT,
                handler=lambda args, **kwargs: tools.billing_report(self, args, **kwargs),
            )
        except Exception:  # noqa: BLE001
            logger.warning("failed to register billing_report tool", exc_info=True)

        if self.config.scheduler_enabled:
            try:
                self.scheduler.start()
            except Exception:  # noqa: BLE001
                logger.warning("failed to start reporting scheduler", exc_info=True)

    # -- hooks -------------------------------------------------------------
    def on_pre_llm_call(self, session_id: str = "", turn_id: str = "", model: str = "",
                        platform: str = "", **kwargs) -> None:
        try:
            if not self.config.enabled:
                return
            if session_id:
                self._last_session_id = session_id
            self.tracker.start_turn(session_id or "", turn_id or "")
            logger.debug("turn started session=%s turn=%s model=%s",
                         session_id, turn_id, model or kwargs.get("model", ""))
        except Exception:  # noqa: BLE001
            logger.warning("pre_llm_call failed", exc_info=True)

    def on_post_api_request(self, session_id: str = "", turn_id: str = "",
                            api_request_id: str = "", model: str = "",
                            provider: str = "", usage: Mapping | None = None,
                            started_at: Any = None, ended_at: Any = None, **kwargs) -> None:
        try:
            if not self.config.enabled:
                return
            parsed = _usage_from(usage)
            if parsed.is_empty():
                return
            model = str(model or kwargs.get("response_model") or "")
            dt = tzutil.parse_ts(started_at) or tzutil.parse_ts(ended_at) or self.now()
            self._record(
                parsed,
                session_id=session_id or "",
                turn_id=turn_id or "",
                api_request_id=api_request_id or "",
                model=model,
                provider=str(provider or ""),
                dt=dt,
                source=SOURCE_MAIN,
                aux_task="",
                track_turn=True,
            )
        except Exception:  # noqa: BLE001 - accounting must never break a turn
            logger.warning("post_api_request accounting failed", exc_info=True)

    def on_post_auxiliary_call(self, aux_task: str = "", session_id: str = "",
                               api_request_id: str = "", model: str = "",
                               provider: str = "", usage: Mapping | None = None,
                               error: Any = None, streaming: bool = False,
                               **kwargs) -> None:
        try:
            if not self.config.enabled or not self.config.include_auxiliary:
                return
            if error or streaming:
                return
            parsed = _usage_from(usage)
            if parsed.is_empty():
                return
            dt = tzutil.parse_ts(kwargs.get("started_at")) or self.now()
            self._record(
                parsed,
                session_id=session_id or "",
                turn_id=str(kwargs.get("turn_id") or ""),
                api_request_id=api_request_id or "",
                model=str(model or ""),
                provider=str(provider or ""),
                dt=dt,
                source=SOURCE_AUX,
                aux_task=str(aux_task or ""),
                track_turn=False,
            )
        except Exception:  # noqa: BLE001
            logger.warning("post_auxiliary_call accounting failed", exc_info=True)

    def on_transform_llm_output(self, response_text: str = "", session_id: str = "",
                                model: str = "", platform: str = "",
                                **kwargs) -> str | None:
        try:
            if not self.config.enabled or not self.config.footer_enabled:
                return None
            bucket = self.tracker.current(session_id or "")
            if bucket is None or bucket.requests == 0:
                return None

            today_cost = None
            if bool(self.config.get("footer.show_cumulative_today", True)):
                try:
                    today_cost = self.ledger.today_summary(self.now(), self.config.tz)["cost_cny"]
                except Exception:  # noqa: BLE001
                    logger.debug("today summary failed", exc_info=True)

            session_total = None
            if self.config.session_summary_in_footer and (session_id or ""):
                try:
                    session_total = self.ledger.session_summary(session_id)
                except Exception:  # noqa: BLE001
                    logger.debug("session summary failed", exc_info=True)

            block = footer_mod.render(
                bucket, self.config, today_cost_cny=today_cost, session_total=session_total
            )
            if not block:
                return None
            return footer_mod.append(response_text or "", block, self.config)
        except Exception:  # noqa: BLE001
            logger.warning("transform_llm_output failed", exc_info=True)
            return None

    def on_session_end(self, session_id: str = "", **kwargs) -> None:
        try:
            self.tracker.finish(session_id or "")
        except Exception:  # noqa: BLE001
            logger.debug("on_session_end failed", exc_info=True)

    # -- middleware --------------------------------------------------------
    def on_llm_request(self, **kwargs) -> dict | None:
        """Strip earlier footers from the outgoing request's assistant turns.

        ``transform_llm_output`` replaces the message that gets persisted, so
        without this the footer would be replayed as conversation history on
        every later turn — polluting the model's context and inflating输入 token
        counts (and therefore the very bill this plugin reports).  The footer is
        presentation, so it is removed from the wire request only; the stored
        transcript still shows it.
        """

        try:
            if not self.config.enabled or not self.config.strip_footer_from_history:
                return None
            request = kwargs.get("request")
            if not isinstance(request, Mapping):
                return None
            messages = request.get("messages")
            if not isinstance(messages, list) or not messages:
                messages = request.get("input")
            if not isinstance(messages, list) or not messages:
                return None
            stripped = self._strip_messages(messages)
            if stripped is None:
                return None
            updated = dict(request)
            if isinstance(request.get("messages"), list):
                updated["messages"] = stripped
            else:
                updated["input"] = stripped
            return {
                "request": updated,
                "source": "token-billing",
                "reason": "stripped billing footer from assistant history",
            }
        except Exception:  # noqa: BLE001 - middleware must fail open
            logger.warning("llm_request middleware failed", exc_info=True)
            return None

    def _strip_messages(self, messages: list) -> list | None:
        changed = False
        result: list = []
        for message in messages:
            if not isinstance(message, Mapping):
                result.append(message)
                continue
            role = str(message.get("role") or "")
            if role not in ("assistant", "model"):
                result.append(message)
                continue
            content = message.get("content")
            if isinstance(content, str) and footer_mod.contains_footer(content, self.config):
                cleaned = footer_mod.strip(content, self.config)
                if cleaned != content:
                    new_message = dict(message)
                    new_message["content"] = cleaned
                    result.append(new_message)
                    changed = True
                    continue
            elif isinstance(content, list):
                blocks = []
                block_changed = False
                for block in content:
                    if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                        text = block["text"]
                        if footer_mod.contains_footer(text, self.config):
                            cleaned = footer_mod.strip(text, self.config)
                            if cleaned != text:
                                new_block = dict(block)
                                new_block["text"] = cleaned
                                blocks.append(new_block)
                                block_changed = True
                                continue
                    blocks.append(block)
                if block_changed:
                    new_message = dict(message)
                    new_message["content"] = blocks
                    result.append(new_message)
                    changed = True
                    continue
            result.append(message)
        return result if changed else None

    # -- bookkeeping -------------------------------------------------------
    def _record(self, usage: pricing_mod.Usage, *, session_id: str, turn_id: str,
                api_request_id: str, model: str, provider: str, dt: datetime,
                source: str, aux_task: str, track_turn: bool) -> None:
        local = dt.astimezone(self.config.tz)
        tier = self.config.classify(local)
        pricing = self.config.model_pricing(model)
        cost = pricing_mod.compute_cost(pricing, tier, usage)
        breakdown = pricing_mod.compute_breakdown(pricing, tier, usage)
        event = UsageEvent(
            ts_utc=tzutil.iso_utc(dt),
            day=tzutil.day_key(local),
            month=tzutil.month_key(local),
            session_id=session_id,
            turn_id=turn_id,
            api_request_id=api_request_id,
            model=model,
            provider=provider,
            tier=tier,
            source=source,
            aux_task=aux_task,
            input_uncached=usage.input_uncached,
            cache_read=usage.cache_read,
            cache_write=usage.cache_write,
            output=usage.output,
            reasoning=usage.reasoning,
            total=usage.total or usage.summed_total(),
            cost_cny=cost,
            pricing_version=PRICING_VERSION if pricing else "",
        )
        recorded = True
        try:
            recorded = self.ledger.record(event)
        except Exception:  # noqa: BLE001
            logger.warning("recording usage event failed", exc_info=True)
            recorded = False
        if not track_turn:
            return
        if recorded or not api_request_id:
            self.tracker.add(
                session_id,
                turn_id,
                model,
                usage,
                cost,
                tier,
                priced=cost is not None,
                breakdown=breakdown,
                started_at=tzutil.iso_utc(dt),
            )

    # -- reporting helpers -------------------------------------------------
    def session_report(self, session_id: str) -> dict:
        try:
            summary = self.ledger.session_summary(session_id)
        except Exception:  # noqa: BLE001
            logger.warning("session report failed", exc_info=True)
            return {"period": {"kind": "session", "key": session_id}, "requests": 0,
                    "cost_cny": 0.0}
        bucket = self.tracker.current(session_id)
        if bucket is not None and bucket.requests:
            summary["current_turn"] = bucket.to_dict()
        return summary

    def period_report(self, period: str = "today") -> dict:
        """Resolve a human period name to an aggregate payload."""

        period = (period or "today").strip()
        lowered = period.lower()
        now = self.now()
        local = now.astimezone(self.config.tz)
        try:
            if lowered in ("today", "day", ""):
                return self.ledger.day_summary(tzutil.day_key(local))
            if lowered == "yesterday":
                return self.ledger.day_summary(tzutil.previous_day(local))
            if lowered == "week":
                start = tzutil.shift_day(tzutil.day_key(local), -6)
                summary = self.ledger.range_summary(start, tzutil.day_key(local))
                summary["period"]["kind"] = "week"
                return summary
            if lowered == "month":
                return self.ledger.month_summary(tzutil.month_key(local))
            if lowered in ("last_month", "last-month", "previous_month"):
                key, last_day = tzutil.previous_month(local)
                summary = self.ledger.month_summary(key)
                summary["period"]["end"] = last_day
                return summary
            if lowered == "all":
                return self.ledger.all_summary()
            if tzutil.parse_month(period):
                return self.ledger.month_summary(period)
            if tzutil.parse_day(period):
                return self.ledger.day_summary(period)
        except Exception:  # noqa: BLE001
            logger.warning("period report failed for %r", period, exc_info=True)
        # Unknown period: fall back to today rather than raising.
        return self.ledger.day_summary(tzutil.day_key(local))

    def finalize_report(self, period_type: str, key: str | None = None) -> dict:
        """Finalise a period now and write its markdown file.

        Defaults match the automatic schedule: "day" means yesterday (the day
        that just ended) and "month" means the previous calendar month.
        """

        period_type = (period_type or "day").lower()
        local = self.local_now()
        if period_type == "month":
            if not key:
                key = tzutil.previous_month(local)[0]
            payload = self.ledger.finalize_monthly(key, now=self.now(), tz=self.config.tz)
        else:
            period_type = "day"
            if not key:
                key = tzutil.previous_day(local)
            payload = self.ledger.finalize_daily(key, now=self.now(), tz=self.config.tz)
        path = None
        try:
            path = reports.write(period_type, key, payload, paths.reports_dir(),
                                 timezone_name=str(self.config.get("pricing.timezone", tzutil.DEFAULT_TZ)))
        except Exception:  # noqa: BLE001
            logger.warning("writing report file failed", exc_info=True)
        result = dict(payload)
        result["report_path"] = str(path) if path else None
        return result

    def status(self) -> dict:
        info: dict[str, Any] = {
            "enabled": self.config.enabled,
            "footer_enabled": self.config.footer_enabled,
            "currency": self.config.currency,
            "timezone": str(self.config.get("pricing.timezone", tzutil.DEFAULT_TZ)),
            "off_peak_window": list(self.config.off_peak_window()),
            "tier_now": self.config.classify(self.local_now()),
            "data_dir": str(paths.data_dir()),
            "db_path": str(paths.db_path()),
            "reports_dir": str(paths.reports_dir()),
            "scheduler_enabled": self.config.scheduler_enabled,
            "scheduler_running": bool(self._scheduler and self._scheduler.running),
            "include_auxiliary": self.config.include_auxiliary,
            "models": self.config.price_book.keys(),
            "default_model": self.config.price_book.default_model,
        }
        try:
            info["ledger_rows"] = self.ledger.count()
            info["earliest_day"] = self.ledger.earliest_day()
            info["report_count"] = len(self.ledger.list_reports(limit=1000))
        except Exception:  # noqa: BLE001
            logger.debug("status ledger queries failed", exc_info=True)
            info.setdefault("ledger_rows", 0)
        try:
            info["session_count"] = len(list(self.tracker.sessions()))
        except Exception:  # noqa: BLE001
            info["session_count"] = 0
        return info

    def _on_period_finalized(self, period_type: str, key: str, payload: Mapping) -> None:
        logger.info(
            "token-billing %s %s finalized: %s requests, %s tokens, ¥%.6f",
            period_type, key, payload.get("requests"), payload.get("total_tokens"),
            float(payload.get("cost_cny") or 0.0),
        )

    # -- lifecycle ---------------------------------------------------------
    def shutdown(self) -> None:
        if self._scheduler is not None and self._owns_scheduler:
            try:
                self._scheduler.stop()
            except Exception:  # noqa: BLE001
                logger.debug("scheduler stop failed", exc_info=True)
        if self._ledger is not None and self._owns_ledger:
            try:
                self._ledger.close()
            except Exception:  # noqa: BLE001
                logger.debug("ledger close failed", exc_info=True)


_PLUGIN: BillingPlugin | None = None


def get_plugin() -> BillingPlugin | None:
    return _PLUGIN


def create_plugin(ctx=None) -> BillingPlugin:
    global _PLUGIN
    plugin = BillingPlugin(ctx)
    _PLUGIN = plugin
    return plugin
