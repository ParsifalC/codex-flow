from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import ssl
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import call, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("codex_flow_updater", ROOT / "scripts" / "updater.py")
assert SPEC and SPEC.loader
updater = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = updater
SPEC.loader.exec_module(updater)

PKG_SPEC = importlib.util.spec_from_file_location("codex_flow_packager", ROOT / "scripts" / "package-release.py")
assert PKG_SPEC and PKG_SPEC.loader
packager = importlib.util.module_from_spec(PKG_SPEC)
PKG_SPEC.loader.exec_module(packager)

RUNTIME_SPEC = importlib.util.spec_from_file_location(
    "codex_flow_runtime_config", ROOT / "scripts" / "update_runtime_config.py"
)
assert RUNTIME_SPEC and RUNTIME_SPEC.loader
runtime_config = importlib.util.module_from_spec(RUNTIME_SPEC)
sys.modules[RUNTIME_SPEC.name] = runtime_config
RUNTIME_SPEC.loader.exec_module(runtime_config)


class UpdaterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.codex_home = self.root / ".codex"
        self.state = self.codex_home / "codex-flow"
        self.state.mkdir(parents=True)
        (self.state / "version").write_text("1.7.0\n", encoding="utf-8")
        (self.codex_home / "codex-flow.toml").write_text(
            "schema_version = 4\n\n"
            "[telemetry]\n"
            "enabled = false\n\n"
            "[update]\n"
            "channel = \"stable\"\n"
            "check = true\n"
            "check_interval_hours = 24\n"
            "notify_cli = true\n"
            "notify_app = true\n"
            "auto_install = false\n",
            encoding="utf-8",
        )
        (self.codex_home / "config.toml").write_text(
            "# user sentinel\n[unrelated]\nkeep_me = true\n",
            encoding="utf-8",
        )
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.env = patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_home),
                "CODEX_FLOW_BIN_DIR": str(self.bin_dir),
                "CODEX_FLOW_UPDATE_SKIP_DOCTOR": "1",
            },
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def manifest(self, version: str = "1.8.0", artifact: dict | None = None) -> dict:
        return {
            "schema": 1,
            "version": version,
            "channel": "stable",
            "restart_required": True,
            "artifacts": {
                updater.platform_key(): artifact
                or {
                    "url": "https://example.invalid/codex-flow.tar.gz",
                    "sha256": "0" * 64,
                    "format": "tar.gz",
                }
            },
        }

    def test_version_order_handles_stable_and_prerelease(self) -> None:
        self.assertTrue(updater.is_newer("1.8.0", "1.7.9"))
        self.assertTrue(updater.is_newer("1.8.0", "1.8.0-beta.3"))
        self.assertFalse(updater.is_newer("1.8.0-beta.1", "1.8.0"))
        self.assertTrue(updater.is_newer("2.0", "1.99.99"))

    def test_worker_agent_provider_is_explicit_or_omitted(self) -> None:
        defaults = self.root / "defaults.toml"
        defaults.write_text(
            '[models]\nworker_model = "fixture-worker"\n'
            '[reasoning.worker]\nminimum = "xhigh"\n'
            '[runtime]\nmax_concurrent_threads = 4\n',
            encoding="utf-8",
        )
        agents = self.codex_home / "agents"
        agents.mkdir()
        for name in runtime_config.MANAGED_AGENT_FILES:
            (agents / name).write_text(
                'name = "fixture"\nmodel = "old-model"\n'
                'model_provider = "old-provider"\n',
                encoding="utf-8",
            )

        policy = self.codex_home / "worker-policy.toml"
        policy.write_text(
            '[worker]\nmodel = "claude-sonnet"\nmodel_provider = "anthropic"\n',
            encoding="utf-8",
        )
        runtime_config.reconcile(self.codex_home / "runtime.toml", policy, defaults, agents)
        for name in runtime_config.MANAGED_AGENT_FILES:
            text = (agents / name).read_text(encoding="utf-8")
            self.assertIn('model = "claude-sonnet"', text)
            self.assertIn('model_provider = "anthropic"', text)

        policy.write_text('[worker]\nmodel = "auto"\nmodel_provider = "auto"\n', encoding="utf-8")
        runtime_config.reconcile(self.codex_home / "runtime.toml", policy, defaults, agents)
        for name in runtime_config.MANAGED_AGENT_FILES:
            text = (agents / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^model(?:_provider)?\s*=")

    def test_check_writes_shared_state_and_menu_label(self) -> None:
        manifest_path = self.root / "manifest.json"
        manifest_path.write_text(json.dumps(self.manifest()), encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_FLOW_UPDATE_MANIFEST_URL": str(manifest_path)}, clear=False):
            state = updater.check_for_updates(force=True)
        self.assertTrue(state.update_available)
        self.assertEqual(state.latest_version, "1.8.0")
        self.assertEqual(state.status, "available")
        self.assertEqual(updater.update_menu_label("zh", state), "🆕 更新 codex-flow · v1.8.0 可用")
        cached = json.loads((self.state / "state" / "update.json").read_text(encoding="utf-8"))
        self.assertEqual(cached["current_version"], "1.7.0")
        self.assertEqual(cached["latest_version"], "1.8.0")

    def test_pre_ota_older_release_is_treated_as_latest(self) -> None:
        release = {
            "tag_name": "v1.6.0",
            "draft": False,
            "prerelease": False,
            "html_url": "https://example.invalid/releases/v1.6.0",
            "assets": [],
        }
        with patch.object(updater, "_request_json", return_value=[release]):
            state = updater.check_for_updates(force=True)
        self.assertEqual(state.status, "latest")
        self.assertEqual(state.current_version, "1.7.0")
        self.assertEqual(state.latest_version, "1.7.0")
        self.assertFalse(state.update_available)
        self.assertIsNone(state.last_error)

    def test_stable_channel_rejects_unmarked_beta_tag(self) -> None:
        release = {"tag_name": "v1.8.0-beta.1", "draft": False, "prerelease": False}
        self.assertFalse(updater._release_matches_channel(release, "stable"))
        self.assertTrue(updater._release_matches_channel(release, "beta"))

    def test_menu_can_disable_cli_update_badge(self) -> None:
        state = updater.UpdateState(current_version="1.7.0", latest_version="1.8.0", update_available=True, notify_cli=False)
        self.assertEqual(updater.update_menu_label("en", state), "🔄 Check for updates")

    def test_manifest_enforces_minimum_updater_version(self) -> None:
        manifest = self.manifest()
        manifest["minimum_updater_version"] = "1.1.0"
        with self.assertRaises(RuntimeError):
            updater._validate_manifest(manifest)

    def test_safe_extract_rejects_zip_path_traversal(self) -> None:
        archive = self.root / "bad.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("../escape.txt", "bad")
        with self.assertRaises(RuntimeError):
            updater.safe_extract(archive, self.root / "extract")

    def test_snapshot_and_runtime_sync_include_pet_dispatcher_without_touching_pet_store(self) -> None:
        pet_dir = self.state / "pets" / "installed" / "local-boba"
        pet_dir.mkdir(parents=True)
        (pet_dir / "pet.json").write_text('{"id":"local-boba"}\n', encoding="utf-8")
        package = self.root / "pet-package"
        (package / "scripts").mkdir(parents=True)
        (package / "scripts" / "pets.py").write_text("# pet dispatcher\n", encoding="utf-8")
        (self.state / "pets.py").write_text("# old pet dispatcher\n", encoding="utf-8")
        (package / "scripts/pet_presets/dasheng").mkdir(parents=True)
        (package / "scripts/pet_presets/dasheng/pet.json").write_text("new bundle")
        (self.state / "pet_presets/dasheng").mkdir(parents=True)
        (self.state / "pet_presets/dasheng/pet.json").write_text("old bundle")

        backup = updater._snapshot("1.7.0")
        updater._sync_managed_runtime(package)

        self.assertEqual((backup / "managed" / "pets.py").read_text(encoding="utf-8"), "# old pet dispatcher\n")
        self.assertTrue(json.loads((backup / "managed" / "instructions-presence.json").read_text(encoding="utf-8"))["pets.py"])
        self.assertEqual((self.state / "pets" / "installed" / "local-boba" / "pet.json").read_text(encoding="utf-8"), '{"id":"local-boba"}\n')
        self.assertEqual((self.state / "pets" / "pets.py").exists(), False)
        self.assertEqual((self.state / "pets.py").read_text(encoding="utf-8"), "# pet dispatcher\n")
        self.assertEqual((backup / "managed/pet_presets/dasheng/pet.json").read_text(), "old bundle")
        self.assertEqual((self.state / "pet_presets/dasheng/pet.json").read_text(), "new bundle")

    def test_perform_update_from_local_release_artifact(self) -> None:
        agents = self.codex_home / "AGENTS.md"
        agents_original = b"OTA global sentinel without final newline"
        agents.write_bytes(agents_original)
        pet_dir = self.state / "pets" / "installed" / "local-boba"
        pet_dir.mkdir(parents=True)
        (pet_dir / "pet.json").write_text('{"id":"boba"}\n', encoding="utf-8")
        (self.state / "pets" / "current").write_text("local-boba", encoding="utf-8")
        package = self.root / "package"
        release_root = package / "codex-flow-1.8.0"
        (release_root / "scripts").mkdir(parents=True)
        (release_root / "templates").mkdir(parents=True)
        (release_root / "bin").mkdir(parents=True)
        (release_root / "policy").mkdir(parents=True)
        (release_root / "VERSION").write_text("1.8.0\n", encoding="utf-8")
        (release_root / "scripts" / "updater.py").write_text("# updater fixture\n", encoding="utf-8")
        (release_root / "scripts" / "manage-instructions.py").write_bytes(
            (ROOT / "scripts" / "manage-instructions.py").read_bytes()
        )
        (release_root / "templates" / "flow-pilot-instructions.md").write_bytes(
            (ROOT / "templates" / "flow-pilot-instructions.md").read_bytes()
        )
        launcher = release_root / "bin" / ("codex-flow.cmd" if os.name == "nt" else "codex-flow")
        launcher.write_text("@echo off\r\n" if os.name == "nt" else "#!/usr/bin/env bash\necho ota-fixture\n", encoding="utf-8")
        if os.name != "nt":
            launcher.chmod(0o755)
        (release_root / "policy" / "defaults.toml").write_text('[models]\nworker_model = "fixture-worker"\n\n[reasoning.worker]\nminimum = "xhigh"\n\n[runtime]\nmax_concurrent_threads = 4\n', encoding="utf-8")
        (release_root / "scripts" / "update_runtime_config.py").write_text(
            (ROOT / "scripts" / "update_runtime_config.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        archive = self.root / "codex-flow-1.8.0-test.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(release_root, arcname=release_root.name)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest = self.manifest(
            artifact={"url": str(archive), "sha256": digest, "format": "tar.gz"}
        )
        manifest_path = self.root / "manifest-install.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with patch.object(updater, "_find_running_codex_pids", return_value=[99999]):
            with patch.dict(os.environ, {"CODEX_FLOW_UPDATE_MANIFEST_URL": str(manifest_path)}, clear=False):
                state = updater.perform_update(force_check=True)

        self.assertEqual(state.current_version, "1.8.0")
        self.assertTrue(state.restart_required)
        self.assertEqual(state.pending_codex_pids, [99999])
        self.assertIsNotNone(state.restart_reason)
        self.assertEqual((self.state / "version").read_text(encoding="utf-8").strip(), "1.8.0")
        self.assertEqual((self.state / "previous-version").read_text(encoding="utf-8").strip(), "1.7.0")
        self.assertTrue((self.state / "versions" / "1.8.0" / "VERSION").exists())
        self.assertIn(b"<!-- codex-flow:begin -->", agents.read_bytes())
        self.assertTrue(agents.read_bytes().endswith(agents_original))
        self.assertTrue((self.state / "manage-instructions.py").exists())
        self.assertTrue((self.state / "flow-pilot-instructions.md").exists())
        self.assertEqual((self.state / "pets" / "installed" / "local-boba" / "pet.json").read_text(encoding="utf-8"), '{"id":"boba"}\n')
        self.assertEqual((self.state / "pets" / "current").read_text(encoding="utf-8"), "local-boba")
        self.assertTrue((self.bin_dir / ("codex-flow.cmd" if os.name == "nt" else "codex-flow")).exists())
        config_text = (self.codex_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("keep_me = true", config_text)
        self.assertIn('default_subagent_model = "fixture-worker"', config_text)
        policy_text = (self.codex_home / "codex-flow.toml").read_text(encoding="utf-8")
        self.assertIn('resolved_model = "fixture-worker"', policy_text)

    def test_cached_available_state_is_recomputed_after_another_process_updates(self) -> None:
        state = updater.UpdateState(
            current_version="1.7.0",
            latest_version="1.8.0",
            update_available=True,
            status="available",
        )
        updater.save_state(state)
        (self.state / "version").write_text("1.8.0\n", encoding="utf-8")
        loaded = updater.load_state()
        self.assertEqual(loaded.current_version, "1.8.0")
        self.assertFalse(loaded.update_available)
        self.assertEqual(loaded.status, "latest")

    def test_stale_lock_owned_by_live_process_is_not_stolen(self) -> None:
        lock = updater._lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(os.getpid()), encoding="ascii")
        os.utime(lock, (1, 1))
        with updater.update_lock(stale_seconds=1) as acquired:
            self.assertFalse(acquired)
        self.assertTrue(lock.exists())
        lock.unlink()

    def test_install_waits_for_inflight_background_check(self) -> None:
        acquired_writer: list[bool] = []
        errors: list[Exception] = []
        with updater.update_lock() as acquired:
            self.assertTrue(acquired)

            def acquire_writer() -> None:
                try:
                    with updater.install_lock(timeout_seconds=1.0, poll_interval=0.01):
                        acquired_writer.append(True)
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=acquire_writer)
            thread.start()
            time.sleep(0.05)
            self.assertTrue(thread.is_alive())
            self.assertEqual(acquired_writer, [])

        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(acquired_writer, [True])

    def test_flowpilot_restart_ack_is_independent_from_codex_restart(self) -> None:
        state = updater.load_state()
        state.restart_required = True
        state.flowpilot_restart_required = True
        updater.save_state(state)
        self.assertEqual(updater.main(["--ack-flowpilot-restart", "--quiet"]), 0)
        loaded = updater.load_state()
        self.assertTrue(loaded.restart_required)
        self.assertFalse(loaded.flowpilot_restart_required)
        self.assertEqual(updater.main(["--ack-restart", "--quiet"]), 0)
        self.assertFalse(updater.load_state().restart_required)

    def test_manifest_generator_uses_updater_protocol_version(self) -> None:
        source = (ROOT / "scripts" / "generate-release-manifest.py").read_text(encoding="utf-8")
        match = re.search(r'^MINIMUM_UPDATER_VERSION = "([^"]+)"$', source, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), updater.UPDATER_VERSION)

    def test_install_lock_rejects_concurrent_writer(self) -> None:
        with updater.install_lock():
            with self.assertRaisesRegex(RuntimeError, "still running"):
                with updater.install_lock(timeout_seconds=0):
                    pass

    def test_legacy_fallback_is_only_allowed_for_missing_ota_manifest(self) -> None:
        self.assertTrue(
            updater._legacy_fallback_allowed(
                RuntimeError("release v1.7.0 does not provide codex-flow-update.json")
            )
        )
        self.assertFalse(updater._legacy_fallback_allowed(RuntimeError("checksum mismatch")))
        self.assertFalse(
            updater._legacy_fallback_allowed(
                RuntimeError("another codex-flow update or rollback is already running")
            )
        )
        self.assertFalse(updater._legacy_fallback_allowed(RuntimeError("doctor failed")))

    def test_failed_health_check_restores_policy_and_does_not_commit_migration(self) -> None:
        original_policy = (self.codex_home / "codex-flow.toml").read_text(encoding="utf-8")
        original_config = (self.codex_home / "config.toml").read_text(encoding="utf-8")
        agents = self.codex_home / "AGENTS.md"
        agents_original = b"rollback sentinel without final newline"
        agents.write_bytes(agents_original)
        (self.state / "updater.py").write_text("# installed updater\n", encoding="utf-8")
        package = self.root / "failed-package"
        (package / "scripts" / "migrations").mkdir(parents=True)
        (package / "templates").mkdir(parents=True)
        (package / "scripts" / "updater.py").write_text("# new updater\n", encoding="utf-8")
        (package / "scripts" / "manage-instructions.py").write_bytes(
            (ROOT / "scripts" / "manage-instructions.py").read_bytes()
        )
        (package / "templates" / "flow-pilot-instructions.md").write_bytes(
            (ROOT / "templates" / "flow-pilot-instructions.md").read_bytes()
        )
        (package / "policy").mkdir(parents=True)
        (package / "policy" / "defaults.toml").write_text('[models]\nworker_model = "fixture-worker"\n\n[reasoning.worker]\nminimum = "xhigh"\n\n[runtime]\nmax_concurrent_threads = 4\n', encoding="utf-8")
        (package / "scripts" / "update_runtime_config.py").write_text(
            (ROOT / "scripts" / "update_runtime_config.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (package / "VERSION").write_text("1.8.0\n", encoding="utf-8")
        migration = package / "scripts" / "migrations" / "9999_test_failure.py"
        migration.write_text(
            "from pathlib import Path\nimport sys\np=Path(sys.argv[sys.argv.index('--policy')+1])\np.write_text(p.read_text()+'\\n# migrated\\n')\n",
            encoding="utf-8",
        )
        with patch.object(updater, "_run_health_check", side_effect=RuntimeError("doctor failed")):
            with self.assertRaisesRegex(RuntimeError, "doctor failed"):
                updater._install_package(package, "1.8.0", self.manifest())
        self.assertEqual(
            (self.codex_home / "codex-flow.toml").read_text(encoding="utf-8"),
            original_policy,
        )
        self.assertEqual(
            (self.codex_home / "config.toml").read_text(encoding="utf-8"),
            original_config,
        )
        migration_state = self.state / "state" / "migrations.json"
        self.assertFalse(migration_state.exists())
        self.assertEqual(agents.read_bytes(), agents_original)
        self.assertFalse((self.state / "instructions-state.json").exists())

    def test_legacy_update_detached_checkout_reinstalls_without_pull(self) -> None:
        source = self.root / "source"
        (source / ".git").mkdir(parents=True)
        (source / ("install.ps1" if os.name == "nt" else "install.sh")).write_text("fixture\n", encoding="utf-8")
        (self.state / "source").write_text(str(source) + "\n", encoding="utf-8")
        with patch.object(updater.subprocess, "check_output", return_value="HEAD\n"), \
             patch.object(updater.subprocess, "run") as run:
            run.return_value.returncode = 0
            result = updater._legacy_git_update()
        self.assertEqual(result, 0)
        commands = [c[0][0] for c in run.call_args_list]
        self.assertFalse(any("pull" in command for command in commands))
        self.assertTrue(any(("install.ps1" in " ".join(command)) or ("install.sh" in " ".join(command)) for command in commands))

    def test_rollback_uses_exact_snapshot_without_previous_package(self) -> None:
        original_source = self.root / "original-checkout"
        original_source.mkdir()
        (original_source / "VERSION").write_text("1.7.0\n", encoding="utf-8")
        (self.state / "source").write_text(str(original_source) + "\n", encoding="utf-8")
        (self.state / "updater.py").write_text("# old updater\n", encoding="utf-8")
        (self.bin_dir / ("codex-flow.cmd" if os.name == "nt" else "codex-flow")).write_text(
            "@echo off\r\n" if os.name == "nt" else "#!/usr/bin/env bash\n",
            encoding="utf-8",
        )

        package = self.root / "rollback-package"
        (package / "scripts").mkdir(parents=True)
        (package / "bin").mkdir(parents=True)
        (package / "policy").mkdir(parents=True)
        (package / "VERSION").write_text("1.8.0\n", encoding="utf-8")
        (package / "scripts" / "updater.py").write_text("# new updater\n", encoding="utf-8")
        (package / "scripts" / "update_runtime_config.py").write_text(
            (ROOT / "scripts" / "update_runtime_config.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (package / "policy" / "defaults.toml").write_text(
            '[models]\nworker_model = "fixture-worker"\n\n[reasoning.worker]\nminimum = "xhigh"\n\n[runtime]\nmax_concurrent_threads = 4\n',
            encoding="utf-8",
        )
        launcher = package / "bin" / ("codex-flow.cmd" if os.name == "nt" else "codex-flow")
        launcher.write_text("@echo off\r\n" if os.name == "nt" else "#!/usr/bin/env bash\n", encoding="utf-8")

        updater._install_package(package, "1.8.0", self.manifest())
        previous_package = self.state / "versions" / "1.7.0"
        if previous_package.exists():
            import shutil
            shutil.rmtree(previous_package)
        state = updater.rollback()
        self.assertEqual(state.current_version, "1.7.0")
        self.assertEqual(
            (self.state / "source").read_text(encoding="utf-8").strip(),
            str(original_source),
        )
        self.assertIn(
            "# user sentinel",
            (self.codex_home / "config.toml").read_text(encoding="utf-8"),
        )

    def test_safe_extract_rejects_tar_special_member(self) -> None:
        archive = self.root / "special.tar"
        with tarfile.open(archive, "w") as tf:
            info = tarfile.TarInfo("payload.fifo")
            info.type = tarfile.FIFOTYPE
            tf.addfile(info)
        with self.assertRaisesRegex(RuntimeError, "special member"):
            updater.safe_extract(archive, self.root / "special-extract")

    def test_restart_reminder_requires_explicit_acknowledgement(self) -> None:
        state = updater.load_state()
        state.restart_required = True
        updater.save_state(state)
        self.assertEqual(updater.main(["--ack-restart", "--quiet"]), 0)
        self.assertFalse(updater.load_state().restart_required)

    def test_ssl_context_returns_valid_context(self) -> None:
        ctx = updater._ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_ssl_context_falls_back_to_system_bundle(self) -> None:
        fake_paths = ssl.DefaultVerifyPaths(
            cafile=None,
            capath=None,
            openssl_cafile_env="SSL_CERT_FILE",
            openssl_cafile="/nonexistent/cert.pem",
            openssl_capath_env="SSL_CERT_DIR",
            openssl_capath="/nonexistent/certs",
        )

        def fake_exists(path: str) -> bool:
            return path == "/etc/ssl/cert.pem"

        with patch.object(ssl, "get_default_verify_paths", return_value=fake_paths):
            with patch.dict(sys.modules, {"certifi": None}):
                with patch.object(os.path, "exists", side_effect=fake_exists):
                    with patch.object(ssl.SSLContext, "load_verify_locations") as mock_load:
                        ctx = updater._ssl_context()
                        self.assertIsInstance(ctx, ssl.SSLContext)
                        # Windows' create_default_context() may preload the OS
                        # certificate store through this method before our
                        # explicit fallback. The fallback itself must still be
                        # the final load and use the discovered system bundle.
                        mock_load.assert_any_call(cafile="/etc/ssl/cert.pem")
                        self.assertEqual(
                            mock_load.call_args_list[-1],
                            call(cafile="/etc/ssl/cert.pem"),
                        )

    def test_release_package_keeps_runtime_dependencies(self) -> None:
        linux = {path.relative_to(ROOT).as_posix() for path in packager.iter_files("linux-x86_64")}
        for identifier in ("dasheng", "deepseek", "doraemon", "lulu-capybara-2", "noir-webling"):
            self.assertIn(f"scripts/pet_presets/{identifier}/pet.json", linux)
            self.assertIn(f"scripts/pet_presets/{identifier}/spritesheet.webp", linux)
        self.assertIn("bin/codex-flow", linux)
        self.assertIn("bin/codex-flow-mcp", linux)
        self.assertIn("benchmark/corpus.json", linux)
        self.assertIn("benchmark/results/.gitkeep", linux)
        self.assertIn("apps/chatgpt-mcp/server.py", linux)
        self.assertNotIn("apps/macos-overlay/build.sh", linux)
        mac = {path.relative_to(ROOT).as_posix() for path in packager.iter_files("darwin-arm64")}
        self.assertIn("apps/macos-overlay/build.sh", mac)
        self.assertIn("apps/macos-overlay/Sources/main.swift", mac)
        if (ROOT / "apps" / "macos-overlay" / "bin" / "FlowPilot").exists():
            self.assertIn("apps/macos-overlay/bin/FlowPilot", mac)
        combined = linux | mac
        self.assertNotIn("bin/generate_showcase", combined)
        self.assertFalse(any("/.build/" in rel or rel.startswith(".build/") for rel in combined))
        self.assertFalse(
            any(rel.startswith("benchmark/results/") and rel != "benchmark/results/.gitkeep" for rel in combined)
        )

    def test_auto_install_cli_enable_disable_status(self) -> None:
        self.assertEqual(updater.main(["auto-install", "enable", "--quiet"]), 0)
        self.assertTrue(updater.load_config().auto_install)
        self.assertTrue(updater.load_state().auto_install)

        self.assertEqual(updater.main(["auto-install", "disable", "--quiet"]), 0)
        self.assertFalse(updater.load_config().auto_install)
        self.assertFalse(updater.load_state().auto_install)

        self.assertEqual(updater.main(["auto-install", "status", "--quiet"]), 0)

    def test_auto_flag_skips_when_disabled(self) -> None:
        updater.main(["auto-install", "disable", "--quiet"])
        with patch.object(updater, "check_for_updates") as mock_check:
            self.assertEqual(updater.main(["--auto", "--quiet"]), 0)
            mock_check.assert_not_called()

    def test_auto_flag_performs_update_when_enabled(self) -> None:
        updater.main(["auto-install", "enable", "--quiet"])
        fake_state = updater.UpdateState(
            update_available=True,
            artifact_available=True,
            current_version="1.8.0",
        )
        with patch.object(updater, "check_for_updates", return_value=fake_state) as mock_check:
            with patch.object(updater, "perform_update", return_value=fake_state) as mock_perform:
                self.assertEqual(updater.main(["--auto", "--quiet"]), 0)
                mock_check.assert_called_once()
                mock_perform.assert_called_once()

    def test_codex_managed_files_diff_detects_changes(self) -> None:
        skill_live = self.codex_home / "skills" / "flow-pilot" / "SKILL.md"
        skill_live.parent.mkdir(parents=True, exist_ok=True)
        skill_live.write_text("live skill content", encoding="utf-8")
        backup = updater._snapshot("1.7.0")

        differs, names = updater._codex_managed_files_diff(backup)
        self.assertFalse(differs)
        self.assertEqual(names, [])

        skill_live.write_text("updated skill content", encoding="utf-8")
        differs, names = updater._codex_managed_files_diff(backup)
        self.assertTrue(differs)
        self.assertIn("flow-pilot/SKILL.md", names)

    def test_resolve_codex_restart_logic(self) -> None:
        skill_live = self.codex_home / "skills" / "flow-pilot" / "SKILL.md"
        skill_live.parent.mkdir(parents=True, exist_ok=True)
        skill_live.write_text("live", encoding="utf-8")
        backup = updater._snapshot("1.7.0")

        # 1. Manifest explicitly says False -> False
        req, pids, reason = updater._resolve_codex_restart_requirement(backup, {"restart_required": False})
        self.assertFalse(req)
        self.assertEqual(pids, [])

        # 2. No file changes -> False
        req, pids, reason = updater._resolve_codex_restart_requirement(backup, {"restart_required": True})
        self.assertFalse(req)
        self.assertEqual(pids, [])

        # 3. File changed but no running processes -> False
        skill_live.write_text("changed", encoding="utf-8")
        with patch.object(updater, "_find_running_codex_pids", return_value=[]):
            req, pids, reason = updater._resolve_codex_restart_requirement(backup, {"restart_required": True})
            self.assertFalse(req)
            self.assertEqual(pids, [])
            self.assertIsNone(reason)

        # 4. File changed AND running processes found -> True with PIDs and reason
        with patch.object(updater, "_find_running_codex_pids", return_value=[4242, 4243]):
            req, pids, reason = updater._resolve_codex_restart_requirement(backup, {"restart_required": True})
            self.assertTrue(req)
            self.assertEqual(pids, [4242, 4243])
            self.assertIn("flow-pilot/SKILL.md", reason or "")

    def test_auto_ack_clears_when_tracked_pids_terminate(self) -> None:
        state = updater.load_state()
        state.restart_required = True
        state.pending_codex_pids = [999998, 999999]
        state.restart_reason = "Changed: SKILL.md"
        updater.save_state(state)

        with patch.object(updater, "_pid_is_alive", return_value=False):
            loaded = updater.load_state()
            self.assertFalse(loaded.restart_required)
            self.assertEqual(loaded.pending_codex_pids, [])
            self.assertIsNone(loaded.restart_reason)

    def test_auto_ack_keeps_alive_when_pid_still_running(self) -> None:
        state = updater.load_state()
        state.restart_required = True
        state.pending_codex_pids = [12345]
        state.restart_reason = "Changed: SKILL.md"
        updater.save_state(state)

        with patch.object(updater, "_pid_is_alive", return_value=True):
            loaded = updater.load_state()
            self.assertTrue(loaded.restart_required)
            self.assertEqual(loaded.pending_codex_pids, [12345])

    def test_telemetry_auto_ack_on_hook(self) -> None:
        SPEC_TEL = importlib.util.spec_from_file_location("codex_flow_telemetry", ROOT / "scripts" / "telemetry.py")
        assert SPEC_TEL and SPEC_TEL.loader
        tel = importlib.util.module_from_spec(SPEC_TEL)
        SPEC_TEL.loader.exec_module(tel)

        state = updater.load_state()
        state.restart_required = True
        my_pid = os.getpid()
        state.pending_codex_pids = [my_pid]
        updater.save_state(state)

        # 1. Stale caller PID (in pending_codex_pids) does NOT clear
        with patch("os.getppid", return_value=my_pid):
            tel._check_auto_ack_restart_on_hook()
            loaded = updater.load_state()
            self.assertTrue(loaded.restart_required)

        # 2. Fresh caller PID (not in pending_codex_pids) auto-clears
        with patch("os.getppid", return_value=my_pid + 99999):
            tel._check_auto_ack_restart_on_hook()
            loaded = updater.load_state()
            self.assertFalse(loaded.restart_required)
            self.assertEqual(loaded.pending_codex_pids, [])


if __name__ == "__main__":
    unittest.main()
