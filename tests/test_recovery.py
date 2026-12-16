import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_autoresume import daemon, installer, ratelimits, state
from codex_autoresume.config import DEFAULTS


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["general"].update(state_dir=tmp.name, codex_bin=sys.executable)
        self.d = daemon.Daemon(self.cfg)
        self.d.state = state.WatcherState(state_path=self.d.state_path)

    def test_task_retries_are_bounded(self):
        for script in (installer._CREATE_TASK_PS, installer._TASK_LIMIT_PS):
            self.assertIn("-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)", script)
            self.assertIn("-MultipleInstances IgnoreNew", script)

    def test_lock_age_cannot_evict_a_live_daemon(self):
        lock = state.InstanceLock(self.d.lock_path)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        os.utime(self.d.lock_path, (0, 0))
        self.assertFalse(state.InstanceLock(self.d.lock_path).acquire())

    def test_sharing_violation_retries_and_persists(self):
        replace = os.replace
        def busy_once(src, dst):
            if op.call_count == 1:
                raise PermissionError()
            replace(src, dst)
        with patch.object(state.os, "replace", side_effect=busy_once) as op:
            self.d.state.paused = True
            state.save_state(self.d.state)
        self.assertEqual(op.call_count, 2)
        self.assertTrue(state.load_state(self.d.state_path).paused)

    def test_fatal_exit_logged_without_payload(self):
        with patch.object(daemon, "load_config", return_value=self.cfg), \
                patch.object(daemon.Daemon, "run", side_effect=PermissionError("private detail")):
            self.assertEqual(daemon.main_daemon(), 1)
        log = Path(self.d.log_path).read_text(encoding="utf-8")
        self.assertIn("FATAL exit=1 PermissionError", log)
        self.assertIn("daemon.py:", log)
        self.assertNotIn("private detail", log)

    def test_invalid_state_exits_nonzero_without_overwriting_user_data(self):
        path = Path(self.d.state_path)
        content = b'{"incomplete":'
        path.write_bytes(content)
        result = subprocess.run(
            [sys.executable, "-m", "codex_autoresume", "daemon", "--once",
             "--state-dir", str(self.root)], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(path.read_bytes(), content)
        self.assertFalse(Path(self.d.lock_path).exists())
        self.assertIn("FATAL exit=1 StateError", Path(self.d.log_path).read_text(
            encoding="utf-8"))

    def test_live_health_endpoint_and_cli(self):
        from codex_autoresume.control import ControlApi
        api = ControlApi(self.d)
        api.start("127.0.0.1", 0)
        self.addCleanup(api.stop)
        cfg = self.root / "config.toml"
        cfg.write_text("[control_api]\nport = %d\n" % api.httpd.server_port)
        self.d._cycle_error = ""
        for paused, status, code in [(False, "degraded", 1), (True, "paused", 0)]:
            self.d.state.paused = paused
            result = subprocess.run(
                [sys.executable, "-m", "codex_autoresume", "health", "-c", str(cfg)],
                capture_output=True, timeout=10)
            self.assertEqual(result.returncode, code)
            self.assertEqual(json.loads(result.stdout)["status"], status)

    def test_health_detects_stall_and_respects_pause(self):
        self.d._cycle_error = ""
        self.assertIn("quota_unavailable", self.d.health()["issues"])
        self.d.state.paused = True
        self.assertEqual(self.d.health()["status"], "paused")
        self.d._heartbeat -= 600
        self.assertIn("watch_loop_stalled", self.d.health()["issues"])

    def test_cli_can_reappear_after_startup(self):
        with patch.object(daemon, "find_codex_bin",
                          side_effect=[daemon.CodexEnvError(), sys.executable]):
            d = daemon.Daemon(self.cfg)
            self.assertIn("codex_missing", d.health()["issues"])
            d._refresh_codex_bin()
            self.assertNotIn("codex_missing", d.health()["issues"])

    def test_no_cached_quota_on_disconnect_then_recovery(self):
        d = self.d
        d._cycle_error = ""
        d._snapshot = ratelimits.QuotaSnapshot()
        d._snapshot_at = time.monotonic()
        fresh = ratelimits.QuotaSnapshot(True, ratelimits.Window(7), ratelimits.Window(10))
        with patch.object(ratelimits, "fetch_quota_http",
                          side_effect=[ratelimits.RateLimitError(), fresh]), \
                patch.object(ratelimits, "fetch_quota_snapshot", side_effect=OSError()):
            self.assertIsNone(d._quota_snapshot(force=True))
            self.assertEqual(d.health()["status"], "degraded")
            self.assertIs(d._quota_snapshot(), fresh)
            self.assertEqual(d.health()["status"], "ok")

    def test_silent_rpc_child_is_terminated(self):
        child = Mock()
        closed = threading.Event()
        child.kill.side_effect = closed.set
        child.stdout.readline.side_effect = lambda: closed.wait(2) and ""
        client = ratelimits.AppServerClient("unused")
        with patch.object(client, "_ensure_proc", return_value=child):
            with self.assertRaises(ratelimits.RateLimitError):
                client._rpc("initialize", timeout=0.1)
        child.kill.assert_called_once()
