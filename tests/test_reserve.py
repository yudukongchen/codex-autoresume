import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_autoresume import config, reserve
from codex_autoresume.ratelimits import QuotaSnapshot, Window
from codex_autoresume.state import WatcherState, load_state, save_state


class ReserveTest(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.state = WatcherState()
        self.t = self.state.thread("guarded")
        self.t.manual = self.t.tracked = True
        self.state.thread("other").tracked = True

    def sample(self, primary, weekly, now=100, allowed=True, fetched=None):
        snapshot = QuotaSnapshot(
            primary=Window(primary, 200), secondary=Window(weekly, 500),
            ordinary_usage_allowed=allowed, fetched_at=fetched or now)
        reserve.update_holds(self.state, self.cfg, snapshot, now)
        self.assertIsNone(self.state.thread("other").reserve_until)
        return self.state.thread("guarded").reserve_until

    def test_threshold_and_later_deadline(self):
        self.assertIsNone(self.sample(97, 97))
        self.assertEqual(self.sample(98, 10), 200)
        self.assertEqual(self.sample(99, 98), 500)
        self.assertEqual(self.sample(0, 98, 201), 500)
        self.assertEqual(self.sample(0, 98, 499), 500)
        self.assertIsNone(self.sample(0, 0, 500))

    def test_early_refill_requires_new_valid_readings_for_both_windows(self):
        self.assertEqual(self.sample(98, 10), 200)
        self.assertEqual(self.sample(0, 10, 120, fetched=99), 200)
        self.assertIsNone(self.sample(0, 10, 121))
        self.assertEqual(self.sample(98, 10, 122), 200)
        self.assertEqual(self.sample(0, None, 125), 200)
        self.assertEqual(self.sample(0, 10, 130, allowed=False), 200)
        self.assertEqual(self.sample(0, 98, 140), 500)
        self.assertEqual(self.sample(0, 0, 150, fetched=140), 500)
        self.assertIsNone(self.sample(97, 97, 160))

    def test_weekly_requires_fresh_confirmation(self):
        self.assertEqual(self.sample(3, 98), 500)
        reserve.update_holds(self.state, self.cfg, None, 501)
        self.assertEqual(self.t.reserve_until, 500)
        self.assertEqual(self.sample(3, 2, 510, fetched=499), 500)
        self.assertEqual(self.sample(None, 2, 510), 500)
        self.assertEqual(self.sample(3, 2, 510, allowed=False), 500)
        self.assertIsNone(self.sample(3, 2, 510))

    def test_disabled_and_dry_run(self):
        for key, value in (("enabled", False), ("dry_run", True),
                           ("reserve_percent", 0)):
            self.cfg = copy.deepcopy(config.DEFAULTS)
            self.cfg["general"][key] = value
            self.assertIsNone(self.sample(99, 99))

    def test_config(self):
        for bad in (-1, 100, True, 1.5, "2"):
            self.cfg["general"]["reserve_percent"] = bad
            with self.assertRaises(config.ConfigError):
                config._validate(self.cfg)

    def test_daemon_defers_stopped_turn_until_quota_recovers(self):
        from codex_autoresume.daemon import Daemon

        with tempfile.TemporaryDirectory() as root, \
                patch("codex_autoresume.daemon.CodexState") as db, \
                patch("codex_autoresume.daemon.find_codex_bin", return_value=__file__), \
                patch("codex_autoresume.daemon.detect", return_value=[]):
            self.cfg["general"]["state_dir"] = root
            d = Daemon(self.cfg)
            d.state = self.state
            d.state.state_path = str(Path(root) / "state.json")
            for name in ("update_info", "_refresh_codex_bin", "_bump_watermark",
                         "model_catalog", "announcement", "_log_announcement",
                         "_launch_continue"):
                setattr(d, name, Mock())
            db.return_value.busy_threads.return_value = set()
            db.return_value.latest_turns.return_value = {}
            db.return_value.stopped_turns.return_value = [
                Mock(thread_id="guarded", turn_id="stopped", stopped_at=None)]
            # Distinct polls, even on systems with coarse time.time() resolution.
            fetched = reserve.time.time()
            d._quota_snapshot = Mock(side_effect=[
                QuotaSnapshot(True, Window(98, 1), Window(25), fetched_at=fetched - 30),
                QuotaSnapshot(True, Window(0), Window(25), fetched_at=fetched)])
            d.tick()
            d._launch_continue.assert_not_called()
            self.assertEqual(self.t.phase_reason, "reserve")
            d.tick()
            d._launch_continue.assert_called_once()

    def test_hook_waits_across_restart_then_releases_same_turn(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            self.state.state_path = str(path)
            self.sample(98, 98)
            save_state(self.state)
            self.state = load_state(str(path))
            self.assertEqual(reserve.wait_for_release(path, "other"), {})
            samples = iter([(2, 98, 120), (2, 0, 150)])

            def tick(_):
                self.sample(*next(samples))
                save_state(self.state)

            event = {"hook_event_name": "PostToolUse", "session_id": "guarded"}
            with patch.dict(os.environ, CODEX_AUTORESUME_HOME=root), \
                    patch("sys.stdin", io.StringIO(json.dumps(event))), \
                    patch("sys.stdout", new_callable=io.StringIO) as output, \
                    patch.object(reserve.time, "sleep", side_effect=tick) as sleep:
                reserve.main()
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(json.loads(output.getvalue()), {})
