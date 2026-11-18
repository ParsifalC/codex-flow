#!/usr/bin/env python3
"""Unit and integration tests for shared TOML policy I/O and `[analysis]` defaults."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import localization  # noqa: E402
import policy_io  # noqa: E402
import strategy_runtime  # noqa: E402
import updater  # noqa: E402
from telemetry_core import common  # noqa: E402


class PolicyIoTest(unittest.TestCase):
    def test_strip_inline_comment_and_quotes_preserves_quoted_hashes(self) -> None:
        self.assertEqual(
            policy_io.strip_inline_comment_and_quotes('"gpt-6#tag" # comment'),
            "gpt-6#tag",
        )
        self.assertEqual(
            policy_io.strip_inline_comment_and_quotes("'literal # keep' # strip"),
            "literal # keep",
        )
        self.assertEqual(
            policy_io.strip_inline_comment_and_quotes(r'"escaped \"quote\" \\ path" # c'),
            'escaped "quote" \\ path',
        )
        self.assertEqual(
            policy_io.strip_inline_comment_and_quotes("42 # inline note"),
            "42",
        )

    def test_read_root_and_section_values_with_utf8_bom_and_crlf(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            policy = Path(tmp) / "codex-flow.toml"
            content = (
                "schema_version = 4 # top comment\r\n"
                "\r\n"
                "[parent]\r\n"
                'min_reasoning_effort = "max" # parent effort\r\n'
                "\r\n"
                "[worker]\r\n"
                'min_reasoning_effort = "xhigh"\r\n'
            )
            policy.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))

            self.assertEqual(policy_io.read_root_value(policy, "schema_version"), "4")
            self.assertIsNone(policy_io.read_root_value(policy, "min_reasoning_effort"))
            self.assertEqual(
                policy_io.read_section_value(policy, "parent", "min_reasoning_effort"),
                "max",
            )
            self.assertEqual(
                policy_io.read_section_value(policy, "worker", "min_reasoning_effort"),
                "xhigh",
            )

    def test_read_section_bool_strict_and_int(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            policy = Path(tmp) / "codex-flow.toml"
            policy.write_text(
                '[strategy]\nenabled = "maybe"\n\n[analysis]\nenabled = true\ndaily_call_limit = 60\n',
                encoding="utf-8",
            )
            self.assertTrue(policy_io.read_section_bool(policy, "analysis", "enabled", False))
            self.assertEqual(policy_io.read_section_int(policy, "analysis", "daily_call_limit", 0), 60)
            self.assertFalse(policy_io.read_section_bool(policy, "strategy", "enabled", False))
            with self.assertRaises(ValueError):
                policy_io.read_section_bool(policy, "strategy", "enabled", True, strict=True)

    def test_set_section_value_updates_only_target_section_and_creates_when_allowed(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.toml"
            with self.assertRaises(FileNotFoundError):
                policy_io.set_section_value(missing, "ui", "language", '"zh"', create_if_missing=False)

            policy_io.set_section_value(missing, "ui", "language", '"zh"', create_if_missing=True)
            self.assertEqual(policy_io.read_section_value(missing, "ui", "language"), "zh")

            policy = Path(tmp) / "policy.toml"
            policy.write_text(
                "schema_version = 4\n\n[first]\n# keep comment\nflag = true\n\n[second]\nflag = false\n",
                encoding="utf-8",
            )
            policy_io.set_section_value(policy, "first", "flag", "false")
            policy_io.set_section_value(policy, "first", "added", policy_io.format_toml_string('a "b"'))
            policy_io.set_section_value(policy, "analysis", "daily_call_limit", "30")

            self.assertEqual(policy_io.read_section_value(policy, "first", "flag"), "false")
            self.assertEqual(policy_io.read_section_value(policy, "second", "flag"), "false")
            self.assertEqual(policy_io.read_section_value(policy, "first", "added"), 'a "b"')
            self.assertEqual(policy_io.read_section_int(policy, "analysis", "daily_call_limit", 0), 30)
            self.assertIn("# keep comment", policy.read_text(encoding="utf-8"))

    def test_defaults_toml_keeps_schema_4_and_analysis_section(self) -> None:
        defaults = ROOT / "policy" / "defaults.toml"
        self.assertEqual(policy_io.read_root_value(defaults, "schema_version"), "4")
        self.assertTrue(policy_io.read_section_bool(defaults, "analysis", "enabled", False))
        self.assertFalse(policy_io.read_section_bool(defaults, "analysis", "auto_extract", True))
        self.assertEqual(policy_io.read_section_value(defaults, "analysis", "model"), "auto")
        self.assertEqual(policy_io.read_section_int(defaults, "analysis", "timeout_seconds", 0), 90)
        self.assertEqual(policy_io.read_section_int(defaults, "analysis", "daily_call_limit", -1), 60)

    def test_refactored_callers_delegate_consistently(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            policy = home / "codex-flow.toml"
            policy.write_text('schema_version = 4\n\n[analysis]\ntimeout_seconds = 45\n', encoding="utf-8")

            orig_common_home = common.CODEX_HOME
            try:
                common.CODEX_HOME = home
                self.assertEqual(common.policy_value("analysis", "timeout_seconds"), "45")
                self.assertEqual(common.policy_int("analysis", "timeout_seconds", 90), 45)
            finally:
                common.CODEX_HOME = orig_common_home

            strategy_runtime.set_policy_value(policy, "strategy", "enabled", "false", quote=False)
            self.assertFalse(strategy_runtime._policy_bool(policy, "strategy", "enabled", True, strict=True))

            localization.set_configured_language("zh", policy)
            self.assertEqual(localization.configured_language(policy), "zh")

            updater.set_policy_value(policy, "update", "channel", "beta")
            self.assertEqual(
                updater._simple_toml_value(policy.read_text(encoding="utf-8"), "update", "channel"),
                "beta",
            )


if __name__ == "__main__":
    unittest.main()
