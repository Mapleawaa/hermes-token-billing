"""Packaging / import-contract tests: manifest, public API, stdlib-only rules.

``plugin.yaml`` is parsed with a tiny purpose-built reader because PyYAML is a
third-party dependency and the whole point of these tests is that the plugin
(and its test suite) stay stdlib-only.
"""

import ast
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

MANIFEST = harness.PLUGIN_DIR / "plugin.yaml"


def read_manifest() -> str:
    if not MANIFEST.is_file():
        raise unittest.SkipTest(f"plugin manifest missing: {MANIFEST}")
    return MANIFEST.read_text(encoding="utf-8")


def manifest_list(text: str, key: str) -> list[str]:
    """Return the ``key:`` block's ``- item`` entries (flat top-level list)."""

    items: list[str] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not inside:
            if stripped.startswith(f"{key}:"):
                inside = True
            continue
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
            continue
        if stripped and not line.startswith((" ", "\t")):
            break
    return items


def manifest_block(text: str, key: str) -> list[str]:
    """Return the raw lines of a top-level ``key:`` mapping block."""

    lines = text.splitlines()
    block: list[str] = []
    inside = False
    for line in lines:
        if not inside:
            if line.startswith(f"{key}:"):
                inside = True
            continue
        if line and not line.startswith((" ", "\t")):
            break
        block.append(line)
    return block


def schema_section_keys(text: str) -> list[str]:
    """Top-level keys declared under ``config_schema:``."""

    keys: list[str] = []
    for line in manifest_block(text, "config_schema"):
        if not line.strip() or line.startswith("\t"):
            continue
        if line.startswith("  ") and not line.startswith("    "):
            stripped = line.strip()
            if stripped.endswith(":") and " " not in stripped:
                keys.append(stripped[:-1])
    return keys


class ManifestTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.text = read_manifest()

    def test_name_and_version(self):
        self.assertIn("name: token-billing", self.text)
        self.assertIn("version:", self.text)

    def test_provides_hooks_lists_every_registered_hook(self):
        hooks = manifest_list(self.text, "provides_hooks")
        for hook in ("pre_llm_call", "post_api_request", "post_auxiliary_call",
                     "transform_llm_output", "on_session_end",
                     "on_session_finalize"):
            self.assertIn(hook, hooks)

    def test_provides_tools_lists_billing_report(self):
        self.assertIn("billing_report", manifest_list(self.text, "provides_tools"))

    def test_config_schema_declares_all_top_level_sections(self):
        keys = schema_section_keys(self.text)
        # SPEC §4 config tree: every section a user may edit in Desktop.
        for key in ("enabled", "currency", "footer", "pricing", "tracking",
                    "scheduler"):
            self.assertIn(key, keys)

    def test_config_schema_mentions_documented_settings(self):
        schema_block = "\n".join(manifest_block(self.text, "config_schema"))
        documented = (
            "enabled", "language", "style", "separator", "show_cache",
            "show_tier", "show_cumulative_today", "template", "timezone",
            "off_peak_start", "off_peak_end", "tier_labels", "default_model",
            "models", "include_auxiliary", "dedupe_by_request_id",
            "session_summary_in_footer", "strip_footer_from_history",
            "daily_time", "monthly_time", "catch_up", "keep_days",
        )
        for key in documented:
            self.assertIn(key, schema_block,
                          f"config_schema does not expose {key}")

    def test_declared_hooks_match_registration(self):
        plugin, ctx = self.make_registered_plugin()
        declared = set(manifest_list(self.text, "provides_hooks"))
        self.assertEqual(set(ctx.hooks), declared)

    def test_declared_tools_match_registration(self):
        plugin, ctx = self.make_registered_plugin()
        self.assertEqual(set(ctx.tools),
                         set(manifest_list(self.text, "provides_tools")))

    def test_provides_middleware_lists_registered_middleware(self):
        # ``hermes plugins validate`` fails the plugin with
        #   ✗ declared middleware — undeclared middleware registered
        # when a middleware is registered but not declared here, so the manifest
        # list must mirror the registrations exactly (same rule as hooks/tools).
        declared = manifest_list(self.text, "provides_middleware")
        self.assertEqual(declared, ["llm_request"])
        plugin, ctx = self.make_registered_plugin()
        self.assertEqual(declared, list(ctx.middleware.keys()))

    def test_manifest_omits_manifest_version(self):
        # Deliberately no ``manifest_version`` field.  On the production Hermes
        # build (v0.22.2) its ``_KNOWN_MANIFEST_FIELDS`` does not know
        # ``provides_middleware``: at manifest_version 2 that combination logs an
        # "unknown manifest field(s) ignored" WARNING on every load, while at v1
        # it is only a DEBUG line.  The ``provides_middleware`` declaration is
        # still required (validate gates catalog admission), so we keep the
        # declaration and stay on v1.  Do not bump this back without verifying
        # that the target Hermes release recognises ``provides_middleware`` at v2.
        self.assertNotIn("manifest_version", self.text)
        self.assertIn("provides_middleware:", self.text)


