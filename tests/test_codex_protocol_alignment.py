#!/usr/bin/env python3
"""Tests for Codex 0.169.0 & ChatGPT Desktop 26.1111+ protocol alignment."""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import strategy_runtime  # noqa: E402
from analysis_core.model import CodexExecRunner  # noqa: E402
from telemetry_core import app_server  # noqa: E402

_REC_SPEC = importlib.util.spec_from_file_location(
    "check_recommendation", SCRIPTS / "check-recommendation.py"
)
assert _REC_SPEC is not None and _REC_SPEC.loader is not None
check_recommendation = importlib.util.module_from_spec(_REC_SPEC)
sys.modules["check_recommendation"] = check_recommendation
_REC_SPEC.loader.exec_module(check_recommendation)


def _write_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class CodexProtocolAlignmentTests(unittest.TestCase):
    def test_discover_codex_runtime_prefers_codex_cli_bin_and_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            pointer = fake_home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/codex-path"
            pointed_bin = fake_home / "opt/codex-custom/codex"
            cli_bin = fake_home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
            legacy_bin = fake_home / "Applications/ChatGPT.app/Contents/Resources/codex"
            _write_exe(pointed_bin)
            _write_exe(cli_bin)
            _write_exe(legacy_bin)
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(str(pointed_bin) + "\n", encoding="utf-8")

            with (
                mock.patch("pathlib.Path.home", return_value=fake_home),
                mock.patch.dict(os.environ, {"PATH": "/usr/bin", "CODEX_HOME": str(fake_home / ".codex")}, clear=False),
            ):
                os.environ.pop("CODEX_FLOW_CODEX_PATH", None)
                found, dirs = app_server.discover_codex_runtime()
                self.assertEqual(found, pointed_bin)
                self.assertIn(cli_bin.parent, dirs)

                pointer.unlink()
                found2, _ = app_server.discover_codex_runtime()
                self.assertEqual(found2, cli_bin)

    def test_usage_summary_delta_and_merge_propagate_native_usd_micros(self) -> None:
        before = app_server.usage_summary(
            {
                "estimatedUsageCreditsMicros": 1000,
                "estimatedUsageUsdMicros": 500,
                "nativeUsageUsdMicros": 420,
                "groups": [
                    {
                        "model": "gpt-6-astra",
                        "reasoningEffort": "high",
                        "speed": "standard",
                        "inputTokens": 100,
                        "cachedInputTokens": 20,
                        "netNewInputTokens": 80,
                        "outputTokens": 40,
                        "totalTokens": 140,
                        "estimatedUsageCreditsMicros": 1000,
                        "estimatedUsageUsdMicros": 500,
                        "nativeUsageUsdMicros": 420,
                    }
                ],
            }
        )
        after = app_server.usage_summary(
            {
                "estimatedUsageCreditsMicros": 2500,
                "estimatedUsageUsdMicros": 1200,
                "nativeUsageUsdMicros": 950,
                "groups": [
                    {
                        "model": "gpt-6-astra",
                        "reasoningEffort": "high",
                        "speed": "standard",
                        "inputTokens": 250,
                        "cachedInputTokens": 50,
                        "netNewInputTokens": 200,
                        "outputTokens": 110,
                        "totalTokens": 360,
                        "estimatedUsageCreditsMicros": 2500,
                        "estimatedUsageUsdMicros": 1200,
                        "nativeUsageUsdMicros": 950,
                    }
                ],
            }
        )
        delta = app_server.usage_delta(before, after)
        assert delta is not None
        self.assertEqual(delta["native_usd_micros"], 530)
        self.assertEqual(delta["groups"][0]["native_usd_micros"], 530)
        merged = app_server.merge_usage({"input_tokens": 150, "output_tokens": 70, "total_tokens": 220}, delta)
        assert merged is not None
        self.assertEqual(merged["native_usd_micros"], 530)

    def test_rate_limits_account_id_and_paginated_thread_turns(self) -> None:
        self.assertEqual(
            app_server.rate_limits_account_id({"accountId": "acct-rl-123"}),
            "acct-rl-123",
        )
        server = object.__new__(app_server.AppServer)
        server.process = None
        server.messages = queue.Queue()
        server.next_id = 1
        requests: list[tuple[str, dict]] = []

        def fake_request(method, params=None):
            requests.append((method, params or {}))
            if (params or {}).get("cursor") is None:
                return {
                    "data": [
                        {
                            "id": "turn-newest",
                            "status": "completed",
                            "items": [],
                        }
                    ],
                    "nextCursor": "cur-2",
                }
            return {
                "data": [
                    {
                        "id": "turn-target",
                        "status": "completed",
                        "rootTurnId": "turn-root",
                        "startedAt": 1700000000,
                        "completedAt": 1700000012,
                        "durationMs": 12000,
                        "items": [
                            {"type": "agentMessage", "phase": "commentary", "text": "working"},
                            {"type": "agentMessage", "phase": "final_answer", "text": "Done cleanly."},
                        ],
                    }
                ],
                "nextCursor": None,
            }

        server.request = fake_request  # type: ignore[assignment]
        turns = server.thread_turns("thread-1", limit=1, items_view="full", max_pages=5)
        self.assertEqual(len(turns), 2)
        self.assertEqual(requests[0][0], "thread/turns/list")
        self.assertEqual(requests[1][1]["cursor"], "cur-2")
        evidence = app_server.paginated_turn_parent_evidence(turns, "turn-target")
        assert evidence is not None
        self.assertEqual(evidence["final_text"], "Done cleanly.")
        self.assertEqual(evidence["root_turn_id"], "turn-root")
        self.assertEqual(evidence["started_at_ms"], 1700000000 * 1000)

    def test_runner_self_heals_strict_config_and_parses_agent_message_camel_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            private_cfg = state / "private" / "codex-home" / "config.toml"
            private_cfg.parent.mkdir(parents=True, exist_ok=True)
            private_cfg.write_text('[features]\nweb_search = "disabled"\n', encoding="utf-8")

            runner = CodexExecRunner(state, "gpt-6-luna", process_factory=mock.MagicMock())
            written = private_cfg.read_text(encoding="utf-8")
            self.assertIn('web_search = "disabled"\n\n[features]', written)
            self.assertIn("multi_agent_v2 = false", written)
            self.assertIn("features.multi_agent_v2=false", runner._argv("summary"))

            payload = json.dumps({"text": "Fixed strict config layout", "caveats": []})
            event_line = json.dumps(
                {"type": "item.completed", "item": {"type": "agentMessage", "text": payload}}
            )
            parsed = runner._parse_output(event_line + "\n", "summary")
            self.assertEqual(parsed["text"], "Fixed strict config layout")

    def test_live_codex_strict_config_if_0_169_available(self) -> None:
        codex_bin = shutil.which("codex")
        if not codex_bin:
            self.skipTest("codex CLI not found in PATH")
        ver = subprocess.run([codex_bin, "--version"], capture_output=True, text=True)
        match = re.search(r"(\d+)\.(\d+)", ver.stdout or "")
        if not match or (int(match.group(1)), int(match.group(2))) < (0, 169):
            self.skipTest("codex >= 0.169 required for --strict-config check")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            analysis_state = base / "analysis-state"
            CodexExecRunner(analysis_state, "gpt-6-luna", codex_bin=codex_bin, process_factory=mock.MagicMock())
            analysis_home = analysis_state / "private" / "codex-home"
            env = {**os.environ, "CODEX_HOME": str(analysis_home)}
            res = subprocess.run(
                [codex_bin, "app-server", "--strict-config", "--print-startup-config"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_effort_next_caps_at_max_and_recommendation_supports_astra_and_catalog(self) -> None:
        self.assertIn("ultra", strategy_runtime.EFFORTS)
        self.assertEqual(strategy_runtime._effort_next("high"), "xhigh")
        self.assertEqual(strategy_runtime._effort_next("xhigh"), "max")
        self.assertEqual(strategy_runtime._effort_next("max"), "max")
        self.assertEqual(strategy_runtime._effort_next("ultra"), "ultra")

        discovered = check_recommendation.discover_models(
            "gpt-6-astra gpt-6.1-sol gpt-6-sol gpt-6-luna gpt-5.6-luna"
        )
        self.assertIn("gpt-6-astra", discovered)
        self.assertIn("gpt-6-luna", discovered)
        self.assertIn("gpt-6.1-sol", discovered)

        catalog_payload = json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6-astra",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "high"},
                            {"effort": "xhigh"},
                            {"effort": "max"},
                            {"effort": "ultra"},
                        ],
                    },
                    {
                        "slug": "gpt-6-luna",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "high"},
                            {"effort": "xhigh"},
                            {"effort": "max"},
                        ],
                    },
                ]
            }
        )
        parsed = check_recommendation.parse_codex_catalog(catalog_payload)
        parent, worker = check_recommendation.choose(parsed)
        self.assertEqual(parent.model, "gpt-6-astra")
        self.assertEqual(worker.model, "gpt-6-luna")


if __name__ == "__main__":
    unittest.main()
