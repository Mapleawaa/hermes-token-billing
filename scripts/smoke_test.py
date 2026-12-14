#!/usr/bin/env python3
"""End-to-end smoke test for the ``token-billing`` Hermes plugin.

This script is a self-contained demo *and* a hard pass/fail check.  It:

1. loads the plugin package from ``token-billing/`` with importlib (the directory
   name contains a hyphen, so a normal import is impossible);
2. points the plugin at a throw-away data directory and registers it on a fake
   Hermes context (the same registration path a real Hermes boot uses);
3. replays a realistic conversation turn — three main-loop provider requests
   (a cache-hit first call, a tool-call round, a final answer) plus one
   auxiliary call (title generation);
4. renders the final assistant message through ``transform_llm_output`` so the
   per-turn footer is visible;
5. finalises yesterday and the previous calendar month and prints both markdown
   reports to stdout;
6. verifies the numbers and exits non-zero if anything diverges.

It never touches the real ``~/.hermes``: everything happens under a temporary
directory that is removed on exit.

Usage::

    python scripts/smoke_test.py
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PLUGIN_DIR.parent
PACKAGE = "token_billing_pkg"
MODEL = "deepseek-v4.1-flash"
SESSION = "smoke-session"
TURN = "smoke-turn"

# Console codes: Windows terminals default to cp936, which cannot encode "¥" or
# the footer emoji.  UTF-8 with replacement keeps the demo printable everywhere.
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover - exotic streams
        pass

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - minimal Python builds
    from datetime import timedelta

    TZ = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------------
# Loading the plugin
# ---------------------------------------------------------------------------
def load_plugin():
    init = PLUGIN_DIR / "__init__.py"
    if not init.is_file():
        raise RuntimeError(f"plugin entrypoint missing: {init}")
    spec = importlib.util.spec_from_file_location(
        PACKAGE, str(init), submodule_search_locations=[str(PLUGIN_DIR)]
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot build import spec for {init}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


def submodule(name: str):
    return importlib.import_module(f"{PACKAGE}.{name}")


# ---------------------------------------------------------------------------
# Fake Hermes context
# ---------------------------------------------------------------------------
class FakeCtx:
    """The subset of Hermes' plugin context the plugin actually uses."""

    def __init__(self, config: dict | None = None):
        self.config = config or {}
        self.hooks: dict[str, list] = {}
        self.commands: dict[str, object] = {}
        self.cli_commands: dict[str, dict] = {}
        self.tools: dict[str, dict] = {}
        self.middleware: dict[str, object] = {}

    def get_config(self, path: str, default=None):
        current = self.config
        for part in str(path).split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return default
        return default if current is None else current

    def register_hook(self, name, callback=None, **kwargs):
        callback = callback or kwargs.get("callback")
        self.hooks.setdefault(str(name), []).append(callback)
        return callback

    def register_command(self, name=None, handler=None, description=None, **kwargs):
        name = name or kwargs.get("name")
        handler = handler or kwargs.get("handler") or kwargs.get("callback")
        self.commands[str(name)] = {"handler": handler, "description": description}

    def register_cli_command(self, *args, **kwargs):
        name = str(args[0]) if args else str(kwargs.get("name") or "")
        self.cli_commands[name] = dict(kwargs, name=name, args=list(args[1:]))

    def register_tool(self, name=None, toolset=None, schema=None, handler=None,
                      **kwargs):
        name = name or kwargs.get("name")
        toolset = toolset or kwargs.get("toolset")
        schema = schema or kwargs.get("schema")
        handler = handler or kwargs.get("handler") or kwargs.get("callback")
        self.tools[str(name)] = {"toolset": toolset, "schema": schema,
                                 "handler": handler}

    def register_middleware(self, kind, callback=None, **kwargs):
        callback = callback or kwargs.get("callback")
        self.middleware[str(kind)] = callback
        return callback

    def invoke(self, hook: str, **payload):
        results = []
        for callback in self.hooks.get(hook, []):
            results.append(callback(**payload))
        return results

    def invoke_one(self, hook: str, **payload):
        results = [value for value in self.invoke(hook, **payload)
                   if value is not None]
        return results[0] if results else None

    def invoke_middleware(self, kind: str, **payload):
        callback = self.middleware.get(kind)
        return None if callback is None else callback(**payload)

    def command(self, name: str):
        return self.commands[name]["handler"]

    def call_tool(self, name: str, args: dict) -> str:
        return self.tools[name]["handler"](args)


