"""``llm_request`` middleware tests (SPEC §10 “历史清理中间件”).

The footer is appended to the message that Hermes persists, so without a
middleware it would be replayed as conversation history on every later turn —
polluting the model's context and inflating input token counts.  The middleware
strips the footer from *outgoing* assistant messages only; the stored transcript
and the caller's request object stay untouched.
"""

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

FOOTER = (
    "———\n"
    "📊 本次用量：输入 1,234 · 缓存命中 1,000 · 输出 567 · 合计 2,801 tokens\n"
    "💸 本次费用：¥0.003602（错峰时段 · DeepSeek-V4.1-flash）\n"
    "📅 今日累计：¥0.123456"
)


class MiddlewareRegistrationTests(harness.PluginTestCase):
    def test_middleware_registered_from_register(self):
        plugin, ctx = self.make_registered_plugin()
        self.assertIn("llm_request", ctx.middleware)
        registered = ctx.middleware["llm_request"]
        # Bound methods are re-created per attribute access, so compare the
        # underlying instance + function rather than identity of the bound method.
        self.assertIs(registered.__self__, plugin)
        self.assertIs(registered.__func__,
                      type(plugin).on_llm_request)
        self.assertEqual(registered.__name__, "on_llm_request")

    def test_ctx_without_middleware_surface_still_registers_everything(self):
        ctx = harness.make_ctx(with_middleware=False)
        plugin, ctx = self.make_registered_plugin(ctx=ctx)
        # Hooks / commands / tool / CLI are unaffected.
        for hook in ("pre_llm_call", "post_api_request", "post_auxiliary_call",
                     "transform_llm_output", "on_session_end"):
            self.assertIn(hook, ctx.hooks)
        self.assertIn("billing", ctx.commands)
        self.assertIn("token-billing", ctx.cli_commands)
        self.assertIn("billing_report", ctx.tools)
        self.assertEqual(ctx.middleware, {})
        self.assertEqual(ctx.errors, [])

    def test_registration_survives_register_middleware_raising(self):
        ctx = harness.make_ctx()

        def broken_register_middleware(kind, callback=None, **kwargs):
            raise RuntimeError("middleware registry exploded")

        ctx.register_middleware = broken_register_middleware  # type: ignore[assignment]
        plugin, ctx = self.make_registered_plugin(ctx=ctx)
        self.assertIn("billing", ctx.commands)
        self.assertIn("billing_report", ctx.tools)


class MiddlewareStripTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.plugin, self.ctx = self.make_registered_plugin()
        self.middleware = self.plugin.on_llm_request

    # -- messages form -----------------------------------------------------
    def _messages_request(self):
        return {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "You are Hermes."},
                {"role": "user", "content": "北京的天气怎么样？"},
                {"role": "assistant", "content": "多云转晴。\n\n" + FOOTER},
                {"role": "user", "content": "谢谢"},
            ],
        }

    def test_strips_footer_from_assistant_message(self):
        request = self._messages_request()
        result = self.middleware(request=request)
        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("source"), "token-billing")
        self.assertIn("reason", result)
        updated = result["request"]
        self.assertEqual(updated["messages"][2]["content"], "多云转晴。")
        # Untouched messages are byte-identical.
        self.assertEqual(updated["messages"][0], request["messages"][0])
        self.assertEqual(updated["messages"][1], request["messages"][1])
        self.assertEqual(updated["messages"][3], request["messages"][3])
        # Non-message keys survive.
        self.assertEqual(updated["model"], "deepseek-v4.1-flash")

    def test_input_is_not_mutated(self):
        request = self._messages_request()
        snapshot = copy.deepcopy(request)
        self.middleware(request=request)
        self.assertEqual(request, snapshot)
        self.assertIn(FOOTER, request["messages"][2]["content"])

    def test_input_messages_list_not_mutated_in_place(self):
        request = self._messages_request()
        original_messages = request["messages"]
        snapshot = copy.deepcopy(original_messages)
        self.middleware(request=request)
        self.assertEqual(request["messages"], snapshot)
        self.assertIs(request["messages"], original_messages)

    def test_user_messages_are_never_stripped(self):
        request = {
            "messages": [
                {"role": "user", "content": "why is there a ——— in my message?\n\n"
                                            + FOOTER},
            ]
        }
        self.assertIsNone(self.middleware(request=request))

    def test_system_messages_are_never_stripped(self):
        request = {
            "messages": [
                {"role": "system", "content": "system\n\n" + FOOTER},
            ]
        }
        self.assertIsNone(self.middleware(request=request))

    def test_model_role_also_treated_as_assistant(self):
        request = {
            "messages": [
                {"role": "model", "content": "answer\n\n" + FOOTER},
            ]
        }
        result = self.middleware(request=request)
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["messages"][0]["content"], "answer")

    def test_no_footer_returns_none(self):
        request = {
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi there"},
            ]
        }
        self.assertIsNone(self.middleware(request=request))

    def test_multiple_footers_are_all_stripped(self):
        request = {
            "messages": [
                {"role": "assistant", "content": "first\n\n" + FOOTER},
                {"role": "assistant", "content": "second\n\n" + FOOTER},
            ]
        }
        result = self.middleware(request=request)
        self.assertEqual(result["request"]["messages"][0]["content"], "first")
        self.assertEqual(result["request"]["messages"][1]["content"], "second")

    # -- content-block form ------------------------------------------------
    def test_content_block_form_is_stripped(self):
        request = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Here is the answer.\n\n" + FOOTER},
                        {"type": "tool_use", "id": "t1", "name": "weather",
                         "input": {"city": "Beijing"}},
                    ],
                }
            ]
        }
        result = self.middleware(request=request)
        self.assertIsNotNone(result)
        blocks = result["request"]["messages"][0]["content"]
        self.assertEqual(blocks[0]["text"], "Here is the answer.")
        # Non-text blocks are preserved verbatim.
        self.assertEqual(blocks[1], request["messages"][0]["content"][1])
        self.assertIn(FOOTER, request["messages"][0]["content"][0]["text"])

    def test_content_block_without_footer_is_untouched(self):
        request = {
            "messages": [
                {"role": "assistant",
                 "content": [{"type": "text", "text": "plain answer"}]},
            ]
        }
        self.assertIsNone(self.middleware(request=request))

    def test_content_block_mixed_only_changed_block_replaced(self):
        request = {
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "hmm"},
                    {"type": "text", "text": "answer\n\n" + FOOTER},
                ]},
            ]
        }
        result = self.middleware(request=request)
        blocks = result["request"]["messages"][0]["content"]
        self.assertEqual(blocks[0], {"type": "thinking", "thinking": "hmm"})
        self.assertEqual(blocks[1]["text"], "answer")

    # -- Responses API form ------------------------------------------------
    def test_responses_api_input_form_is_stripped(self):
        request = {
            "input": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "answer\n\n" + FOOTER},
            ]
        }
        result = self.middleware(request=request)
        self.assertIsNotNone(result)
        updated = result["request"]
        self.assertEqual(updated["input"][1]["content"], "answer")
        self.assertNotIn("messages", updated)
        self.assertIn(FOOTER, request["input"][1]["content"])

    def test_responses_api_with_content_blocks(self):
        request = {
            "input": [
                {"role": "assistant", "content": [
                    {"type": "output_text", "text": "answer\n\n" + FOOTER},
                ]},
            ]
        }
        result = self.middleware(request=request)
        self.assertIsNotNone(result)
        self.assertEqual(
            result["request"]["input"][0]["content"][0]["text"], "answer")

    # -- fail-open ---------------------------------------------------------
    def test_missing_or_invalid_request_returns_none(self):
        cases = (
            {},
            {"request": None},
            {"request": "not-a-dict"},
            {"request": []},
            {"request": {}},
            {"request": {"messages": None}},
            {"request": {"messages": []}},
            {"request": {"messages": "not-a-list"}},
            {"request": {"messages": [None, 1, "x"]}},
            {"request": object()},
        )
        for payload in cases:
            try:
                result = self.middleware(**payload)
            except Exception as exc:  # noqa: BLE001
                self.fail(f"middleware raised {exc!r} for {payload!r}")
            self.assertIsNone(result, repr(payload))

    def test_no_kwargs_returns_none(self):
        self.assertIsNone(self.middleware())

    def test_garbage_message_shapes_do_not_raise(self):
        request = {
            "messages": [
                {"role": "assistant", "content": None},
                {"role": "assistant", "content": 42},
                {"role": "assistant", "content": {"nested": FOOTER}},
                {"role": "assistant"},
                {"content": "no role\n\n" + FOOTER},
            ]
        }
        self.assertIsNone(self.middleware(request=request))

    def test_garbage_usage_payloads_do_not_raise(self):
        # The middleware is also exercised while malformed hook payloads fly by.
        for usage in (None, "boom", {}, {"prompt_tokens": "x"}):
            self.ctx.invoke_hook("post_api_request", usage=usage)
            self.ctx.invoke_hook("post_auxiliary_call", usage=usage)
        self.assertIsNone(self.middleware(request={"messages": []}))

    # -- configuration -----------------------------------------------------
    def test_disabled_by_tracking_flag(self):
        plugin, ctx = self.make_registered_plugin(
            {"tracking": {"strip_footer_from_history": False}})
        request = self._messages_request()
        self.assertIsNone(plugin.on_llm_request(request=request))
        self.assertIn(FOOTER, request["messages"][2]["content"])

    def test_disabled_when_plugin_disabled(self):
        plugin, ctx = self.make_registered_plugin({"enabled": False})
        self.assertIsNone(plugin.on_llm_request(request=self._messages_request()))

    def test_custom_separator_is_stripped(self):
        plugin, ctx = self.make_registered_plugin(
            {"footer": {"separator": "====="}})
        custom_footer = "=====\n📊 本次用量：输入 1 · 输出 2 · 合计 3 tokens"
        request = {
            "messages": [
                {"role": "assistant", "content": "answer\n\n" + custom_footer},
            ]
        }
        result = plugin.on_llm_request(request=request)
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["messages"][0]["content"], "answer")

    def test_english_footer_is_stripped(self):
        plugin, ctx = self.make_registered_plugin({"footer": {"language": "en"}})
        english_footer = (
            "———\n"
            "📊 Turn usage: Input 1,234 · Cache hit 1,000 · Output 567 · "
            "Total 2,801 tokens\n"
            "💸 Turn cost: ¥0.003602 (off-peak · DeepSeek-V4.1-flash)"
        )
        request = {
            "messages": [
                {"role": "assistant", "content": "answer\n\n" + english_footer},
            ]
        }
        result = plugin.on_llm_request(request=request)
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["messages"][0]["content"], "answer")

    def test_end_to_end_footer_roundtrip_through_middleware(self):
        # Record a turn, render the footer, then verify the middleware removes it
        # from the next outgoing request while the stored text keeps it.
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id="s", turn_id="t"))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", turn_id="t", api_request_id="r1",
            usage=harness.deepseek_usage(hit=10, miss=20, completion=5),
            started_at="2026-10-18T03:00:00+00:00"))
        rendered = ctx.invoke_hook_values(
            "transform_llm_output",
            **harness.transform_payload(response_text="stored answer", session_id="s"))[0]
        self.assertIn("📊", rendered)

        request = {
            "messages": [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": rendered},
                {"role": "user", "content": "q2"},
            ]
        }
        result = plugin.on_llm_request(request=request)
        self.assertIsNotNone(result)
        cleaned = result["request"]["messages"][1]["content"]
        self.assertEqual(cleaned, "stored answer")
        # The persisted transcript (rendered) still shows the footer.
        self.assertIn("📊", rendered)
        # ...and the caller's request object was not mutated.
        self.assertIn("📊", request["messages"][1]["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
