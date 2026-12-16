import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_autoresume.codexenv import LatestTurn
from codex_autoresume.config import DEFAULTS
from codex_autoresume.control import ControlApi
from codex_autoresume.daemon import Daemon
from codex_autoresume.reserve import wait_for_release
from codex_autoresume.state import WatcherState, load_state, save_state


class ActivityGuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = copy.deepcopy(DEFAULTS)
        cfg["general"].update(state_dir=tmp.name, codex_bin=sys.executable)
        self.d = Daemon(cfg)
        self.d.state = WatcherState(state_path=self.d.state_path)
        self.d._activity_since = 100000
        self.api = ControlApi(self.d)
        self.turn = LatestTurn("thread", "first", "inProgress", started_at=99999)

    def scan(self, now=100001):
        self.d._update_activity({"thread": self.turn}, {"thread"}, {"thread"}, now)
        return self.d.state.threads.get("thread")

    def test_arms_running_once_per_turn(self):
        t = self.scan()
        self.assertTrue(t.manual and t.tracked and t.guard_weekly)
        self.api.set_thread("thread", {"guard": False})
        self.assertFalse(self.scan().tracked)
        self.turn.turn_id = "next"
        self.assertTrue(self.scan().guard_weekly and t.tracked)

    def test_skips_history_and_catches_short_tasks(self):
        self.turn.status = "completed"
        self.assertIsNone(self.scan())
        self.turn.started_at = 100002
        self.turn.completed_at = 100005
        self.assertTrue(self.scan(100030).guard_weekly)

    def test_not_limited_by_recent_list_and_ignores_ineligible_threads(self):
        latest = {str(i): LatestTurn(str(i), "turn", "inProgress", started_at=100000)
                  for i in range(32)}
        self.d._update_activity(latest, set(latest), set(latest) - {"0"}, 100001)
        self.assertEqual(len(self.d.state.threads), 31)
        self.assertNotIn("0", self.d.state.threads)

    def test_weekly_hold_outlives_idle_timeout_then_expires_normally(self):
        t = self.scan()
        t.reserve_until = 500000
        self.scan(300000)
        self.assertTrue(t.tracked and t.guard_weekly)
        self.assertEqual(t.reserve_until, 500000)
        t.reserve_until = None
        self.turn.status = "completed"
        self.scan(400000)
        self.assertTrue(t.idle_closed)

    def test_failed_quota_turn_stays_armed_until_excluded(self):
        t = self.scan()
        self.turn.status = "failed"
        t.last_kind, t.last_turn_id = "usage_weekly", "first"
        t.reserve_until = 500000
        self.assertTrue(self.scan(300000).tracked)
        self.api.set_thread("thread", {"excluded": True})
        self.assertFalse(self.scan(400000).tracked)

    def test_exact_idle_boundary_and_new_turn(self):
        t = self.scan()
        t.reserve_until = 500000
        self.turn.last_item_ms = 110000000
        self.turn.status = "completed"
        self.assertTrue(self.scan(110000 + 86400).tracked)
        self.scan(110000 + 86401)
        self.assertTrue(t.idle_closed)
        self.assertFalse(t.tracked or t.manual or t.guard_weekly or t.reserve_until)
        self.d._maybe_track(t, Mock(kind="goal_limited"))
        self.assertFalse(t.tracked)
        self.turn = LatestTurn("thread", "new", "inProgress", started_at=200000)
        self.assertTrue(self.scan(200001).guard_weekly and t.tracked)

    def test_exclusion_persists_and_blocks_guard_and_goal_rearm(self):
        t = self.scan()
        t.guard_reset_card = True
        self.api.set_thread("thread", {"excluded": True})
        self.d.state = load_state(self.d.state_path)
        result = self.api.set_thread("thread", {"guard": True, "weekly": True})
        self.assertTrue(result["excluded"])
        self.assertFalse(result["guard"] or result["weekly"] or result["reset_card"])
        self.turn.turn_id = "second"
        t = self.scan()
        self.d._maybe_track(t, Mock(kind="goal_limited"))
        self.assertFalse(t.tracked or t.guard_weekly)
        self.api.set_thread("thread", {"excluded": False})
        self.assertTrue(self.scan().guard_weekly and t.tracked)

    def test_exclusion_does_not_release_a_parked_hook_into_more_work(self):
        self.scan().reserve_until = 500000
        save_state(self.d.state)
        with patch("codex_autoresume.reserve.time.sleep",
                   side_effect=lambda _: self.api.set_thread("thread", {"excluded": True})):
            result = wait_for_release(Path(self.d.state_path), "thread")
        self.assertFalse(result["continue"])