# ---------------------------------------------------------------------------
# Demo helpers
# ---------------------------------------------------------------------------
class Checker:
    """Collects soft assertions so the demo always prints a full report."""

    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passed = 0

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  [ok]   {label}")
        else:
            self.failures.append(f"{label}{': ' + detail if detail else ''}")
            print(f"  [FAIL] {label}" + (f"  ({detail})" if detail else ""))

    def contains(self, label: str, haystack: str, needle: str) -> None:
        self.check(label, needle in haystack, f"missing {needle!r}")

    def report(self) -> int:
        print()
        if self.failures:
            print(f"SMOKE TEST FAILED — {len(self.failures)} check(s) failed, "
                  f"{self.passed} passed")
            for failure in self.failures:
                print(f"  - {failure}")
            return 1
        print(f"SMOKE TEST PASSED — {self.passed} checks")
        return 0


def local_now() -> datetime:
    """Mid-afternoon in the billing timezone (deterministic peak/off-peak mix)."""

    return datetime(2026, 10, 18, 15, 30, tzinfo=TZ)


def utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def deepseek_usage(hit: int, miss: int, completion: int) -> dict:
    return {
        "prompt_tokens": hit + miss,
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": miss,
        "completion_tokens": completion,
        "total_tokens": hit + miss + completion,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def run() -> int:
    checker = Checker()
    tmpdir = Path(tempfile.mkdtemp(prefix="token-billing-smoke-"))
    old_env = os.environ.get("HERMES_TOKEN_BILLING_DATA_DIR")
    os.environ["HERMES_TOKEN_BILLING_DATA_DIR"] = str(tmpdir)
    plugin = None
    ledger = None
    try:
        pkg = load_plugin()
        config_mod = submodule("config")
        ledger_mod = submodule("ledger")
        tracker_mod = submodule("tracker")
        reports_mod = submodule("reports")

        # The scheduler thread is disabled for the demo: this script drives the
        # rollups explicitly so the output is deterministic.  Everything else
        # (config, ledger, tracker, hooks, commands, tool, report writer) is the
        # real implementation.
        ctx = FakeCtx({"scheduler": {"enabled": False}})
        config = config_mod.build_config(get_config=ctx.get_config)
        ledger = ledger_mod.Ledger(str(tmpdir / "usage.db"))
        now = local_now()
        plugin = pkg.BillingPlugin(
            ctx=ctx,
            config=config,
            ledger=ledger,
            tracker=tracker_mod.TurnTracker(),
            clock=lambda now=now: now.astimezone(timezone.utc),
        )
        plugin.register(ctx)
        pkg.get_plugin()  # singleton is published by register()

        print("=" * 78)
        print("token-billing smoke test")
        print(f"  data dir : {tmpdir}")
        print(f"  timezone : {config.get('pricing.timezone')} "
              f"(off-peak {config.off_peak_window()[0]}–{config.off_peak_window()[1]})")
        print(f"  model    : {MODEL}")
        print("=" * 78)

        # -- registration --------------------------------------------------
        print("\n[1/6] Plugin registration on the fake context")
        checker.check("hook pre_llm_call registered",
                      "pre_llm_call" in ctx.hooks)
        checker.check("hook post_api_request registered",
                      "post_api_request" in ctx.hooks)
        checker.check("hook post_auxiliary_call registered",
                      "post_auxiliary_call" in ctx.hooks)
        checker.check("hook transform_llm_output registered",
                      "transform_llm_output" in ctx.hooks)
        checker.check("hook on_session_end registered",
                      "on_session_end" in ctx.hooks)
        checker.check("/billing command registered", "billing" in ctx.commands)
        checker.check("token-billing CLI registered",
                      "token-billing" in ctx.cli_commands)
        checker.check("billing_report tool registered",
                      "billing_report" in ctx.tools)
        checker.check("tool schema exposed",
                      bool(ctx.tools["billing_report"]["schema"]),
                      "schema missing")
        checker.check("llm_request middleware registered",
                      "llm_request" in ctx.middleware)

        # -- historical data so the rollups have real numbers ---------------
        print("\n[2/6] Seeding historical traffic (yesterday + last month)")
        yesterday = datetime(2026, 10, 17, 21, 30, tzinfo=TZ)  # peak
        last_month = datetime(2026, 9, 20, 23, 10, tzinfo=TZ)  # off-peak
        ctx.invoke(
            "post_api_request",
            session_id="history", turn_id="h1", api_request_id="hist-yesterday",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=800, miss=1200, completion=400),
            started_at=utc(yesterday), ended_at=utc(yesterday),
        )
        ctx.invoke(
            "post_api_request",
            session_id="history", turn_id="h2", api_request_id="hist-last-month",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=2000, miss=500, completion=300),
            started_at=utc(last_month), ended_at=utc(last_month),
        )
        ctx.invoke(
            "post_auxiliary_call",
            aux_task="title_generation", session_id="history",
            task_id="aux-hist", api_request_id="hist-aux",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=0, miss=60, completion=8),
            error=None, streaming=False,
            started_at=utc(last_month), ended_at=utc(last_month),
        )
        checker.check("historical rows recorded", ledger.count() == 3,
                      f"ledger has {ledger.count()} rows")

        # -- the simulated user turn ---------------------------------------
        print("\n[3/6] Simulated user turn: 3 provider requests + 1 auxiliary call")
        ctx.invoke("pre_llm_call", session_id=SESSION, turn_id=TURN,
                   model=MODEL, platform="cli")

        # Request 1 — conversation prompt, mostly served from the cache.
        first_started = datetime(2026, 10, 18, 15, 30, 2, tzinfo=TZ)
        ctx.invoke(
            "post_api_request",
            session_id=SESSION, turn_id=TURN, api_request_id="smoke-req-1",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=4096, miss=512, completion=180),
            started_at=utc(first_started), ended_at=utc(first_started),
        )
        print("  req 1  prompt 4,608 tokens (4,096 cache hit) -> model asks for a tool")

        # Request 2 — tool-call round: the tool result re-enters the prompt.
        second_started = datetime(2026, 10, 18, 15, 30, 6, tzinfo=TZ)
        ctx.invoke(
            "post_api_request",
            session_id=SESSION, turn_id=TURN, api_request_id="smoke-req-2",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=0, miss=1500, completion=260),
            started_at=utc(second_started), ended_at=utc(second_started),
        )
        print("  req 2  tool call executed, 1,500 fresh input tokens -> final answer")

        # Request 3 — final answer.
        third_started = datetime(2026, 10, 18, 15, 30, 11, tzinfo=TZ)
        ctx.invoke(
            "post_api_request",
            session_id=SESSION, turn_id=TURN, api_request_id="smoke-req-3",
            model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=2048, miss=300, completion=420),
            started_at=utc(third_started), ended_at=utc(third_started),
        )
        print("  req 3  final answer streamed (2,048 cached, 300 fresh, 420 output)")

        # Auxiliary call — title generation, ledger only (never in the footer).
        aux_started = datetime(2026, 10, 18, 15, 30, 13, tzinfo=TZ)
        ctx.invoke(
            "post_auxiliary_call",
            aux_task="title_generation", session_id=SESSION, task_id="smoke-aux",
            api_request_id="smoke-aux-1", model=MODEL, provider="bailian",
            usage=deepseek_usage(hit=0, miss=80, completion=12),
            error=None, streaming=False,
            started_at=utc(aux_started), ended_at=utc(aux_started),
        )
        print("  aux    title generation (80 input / 12 output), ledger only")

        checker.check("all four requests in the ledger", ledger.count() == 7,
                      f"ledger has {ledger.count()} rows (expected 7)")

        # -- footer ----------------------------------------------------------
        print("\n[4/6] transform_llm_output — assistant reply with footer")
        reply = (
            "北京今天多云转晴，气温 18–26℃，适合外出。\n"
            "我已经查过未来三天的天气，周末有阵雨，记得带伞。"
        )
        rendered = ctx.invoke_one(
            "transform_llm_output", response_text=reply, session_id=SESSION,
            model=MODEL, platform="cli",
        )
        if rendered is None:
            checker.check("footer rendered", False, "transform returned None")
            rendered = reply
        else:
            checker.check("footer rendered", True)

        twice = ctx.invoke_one(
            "transform_llm_output", response_text=rendered, session_id=SESSION,
            model=MODEL, platform="cli",
        )
        checker.check("footer rendering is idempotent", twice == rendered,
                      "calling transform twice changed the text")
        checker.check("footer appended once", rendered.count("📊") == 1,
                      f"found {rendered.count('📊')} footer blocks")
        checker.check("footer has separator", "———" in rendered)

        print()
        print("-" * 78)
        print("FINAL ASSISTANT MESSAGE (as the user sees it)")
        print("-" * 78)
        print(rendered)
        print("-" * 78)

        # Turn totals: input 512+1500+300 = 2312, cache 4096+0+2048 = 6144,
        # output 180+260+420 = 860 -> 9316 tokens.
        checker.contains("footer shows input tokens", rendered, "2,312")
        checker.contains("footer shows cache-hit tokens", rendered, "6,144")
        checker.contains("footer shows output tokens", rendered, "860")
        checker.contains("footer shows summed total", rendered, "9,316")
        checker.contains("footer shows the model", rendered, "DeepSeek-V4.1-flash")
        checker.contains("footer shows today's cumulative cost", rendered,
                         "今日累计")
        checker.contains("footer shows the session total", rendered, "会话累计")

        turn_usage = plugin.tracker.current(SESSION).usage
        off_peak_cost = (turn_usage.input_uncached * 1.0
                         + turn_usage.cache_read * 0.1
                         + turn_usage.output * 4.0) / 1_000_000
        peak_cost = (turn_usage.input_uncached * 2.0
                     + turn_usage.cache_read * 0.2
                     + turn_usage.output * 8.0) / 1_000_000
        expected_cost = off_peak_cost if now.hour >= 22 or now.hour < 8 else peak_cost
        checker.contains("footer shows the computed cost", rendered,
                         f"¥{expected_cost:.6f}")
        checker.contains("footer shows the pricing tier", rendered, "高峰")

        # History hygiene: the footer is presentation only.  The llm_request
        # middleware strips it from the *outgoing* request so the model never
        # re-reads its own billing footer on later turns.
        first_request = {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": "You are Hermes."},
                {"role": "user", "content": "北京天气怎么样？"},
                {"role": "assistant", "content": rendered},
                {"role": "user", "content": "谢谢"},
            ],
        }
        middleware_result = ctx.invoke_middleware("llm_request", request=first_request)
        if middleware_result is None:
            checker.check("llm_request middleware strips history footers", False,
                          "middleware returned None")
        else:
            cleaned = middleware_result["request"]["messages"][2]["content"]
            checker.check("llm_request middleware strips history footers",
                          "📊" not in cleaned and "———" not in cleaned)
            checker.check("middleware leaves the rendered transcript intact",
                          "📊" in first_request["messages"][2]["content"])
            checker.check("middleware result names its source",
                          middleware_result.get("source") == "token-billing")

        # -- finalized reports ----------------------------------------------
        print("\n[5/6] Finalizing yesterday and last month")
        day_payload = plugin.finalize_report("day")       # default = yesterday
        month_payload = plugin.finalize_report("month")   # default = last month
        checker.check("daily report key is yesterday",
                      day_payload["period"]["key"] == "2026-10-17",
                      str(day_payload["period"]["key"]))
        checker.check("monthly report key is last month",
                      month_payload["period"]["key"] == "2026-09",
                      str(month_payload["period"]["key"]))
        checker.check("daily report counted yesterday's request",
                      day_payload["requests"] == 1,
                      f"requests={day_payload['requests']}")
        checker.check("monthly report counted last month's requests",
                      month_payload["requests"] == 2,
                      f"requests={month_payload['requests']}")

        day_path = Path(day_payload["report_path"] or "")
        month_path = Path(month_payload["report_path"] or "")
        checker.check("daily report file written", day_path.is_file(), str(day_path))
        checker.check("monthly report file written", month_path.is_file(),
                      str(month_path))

        # Idempotency: finalising again must return the frozen payload.
        day_again = plugin.finalize_report("day", "2026-10-17")
        checker.check("finalize is idempotent",
                      day_again["requests"] == day_payload["requests"]
                      and abs(day_again["cost_cny"] - day_payload["cost_cny"]) < 1e-12)

        print()
        print("-" * 78)
        print(f"DAILY REPORT  ({day_path.name})")
        print("-" * 78)
        print(day_path.read_text(encoding="utf-8").rstrip())
        print("-" * 78)
        print()
        print(f"MONTHLY REPORT  ({month_path.name})")
        print("-" * 78)
        print(month_path.read_text(encoding="utf-8").rstrip())
        print("-" * 78)

        # -- commands / tool / status --------------------------------------
        print("\n[6/6] Commands, tool and status")
        handle = ctx.command("billing")
        for args in ("today", "price", "help", "status", "yesterday"):
            try:
                text = handle(args)
            except Exception as exc:  # noqa: BLE001
                text = ""
                checker.check(f"/billing {args} handled", False, repr(exc))
            else:
                checker.check(f"/billing {args} handled",
                              isinstance(text, str) and bool(text.strip()))

        report_json = ctx.call_tool("billing_report", {"period": "today"})
        try:
            payload = json.loads(report_json)
        except ValueError as exc:
            checker.check("billing_report returns JSON", False, repr(exc))
        else:
            checker.check("billing_report returns JSON", "requests" in payload)
            checker.check("today's report includes the simulated turn",
                          payload["requests"] >= 3,
                          f"requests={payload.get('requests')}")

        status = plugin.status()
        checker.check("status reports the temp data dir",
                      os.path.abspath(status["data_dir"]) == os.path.abspath(tmpdir))
        checker.check("status reports ledger rows",
                      status["ledger_rows"] == 7,
                      f"ledger_rows={status['ledger_rows']}")

        # The install directory must never be written to.
        checker.check("plugin install directory untouched",
                      not (PLUGIN_DIR / "usage.db").exists())
        return checker.report()
    except Exception:  # noqa: BLE001 - the smoke test must report, not crash
        print("\nSMOKE TEST CRASHED")
        traceback.print_exc()
        return 2
    finally:
        if plugin is not None:
            for attribute in ("scheduler", "_scheduler"):
                scheduler = getattr(plugin, attribute, None)
                if scheduler is not None and hasattr(scheduler, "stop"):
                    try:
                        scheduler.stop()
                    except Exception:  # noqa: BLE001
                        pass
            for method in ("shutdown", "close"):
                fn = getattr(plugin, method, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        pass
                    break
        try:
            package = sys.modules.get(PACKAGE)
            if package is not None:
                from_plugin = importlib.import_module(f"{PACKAGE}.plugin")
                from_plugin._PLUGIN = None  # noqa: SLF001 - test teardown
        except Exception:  # noqa: BLE001
            pass
        # The demo passes its own Ledger instance, so BillingPlugin.shutdown()
        # deliberately does not close it — close it here before deleting files.
        if ledger is not None:
            try:
                ledger.close()
            except Exception:  # noqa: BLE001
                pass
        if old_env is None:
            os.environ.pop("HERMES_TOKEN_BILLING_DATA_DIR", None)
        else:
            os.environ["HERMES_TOKEN_BILLING_DATA_DIR"] = old_env
        # Windows keeps SQLite files open until every handle is closed; retry
        # briefly before giving up on cleanup.
        for attempt in range(10):
            try:
                shutil.rmtree(tmpdir)
                break
            except OSError:
                if attempt == 9:
                    print(f"warning: could not remove temp dir {tmpdir}",
                          file=sys.stderr)
                else:
                    import time

                    time.sleep(0.1)


if __name__ == "__main__":
    raise SystemExit(run())
