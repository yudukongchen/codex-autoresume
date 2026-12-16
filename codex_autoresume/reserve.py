"""Cooperative quota stop. Only the daemon queries the account.

The synchronous PostToolUse hook holds the existing turn, so releasing
it does not require a second writer or a synthetic continuation prompt.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from pathlib import Path

from .codexenv import CodexEnvError, CodexState
from .config import (ConfigError, load_config, resolve_codex_home,
                     resolve_state_dir, thread_config)
from .ratelimits import QuotaSnapshot
from .state import WatcherState

log = logging.getLogger("codex-autoresume")


def update_holds(state: WatcherState, cfg: dict, snapshot: QuotaSnapshot | None,
                 now: float) -> bool:
    g = cfg["general"]
    floor = g["reserve_percent"]
    enabled = (floor and g["enabled"] and not g["dry_run"]
               and cfg["limits_probe"]["use_app_server"])
    low = []
    recovered = False
    if snapshot and now - snapshot.fetched_at <= max(
            90, cfg["limits_probe"]["poll_sec"] * 2):
        windows = (snapshot.primary, snapshot.secondary)
        low = [w for w in windows if w.used_percent is not None
               and w.used_percent >= 100 - floor]
        recovered = (not low and snapshot.ordinary_usage_allowed is not False
                     and all(w.used_percent is not None and w.used_percent >= 0
                             for w in windows))

    changed = False
    for tid, t in list(state.threads.items()):
        old = t.reserve_until
        if not (enabled and t.manual and t.tracked and not t.excluded
                and thread_config(cfg, tid)["enabled"] is not False):
            t.reserve_until = None
        elif low:
            t.reserve_until = max(old or 0, *(w.resets_at or 0 for w in low))
            t.reserve_sample_at = max(t.reserve_sample_at, snapshot.fetched_at)
        elif (old is not None and recovered
              and snapshot.fetched_at > t.reserve_sample_at
              and (now < old or snapshot.fetched_at >= old)):
            # A refill can precede the advertised deadline. Once the deadline
            # passes, require a post-boundary sample even on a cached poll.
            t.reserve_until = None
        if t.reserve_until is None:
            t.reserve_sample_at = 0.0
        if t.reserve_until != old:
            changed = True
            log.info("quota reserve %s: %s", tid[:8],
                     "released" if t.reserve_until is None else "held")
    return changed


def wait_for_release(path: Path, tid: str, codex_home: str = "") -> dict:
    deadline = time.monotonic() + 691200  # eight days, below the hook timeout
    waiting = False
    while time.monotonic() < deadline:
        try:
            state = json.loads(path.read_bytes())
            threads = state.get("threads", {})
            if (not waiting and tid not in threads and codex_home
                    and any(t.get("reserve_until") is not None for t in threads.values())):
                aliases = CodexState(codex_home).rollout_alias_map()
                tid = aliases.get(tid.lower(), tid)
            thread = threads.get(tid, {})
            if waiting and (thread.get("idle_closed") or thread.get("excluded")):
                return {"continue": False, "stopReason": "Guard expired or excluded"}
            if not (thread.get("manual") and thread.get("tracked")
                    and thread.get("reserve_until") is not None):
                return {}
            waiting = True
        except (OSError, ValueError, CodexEnvError, sqlite3.Error):
            # No daemon installed yet? Leave ordinary conversations alone.
            # Once parked, never interpret a read failure as a reset.
            if not waiting:
                return {}
        time.sleep(5)
    return {"continue": False, "stopReason": "Quota recovery unconfirmed after 8 days"}


def main() -> None:
    try:
        event = json.load(getattr(sys.stdin, "buffer", sys.stdin))
        tid = event.get("session_id")
        if event.get("hook_event_name") != "PostToolUse" or not tid:
            return
        cfg = load_config()
        path = Path(resolve_state_dir(cfg)) / "state.json"
        print(json.dumps(wait_for_release(path, tid, resolve_codex_home(cfg))))
    except (ConfigError, OSError, ValueError):
        # Never echo tool arguments or results into logs or model context.
        return