class PublicApiTests(unittest.TestCase):
    def test_package_exposes_register_and_get_plugin(self):
        pkg = harness.load_plugin()
        self.assertTrue(callable(pkg.register))
        self.assertTrue(callable(pkg.get_plugin))
        self.assertTrue(hasattr(pkg, "__version__"))

    def test_package_exposes_documented_classes(self):
        pkg = harness.load_plugin()
        for name in ("BillingPlugin", "Config", "DEFAULTS", "Ledger",
                     "TurnTracker", "Usage", "PriceBook", "ReportScheduler"):
            self.assertTrue(hasattr(pkg, name), f"package is missing {name}")

    def test_all_plugin_modules_import(self):
        harness.load_plugin()
        for module_name in ("paths", "tzutil", "config", "pricing", "ledger",
                            "tracker", "footer", "reports", "scheduler",
                            "plugin", "commands", "cli", "schemas", "tools"):
            module = harness.module(module_name)
            self.assertIsNotNone(module, module_name)

    def test_get_plugin_is_none_before_register(self):
        pkg = harness.load_plugin()
        plugin = harness.module("plugin")
        previous = plugin._PLUGIN  # noqa: SLF001
        plugin._PLUGIN = None  # noqa: SLF001
        try:
            self.assertIsNone(pkg.get_plugin())
        finally:
            plugin._PLUGIN = previous  # noqa: SLF001

    def test_functional_helpers_are_callable(self):
        pricing = harness.module("pricing")
        for name in ("is_off_peak", "classify_tier", "compute_cost",
                     "compute_breakdown"):
            self.assertTrue(callable(getattr(pricing, name, None)), name)
        footer = harness.module("footer")
        for name in ("render", "append", "strip", "contains_footer",
                     "format_cost", "format_int"):
            self.assertTrue(callable(getattr(footer, name, None)), name)
        reports = harness.module("reports")
        for name in ("render_markdown", "write"):
            self.assertTrue(callable(getattr(reports, name, None)), name)

    def test_plugin_yaml_is_not_written_at_runtime(self):
        before = MANIFEST.stat().st_mtime_ns if MANIFEST.is_file() else None
        harness.load_plugin()
        after = MANIFEST.stat().st_mtime_ns if MANIFEST.is_file() else None
        self.assertEqual(before, after)


class StdlibOnlyTests(unittest.TestCase):
    """SPEC §14: no third-party packages, only the standard library."""

    def test_plugin_modules_import_only_stdlib(self):
        import sys as _sys

        allowed = set(getattr(_sys, "stdlib_module_names", ()))
        # Local package modules + Hermes' own optional integration modules are
        # handled separately (the latter are imported lazily inside try/except).
        local = {module.stem for module in harness.PLUGIN_DIR.glob("*.py")}
        optional = {"plugins"}
        offenders = []
        for path in sorted(harness.PLUGIN_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root not in allowed and root not in local | optional:
                            offenders.append(f"{path.name}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        continue  # relative import inside the package
                    root = (node.module or "").split(".")[0]
                    if not root:
                        continue
                    if root not in allowed and root not in local | optional:
                        offenders.append(
                            f"{path.name}: from {node.module} import ...")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_harness_imports_only_stdlib(self):
        import sys as _sys

        allowed = set(getattr(_sys, "stdlib_module_names", ()))
        path = Path(__file__).resolve().parent / "harness.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in allowed and root != "harness":
                        offenders.append(alias.name)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                root = (node.module or "").split(".")[0]
                if root and root not in allowed and root != "harness":
                    offenders.append(node.module)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
