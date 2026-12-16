"""The watcher daemon: detect -> plan -> (wait) -> resume -> record."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from . import __version__, updater
from .codexenv import CodexEnvError, CodexState, find_codex_bin
from .config import (ConfigError, default_state_dir, load_config, resolve_codex_home,
                     resolve_state_dir, thread_config)
from .detect import detect
from .planner import (RETRY_BACKOFF_CAP_SEC, plan_for_thread,
                      pick_fallback_model, merge_settings)
from .ratelimits import AppServerClient, QuotaSnapshot, RateLimitError
from .reserve import update_holds
from .resume import (ResumeOutcome, build_exec_resume_command,
                     build_probe_command, build_queue_command,
                     classify_output, run_command)
from .state import (GUARD_LOCK, InstanceLock, WatcherState, arm_thread, disarm_thread,
                    load_state, save_state)

log = logging.getLogger("codex-autoresume")


def _post_age_hours(iso: str) -> float:
    """Age of a tracker post (ISO UTC) in hours; unknown age -> large."""
    try:
        from datetime import datetime as _dt, timezone as _tz
        return (datetime.now(_tz.utc)
                - _dt.fromisoformat(iso.replace("Z", "+00:00"))
                ).total_seconds() / 3600.0
    except Exception:
        return 1e9


def _now() -> datetime:
    return datetime.now().astimezone()


# The window boundary is not a whole minute ("try again at 15:37" can mean
# 15:37:xx). Hold interruption evidence one minute past the parsed time so
# a resume can never land on the wrong side of the reset and append another
# limit message to the conversation.
LIMIT_GRACE = timedelta(seconds=60)

# how many times one interrupted turn may be retried before the guard leaves
# it alone; a NEW interrupted turn (different turn id) resets the counter
CONTINUE_MAX_FAILS = 3


def _today(now: datetime | None = None) -> str:
    return (now or _now()).strftime("%Y-%m-%d")


def _is_spawn_error(e: BaseException) -> bool:
    """True when the codex app-server child could not be started at all."""
    return (isinstance(e, FileNotFoundError)
            or (isinstance(e, OSError)
                and (getattr(e, "winerror", None) in (2, 3)
                     or getattr(e, "errno", None) == 2)))


def _spawn_error_tail(text: str) -> bool:
    return ("WinError 2" in text or "WinError 3" in text
            or "FileNotFoundError" in text)


def _trace(exc: Exception) -> str:
    frames = " -> ".join(
        f"{os.path.basename(frame.f_code.co_filename)}:{line}:{frame.f_code.co_name}"
        for frame, line in traceback.walk_tb(exc.__traceback__))
    return f"{type(exc).__name__} errno={getattr(exc, 'errno', None)} {frames}"


class Daemon:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        try:
            self.codex_bin = find_codex_bin(cfg["general"]["codex_bin"])
        except CodexEnvError:
            self.codex_bin = ""  # an app upgrade can temporarily remove the CLI
        self._activity_since = time.time()
        self._heartbeat = time.monotonic()
        self._cycle_error = "starting"
        self._quota_failed = False
        self.codex_home = resolve_codex_home(cfg)
        self.state_dir = resolve_state_dir(cfg)
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.lock_path = os.path.join(self.state_dir, "daemon.lock")
        self.log_path = os.path.join(self.state_dir, "daemon.log")
        self.state: WatcherState | None = None
        self.apiserver: AppServerClient | None = None
        self._snapshot: QuotaSnapshot | None = None
        self._snapshot_at: float = 0.0
        self._snapshot_wall: str | None = None
        self._models: list[dict] | None = None
        self._models_at: float = 0.0
        self._usage_samples: list[tuple] = []
        self._identity_switch_at: datetime | None = None
        self._seen_credit_ids: set[str] = set()
        self._notified_credits = False
        self._announcement: dict | None = None
        self._announcement_at: float = 0.0
        self._update: dict | None = None
        self._update_at: float = 0.0
        self._update_fails: int = 0
        self._update_last = updater.read_last(self.state_dir)
        self._update_started = False
        self._exit_after: float | None = None
        self._wake = threading.Event()
        self._last_spawn_fallback: float = 0.0
        self._state_mtime: float = 0.0
        self._resume_pool = ThreadPoolExecutor(
            max_workers=cfg["general"]["max_concurrent_resumes"],
            thread_name_prefix="resume")
        self._inflight: dict[str, float] = {}   # thread_id -> start ts
        self._inflight_lock = threading.Lock()

    # ------------------------------------------------------------ lifecycle

    def setup_logging(self, verbose: bool = False) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        fmt = "%(asctime)s %(levelname)s %(message)s"
        handlers: list[logging.Handler] = [
            logging.FileHandler(self.log_path, encoding="utf-8")]
        if verbose:
            handlers.append(logging.StreamHandler())
        logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                            format=fmt, handlers=handlers, force=True)

    def _repair_runner_limit(self) -> None:
        """Undo the Windows logon task's default 72h cap (canonical only)."""
        try:
            from .installer import repair_runner_limit_detail
            state, detail = repair_runner_limit_detail(self.state_dir)
            detail = " ".join((detail or "").split())[:300]
            if state is True:
                if detail:
                    log.info("cleared the Windows logon task's execution "
                             "cap (%s)", detail)
                else:
                    log.info("Windows logon task execution cap is unlimited")
            elif state is False:
                log.warning("could not clear the Windows logon task's 72h "
                            "execution cap (%s); Task Scheduler will stop "
                            "this daemon after 72h — run `codex-autoresume "
                            "install` from an elevated terminal", detail)
            else:
                log.debug("no Windows logon task to repair (%s)", detail)
        except Exception:
            log.debug("runner execution cap check failed", exc_info=True)

    def run(self, once: bool = False) -> int:
        self.setup_logging()
        lock = InstanceLock(self.lock_path)
        if not lock.acquire():
            log.error("another daemon instance holds %s", self.lock_path)
            return 3
        log.info("codex-autoresume %s starting (codex=%s home=%s)",
                 __version__, self.codex_bin, self.codex_home)
        control = None
        try:
            self.state = load_state(self.state_path)
            self._prune_event_log()
            self._seed_event_log()
            self._sync_external_edits(force=True)
            self._repair_spawn_failure_budget()
            self._repair_resume_budget()
            # warm the panel snapshot before the HTTP server starts and keep
            # it refreshed off the request path
            self._refresh_codex_view_once()
            threading.Thread(target=self._refresh_codex_view_loop,
                             name="cxr-codex-view", daemon=True).start()
            if self.cfg["control_api"]["enabled"]:
                from .control import ControlApi
                control = ControlApi(self)
                try:
                    control.start(self.cfg["control_api"]["host"],
                                  int(self.cfg["control_api"]["port"]))
                    log.info("control api on http://%s:%d/ (panel ready)",
                             self.cfg["control_api"]["host"],
                             self.cfg["control_api"]["port"])
                except OSError:
                    control = None
                    if not once:
                        raise  # let the runner retry a failed listener
                    log.warning("control api unavailable during single tick")
            if os.name == "nt" and not once:
                threading.Thread(target=self._repair_runner_limit,
                                 name="cxr-runner-limit",
                                 daemon=True).start()
            seed_pending = not self.state.seen_sources
            while True:
                if self._update_started:
                    # the panel got its response; exit so the detached
                    # helper can replace the code and start a new daemon
                    remain = (self._exit_after or 0.0) - time.monotonic()
                    if remain > 0:
                        self._wake.wait(remain)
                    break
                try:
                    if seed_pending:
                        # Retry the first scan after a database replacement.
                        # Never start detection against unseeded history.
                        from .detect import seed_seen
                        st = self.state
                        st.seen_sources, st.turns_watermark = seed_seen(
                            CodexState(self.codex_home), st.seen_sources,
                            st.turns_watermark, up_to=st.turns_watermark or None)
                        seed_pending = False
                    self.tick()
                except Exception as exc:
                    reason = type(exc).__name__
                    if self._cycle_error != reason:
                        log.warning("watch cycle failed; retrying: %s", _trace(exc))
                    self._cycle_error = reason
                else:
                    if self._cycle_error not in ("", "starting"):
                        log.info("watch cycle recovered after %s", self._cycle_error)
                    self._cycle_error = ""
                save_state(self.state)
                self._heartbeat = time.monotonic()
                if once:
                    return 1 if self._cycle_error else 0
                self._wake.wait(self._sleep_seconds())
                self._wake.clear()
        except KeyboardInterrupt:
            log.info("interrupted; shutting down")
        finally:
            if self.state is not None:
                try:
                    save_state(self.state)
                except Exception as exc:
                    log.error("final state save failed: %s", _trace(exc))
            if control:
                control.stop()
            lock.release()
            self._resume_pool.shutdown(wait=False)
        return 0

    def health(self) -> dict:
        """A responsive HTTP listener alone does not prove the loop is alive."""
        now = time.monotonic()
        if not hasattr(self, "_heartbeat"):
            return {"version": __version__, "status": "degraded", "issues": ["starting"]}
        age = max(0, int(now - self._heartbeat))
        quota_age = int(now - self._snapshot_at) if self._snapshot else None
        general = self.cfg["general"]
        probe = self.cfg["limits_probe"]
        issues = []
        if age > max(180, general["poll_interval_sec"] * 3):
            issues.append("watch_loop_stalled")
        if self._cycle_error:
            issues.append(self._cycle_error)
        paused = bool(self.state and self.state.paused)
        if not paused:
            if not self.codex_bin or not os.path.isfile(self.codex_bin):
                issues.append("codex_missing")
            if probe["use_app_server"] and (
                    self._quota_failed or quota_age is None or
                    quota_age > max(120, probe["poll_sec"] * 2 + general["poll_interval_sec"])):
                issues.append("quota_unavailable")
        status = "degraded" if issues else ("paused" if paused else "ok")
        return {"version": __version__, "status": status, "issues": issues,
                "heartbeat_age_sec": age, "quota_age_sec": quota_age}

    def _sleep_seconds(self) -> float:
        interval = float(self.cfg["general"]["poll_interval_sec"])
        interval = min(interval, max(5.0, self._snapshot_interval()))
        now = _now()
        for t in self.state.threads.values():
            if t.next_wake_iso:
                try:
                    wake = datetime.fromisoformat(t.next_wake_iso)
                except ValueError:
                    continue
                if now < wake:
                    interval = min(interval, max(5.0, (wake - now).total_seconds() + 2))
        return interval

    def _refresh_codex_bin(self) -> None:
        """Re-resolve codex when an app update removed its bin/<hash> path."""
        if os.path.isfile(self.codex_bin):
            return
        try:
            found = find_codex_bin(self.cfg["general"]["codex_bin"])
        except CodexEnvError:
            return
        if found != self.codex_bin:
            log.info("codex binary moved: %s -> %s", self.codex_bin, found)
            self.codex_bin = found
            self._models = None
            self._snapshot_at = 0.0
            self._last_spawn_fallback = 0.0

    def _refresh_codex_view_once(self) -> None:
        """Read the Codex view off the HTTP path; keep the last good one.

        The panel polls every 5s. Reading threads/goals/busy took ~1s on
        this host and could block for seconds while the Codex app held a
        database lock, which is what produced the intermittent >1s status
        responses and the short full-timeout windows. The HTTP handler must
        never touch the database: a background thread refreshes here.
        """
        from .codexenv import CodexState
        try:
            codex = CodexState(self.codex_home)
            view = {"threads": codex.list_threads(limit=25),
                    "goals": {g["thread_id"]: g for g in codex.goals()},
                    "busy": codex.busy_threads()}
        except Exception:
            return                     # keep serving the previous snapshot
        self._codex_view = (time.monotonic(), view)

    def _refresh_codex_view_loop(self) -> None:
        while True:
            self._refresh_codex_view_once()
            time.sleep(5.0)

    def codex_view(self) -> dict:
        """Panel snapshot; never queries the database on the caller's thread."""
        cache = getattr(self, "_codex_view", None)
        if cache is None:
            # startup/tests: one read so the first response is useful;
            # production warms this before the HTTP server starts
            self._refresh_codex_view_once()
            cache = getattr(self, "_codex_view", None)
        if cache is None:
            return {"threads": [], "goals": {}, "busy": set()}
        return cache[1]

    def _repair_spawn_failure_budget(self) -> None:
        """Undo resume budgets burned by app-server spawn errors.

        Older versions counted a missing codex executable as a thread
        failure; six of those parked the conversation for good.
        """
        repaired = False
        for tid, t in self.state.threads.items():
            counters = []
            if t.last_error == "goal_continue" and t.fail_streak > 0:
                counters.append(("fail_streak", "goal_continue_error",
                                 t.fail_streak))
            if t.last_error == "continue_error" and t.continue_fails > 0:
                counters.append(("continue_fails", "continue_error",
                                 t.continue_fails))
            for attr, kind, count in counters:
                fails = [h for h in t.history if h.get("kind") == kind][-count:]
                if len(fails) < count:
                    continue
                if not all(h.get("spawn_error")
                           or _spawn_error_tail(str(h.get("error_tail") or ""))
                           for h in fails):
                    continue
                setattr(t, attr, 0)
                t.next_wake_iso = None
                repaired = True
                log.info("reset %s on %s: past failures were spawn errors",
                         attr, tid[:8])
        if repaired:
            save_state(self.state)

    def _refund_resume_budget(self, t) -> None:
        """An attempt blocked by the app is not a resume: refund its charge."""
        if t.resume_count_today > 0:
            t.resume_count_today -= 1
        if t.total_resumes > 0:
            t.total_resumes -= 1
        st = self.state
        if (st.global_resume_day == _today()
                and st.global_resume_count_today > 0):
            st.global_resume_count_today -= 1

    def _repair_resume_budget(self) -> None:
        """Refund budgets burned by app-held attempts before 0.4.12.

        Older builds charged every writer-busy/UIA attempt to the daily
        resume budget; once the per-thread cap was hit the conversation
        stayed parked until the next day. Only the pathological case is
        repaired: cap reached AND the last outcome is writer_busy.
        """
        st = self.state
        today = _today()
        repaired = False
        for tid, t in st.threads.items():
            if t.resume_count_day != today or t.last_outcome != "writer_busy":
                continue
            cap = self._thread_cap(tid)
            if t.resume_count_today >= cap and t.resume_count_today > 0:
                n = t.resume_count_today
                t.resume_count_today = 0
                if st.global_resume_day == today:
                    st.global_resume_count_today = max(
                        0, st.global_resume_count_today - n)
                t.next_wake_iso = None
                repaired = True
                log.info("%s: refunded %d resume attempts burned while the "
                         "app held the thread", tid[:8], n)
        if repaired:
            save_state(st)

    # ------------------------------------------------------------- one tick

    def tick(self) -> None:
        assert self.state is not None
        # independent of watching: paused daemons (and a broken Codex DB)
        # must still be able to offer an update in the panel
        self.update_info()
        now = _now()
        with GUARD_LOCK:
            self._sync_external_edits()
        self._prune_event_log()
        if self.state.paused:
            log.debug("paused; skipping tick")
            return
        self._refresh_codex_bin()
        if not self.codex_bin or not os.path.isfile(self.codex_bin):
            raise CodexEnvError("waiting for Codex executable")

        codex = CodexState(self.codex_home)
        events = detect(codex, self.state.seen_sources,
                        since_completed_at=self.state.turns_watermark, now=now)
        for e in events:
            self.state.seen_sources.add(e.source)
        self._bump_watermark(codex)
        if events:
            log.info("detected %d new interruption event(s): %s", len(events),
                     [(e.thread_id[:8], e.kind) for e in events])

        goal_statuses = {g["thread_id"]: g.get("status")
                         for g in codex.goals()}
        goal_threads = {tid for tid, status in goal_statuses.items()
                        if status in ("usage_limited", "budget_limited",
                                      "blocked")}
        busy = codex.busy_threads()
        latest = self._latest_turns(codex)
        eligible = codex.conversation_ids()
        with GUARD_LOCK:
            self._update_activity(latest, busy, eligible, now.timestamp(), goal_statuses)

        # Explicitly armed conversations: an interruption recorded before
        # the guard was enabled is seeded as history at cold start, so no
        # event will ever fire for it. Adopt the newest failed turn as the
        # cause (with its own kind, reset time and message) instead of
        # guessing one.
        # only first-hand detections may chime; adopted cold-start history
        # (a failure from before the guard was enabled) must stay silent
        detected_ids = {id(e) for e in events}
        adopted = self._adopt_armed_failures(latest, goal_threads, now)
        if adopted:
            events.extend(adopted)

        # fold new events into thread states FIRST: the interruption's own
        # reset time is first-hand evidence and must be on record even when
        # the snapshot fetch fails. Oldest first: when one tick ingests a
        # backlog, the NEWEST failure must win.
        capacity_threads = {e.thread_id for e in events
                            if e.kind == "server_overloaded"}
        turn_events = sorted(
            (e for e in events if e.source.startswith("turn:")),
            key=lambda e: e.occurred_at.timestamp() if e.occurred_at else 0.0)
        goal_event_list = [e for e in events
                           if not e.source.startswith("turn:")]
        quota_alert = False
        for e in turn_events + goal_event_list:
            t = self.state.thread(e.thread_id)
            if e.source.startswith("turn:"):
                t.last_turn_id = e.source[len("turn:"):]
            if e.kind == "goal_limited" or e.thread_id in goal_threads:
                t.is_goal = True
            if e.kind == "goal_limited" and e.thread_id in capacity_threads:
                # the goal parked in the same tick its turn hit "model at
                # capacity": capacity is the cause, not a quota window, and
                # the transient kind keeps the thread on the retry path
                t.last_kind = "server_overloaded"
            else:
                t.last_kind = e.kind
            if e.kind == "server_overloaded":
                t.overload_streak += 1
            if e.reset_at is not None:
                t.last_reset_at = e.reset_at.isoformat()
            with GUARD_LOCK:
                self._maybe_track(t, e)
            if (id(e) in detected_ids
                    and e.kind in ("usage_primary", "usage_weekly",
                                   "goal_limited")
                    and (t.tracked or t.manual)):
                quota_alert = True
        if quota_alert:
            self._alert_quota_interrupt()

        # a newer turn (completed by the user, or stopped) retires the
        # interruption: injecting a prompt now would append an unwanted
        # turn to work that already moved on
        self._drop_superseded_interruptions(latest)

        # only events that still own their thread may assert a window limit:
        # a backlog of historical failures must not block the whole account
        live_events = []
        for e in events:
            t = self.state.threads.get(e.thread_id)
            if t is None or not t.last_kind:
                continue
            if (e.source.startswith("turn:")
                    and t.last_turn_id != e.source[len("turn:"):]):
                continue
            live_events.append(e)

        # re-derive the window limit from persisted thread evidence (state
        # written before the field existed, or a crash between the two)
        self._restore_limit_evidence()

        # a new quota-limit interruption means the cached snapshot may trail
        # by a minute in the UNSAFE direction (99% while actually empty):
        # one extra fetch per interruption, never per tick
        new_limit_evidence = any(
            e.kind in ("usage_primary", "usage_weekly")
            or (e.kind == "goal_limited" and e.goal_status == "usage_limited")
            for e in live_events)
        raw = self._quota_snapshot(
            force=new_limit_evidence or self._need_snapshot())
        self._reconcile_limit(raw)
        self._note_limit_evidence(live_events, raw)
        snapshot = self._effective_snapshot(raw)
        if update_holds(self.state, self.cfg, snapshot, now.timestamp()):
            # Publish before slow work. The hook reads this atomic state file.
            save_state(self.state)
        if self._quota_failed:
            # Preserve holds, retries and reset credits until a live read succeeds.
            return
        self._maybe_consume_reset_card(snapshot)

        # goal status is current state: a USER-GUARDED goal that is (again)
        # parked by a limit must be re-armed every tick so it keeps being
        # guarded across interruptions. Goals never guarded stay untouched
        # (guarding is opt-in per conversation).
        for gid in goal_threads:
            t = self.state.thread(gid)
            t.is_goal = True
            if t.excluded or t.idle_closed:
                continue
            if t.manual and not t.last_kind:
                t.last_kind = "goal_limited"
                log.info("re-armed user-guarded goal thread %s (status "
                         "parked again)", gid[:8])
            # a parked goal with a success marker ("Continue clicked") is
            # waiting for the quota again — say so, whatever last_kind is
            # (the thread may also be tracked via turn-failure events)
            if ((t.tracked or t.manual) and t.last_outcome in
                    ("goal_continue", "uia_continue")):
                t.last_outcome = ("capacity_wait"
                                  if t.last_kind == "server_overloaded"
                                  else "quota_wait")

        # newest interrupted turns on guarded threads (user pressed Stop, or
        # the app quit mid-turn): continued exactly like the app's Continue
        # button -- never by injecting a prompt
        stopped: dict[str, object] = {}
        try:
            stopped = {s.thread_id: s for s in codex.stopped_turns(
                min_age_sec=float(
                    self.cfg["general"]["stopped_continue_sec"]))}
        except Exception as e:
            log.warning("stopped-turn scan failed: %s", e)

        # re-derive wake times for tracked threads every tick (config may
        # change; snapshot reset times may arrive later)
        jobs = []       # (priority, kind, thread_id, state, decision, info, stopped)
        for thread_id, t in list(self.state.threads.items()):
            if not t.tracked or t.last_kind == "":
                continue
            if thread_id in busy:
                log.debug("%s busy (turn in progress); waiting", thread_id[:8])
                t.next_wake_iso = (now + timedelta(
                    seconds=self.cfg["general"]["poll_interval_sec"])).isoformat()
                continue
            event = self._synthetic_event(thread_id, t, snapshot)
            if event is None:
                continue
            try:
                info = codex.thread(thread_id)
            except CodexEnvError:
                info = None
            tc = self._effective_thread_config(thread_id, t)
            decision = plan_for_thread(
                event, t, self.cfg, tc,
                thread_last_update_ms=(info.updated_at_ms if info else 0),
                busy=thread_id in busy, now=now, snapshot=snapshot,
                today=_today(now))
            t.next_wake_iso = (decision.wake_at.isoformat()
                               if decision.wake_at else None)
            if decision.action == "untrack":
                t.tracked = False
                t.manual = False
                t.reserve_until = None
                t.next_wake_iso = None
                t.phase = "stopped"
                t.phase_reason = "weekly"
                t.phase_at = now.isoformat(timespec="seconds")
                t.phase_turn_id = None
                log.info("stopped guarding %s: %s", thread_id[:8],
                         decision.reason)
                continue
            if decision.action == "due" and t.reserve_until is None:
                # exec resume does NOT inherit the thread's model/effort by
                # itself (it falls back to config defaults); pass the
                # thread's recorded settings through for fidelity
                if decision.mode != "queue" and info is not None:
                    if not decision.model and info.model:
                        decision.model = info.model
                    if not decision.reasoning_effort and info.reasoning_effort:
                        decision.reasoning_effort = info.reasoning_effort
                if decision.kind == "server_overloaded":
                    # the model that just failed at capacity is the one NOT
                    # to retry first: walk the configured fallback chain
                    decision.model = self._capacity_model(
                        thread_id, t, decision.model)
                jobs.append((self._priority_of(thread_id, t, tc), 0,
                             thread_id, t, decision, info, None))

        # stopped-turn candidates: guarded, non-goal threads with no quota
        # interruption already waiting. Only the newest turn counts, so a
        # conversation continued by the user is never touched again. An
        # old stop is a finished conversation, not something to resurrect.
        max_stop_age_h = float(
            self.cfg["general"].get("stopped_continue_max_age_hours", 24) or 0)
        if self._active_limit() is None:
            for tid, s in stopped.items():
                th = self.state.threads.get(tid)
                if (th is None or not th.tracked or th.is_goal
                        or th.reserve_until is not None):
                    continue
                if (max_stop_age_h > 0 and s.stopped_at is not None
                        and now.timestamp() - s.stopped_at
                        > max_stop_age_h * 3600):
                    continue
                if th.last_kind:
                    # a quota/capacity interruption owns this thread; when
                    # it resumes, the latest turn is no longer interrupted
                    continue
                if tid in busy or tid in self._inflight:
                    continue
                if th.continued_turn_id != s.turn_id:
                    th.continue_fails = 0     # a different stopped turn
                elif th.continue_fails >= CONTINUE_MAX_FAILS:
                    continue
                elif self._wake_in_future(th):
                    continue
                jobs.append((self._priority_of(tid, th), 1, tid, th,
                             None, None, s))

        self._launch_jobs(jobs, busy)
        self._refresh_phases(latest, goal_statuses, busy, now)

        # warm slow external caches off the HTTP path: /api/status serves
        # cache-only, so the panel can never hang on external fetches
        self.model_catalog()
        self._log_announcement(self.announcement())

        self._reap_finished_resumes()

    def _update_activity(self, latest, busy, eligible, now, goal_statuses=None):
        """Observe each turn once, including short jobs between consecutive scans."""
        if not self.cfg["general"]["enabled"]:
            return
        changed = False
        for tid, turn in latest.items():
            t = self.state.threads.get(tid)
            if t and t.excluded:
                continue
            activity = max(turn.started_at or 0, turn.completed_at or 0,
                           (turn.last_item_ms or 0) / 1000)
            if t:
                t.last_task_at = max(t.last_task_at, activity)
            running = turn.status == "inProgress" and (
                tid in busy or (turn.started_at or 0) >= now - 900)
            if not running and (turn.started_at or 0) < int(self._activity_since):
                continue
            if (tid not in eligible or now - activity > 86400
                    or thread_config(self.cfg, tid)["enabled"] is False):
                continue
            t = self.state.thread(tid)
            if t.excluded or (t.auto_turn_id == turn.turn_id and not t.idle_closed):
                continue
            if not t.manual or not t.tracked:
                arm_thread(t)
            t.guard_weekly = True
            t.auto_turn_id = turn.turn_id
            t.last_task_at = activity
            changed = True
        for tid, t in list(self.state.threads.items()):
            if t.excluded or not (t.manual or t.tracked or t.guard_weekly):
                continue
            turn = latest.get(tid)
            goal = (goal_statuses or {}).get(tid)
            # All armed threads can carry a reserve flag, even delivered
            # ones. Only an unfinished task waiting on quota counts as active.
            if (t.tracked and tid in eligible and goal not in ("complete", "paused")
                    and (goal == "usage_limited"
                         or (turn and turn.status == "inProgress"
                             and t.reserve_until is not None)
                         or (turn and turn.status == "failed"
                             and t.last_kind in ("usage_primary", "usage_weekly")
                             and t.last_turn_id in (None, turn.turn_id)
                             and (t.reserve_until is not None
                                  or t.phase_reason == "quota")))):
                t.last_task_at = now
            if not t.last_task_at:
                t.last_task_at = now  # legacy entry with no remaining turn history
            if now - t.last_task_at > 86400:
                t.idle_closed = True
                disarm_thread(t)
                changed = True
        if latest:
            self._activity_since = now
        if changed:
            # Publish before network requests so the tool hook sees new guards.
            save_state(self.state)

    def _maybe_track(self, t, e) -> None:
        if t.excluded or t.idle_closed:
            return
        if t.manual:
            t.tracked = True
            return
        if e.kind == "goal_limited":
            t.tracked = True       # goals are always worth resuming
            log.info("tracking goal thread %s (goal parked)", e.thread_id[:8])
            return
        if self.cfg["general"]["auto_track"]:
            t.tracked = True
            log.info("tracking thread %s (%s)", e.thread_id[:8], e.kind)

    def _latest_turns(self, codex: CodexState) -> dict:
        """Newest turn per thread; a failed scan must not stop the tick."""
        try:
            return codex.latest_turns()
        except Exception as e:
            log.warning("latest-turn scan failed: %s", e)
            return {}

    def _adopt_armed_failures(self, latest, goal_threads, now):
        """Adopt the real interruption behind an explicitly armed thread.

        Cold start marks every historical failure as seen, so a conversation
        interrupted BEFORE the guard was enabled would otherwise never be
        resumed. Only a manually armed, non-goal thread qualifies, and only
        while the failure is still the thread's newest turn. Adopting its
        kind/reset/message replaces the old guess (``usage_primary`` with no
        evidence), which could neither classify a weekly window nor know
        when the account became usable again.
        """
        from .detect import classify_failures
        adopted = []
        for thread_id, t in list(self.state.threads.items()):
            if not t.manual or t.is_goal or thread_id in goal_threads:
                continue
            lt = latest.get(thread_id)
            if lt is None or lt.status != "failed":
                continue
            if t.last_turn_id == lt.turn_id and t.last_kind:
                continue
            events = classify_failures([lt.as_failure()], now=now)
            if not events:
                continue
            e = events[0]
            self.state.seen_sources.add(e.source)
            adopted.append(e)
            log.info("adopted pre-existing %s interruption of %s (turn %s)",
                     e.kind, thread_id[:8], lt.turn_id[:8])
        return adopted

    def _drop_superseded_interruptions(self, latest) -> None:
        """Forget quota evidence that a newer turn has made obsolete.

        A completed newest turn means the user continued the conversation
        themselves; an interrupted newest turn is the Stop-button case the
        Continue path owns. Either way an injected prompt would append an
        unwanted turn to work that already moved on.
        """
        dropped = False
        for thread_id, t in list(self.state.threads.items()):
            if not (t.tracked or t.manual) or t.is_goal or not t.last_kind:
                continue
            lt = latest.get(thread_id)
            if lt is None or lt.status not in ("completed", "interrupted"):
                continue
            log.info("%s newest turn is %s; dropping stale %s interruption%s",
                     thread_id[:8], lt.status, t.last_kind,
                     " (Continue path takes over)"
                     if lt.status == "interrupted" else "")
            t.last_kind = ""
            t.last_reset_at = None
            t.next_wake_iso = None
            dropped = True
        if dropped and not self._limit_backed_by_threads():
            # the block was this stale evidence's only claim; a newer turn
            # proved the account usable, so it must not defer other threads
            self._clear_limit()

    # -------------------------------------------------------------- phases
    #
    # Authoritative signals only:
    #   goal status complete / usage_limited / budget_limited / blocked
    #   turn status completed / failed / interrupted / inProgress
    # A completed turn additionally needs a final_answer item (the turn
    # really delivered a message), and an ordinary conversation is NEVER
    # declared "complete" -- a turn boundary only returns control to the
    # user. The panel therefore shows a stable delivery/completion flip
    # instead of trying to guess task semantics from prose.

    def _capture_resume_floor(self, thread_id: str, t) -> None:
        """Remember the newest turn before a resume: the first completed
        turn after it is the guard's delivery."""
        try:
            lt = CodexState(self.codex_home).latest_turn(thread_id)
            t.resume_floor_turn_id = lt.turn_id if lt is not None else ""
            t.resume_floor_open = bool(lt is not None
                                       and lt.status != "completed")
        except Exception:
            t.resume_floor_turn_id = ""
            t.resume_floor_open = False
        t.delivered_turn_id = None

    @staticmethod
    def _note_delivery(t, lt, goal_status) -> None:
        if not (t.tracked or t.manual) or goal_status is not None or t.is_goal:
            return       # goal threads use the authoritative goal status
        if t.delivered_turn_id is not None or t.resume_floor_turn_id is None:
            return
        if lt is None or lt.status != "completed" or not lt.final_answer:
            return
        if lt.turn_id == t.resume_floor_turn_id and not t.resume_floor_open:
            return
        t.delivered_turn_id = lt.turn_id

    @staticmethod
    def _set_phase(t, phase: str, reason: str = "",
                   turn_id: str | None = None) -> None:
        """Flip the panel phase now instead of waiting for the next tick."""
        t.phase = phase
        t.phase_reason = reason
        t.phase_at = _now().isoformat(timespec="seconds")
        t.phase_turn_id = turn_id

    def _mark_resume_ok(self, t) -> None:
        grace = float(self.cfg["general"].get("resume_grace_sec", 120) or 0)
        t.resume_ok_until = ((_now() + timedelta(seconds=grace)).isoformat()
                             if grace > 0 else None)

    @staticmethod
    def _resume_grace_active(t) -> bool:
        if not t.resume_ok_until:
            return False
        try:
            return datetime.fromisoformat(t.resume_ok_until) > _now()
        except ValueError:
            return False

    def _phase_of(self, thread_id: str, t, goal_status, lt, busy):
        if not (t.tracked or t.manual):
            if t.phase == "stopped":
                return "stopped", t.phase_reason
            return "off", ""
        if self.state.paused:
            return "paused", "all"
        if goal_status == "complete":
            return "completed", "goal"
        # a cleared goal row must not silently undo the completion flip;
        # only new work (a newer turn) or re-arming resets it
        if (t.phase == "completed" and goal_status is None
                and (lt is None or lt.turn_id == t.phase_turn_id)):
            return "completed", "goal"
        if goal_status == "paused":
            return "paused", "goal"
        if t.reserve_until is not None:
            return "waiting", "reserve"
        # live evidence outranks a stale waiting state: the app may still
        # report usage_limited while it runs the resumed turn under a
        # chained rollout id, and the guard's own resume is in flight while
        # the interruption is still on record
        with self._inflight_lock:
            inflight = thread_id in self._inflight
        if inflight:
            return "running", "resume"
        if thread_id in busy:
            return "running", ("goal" if (goal_status is not None or t.is_goal)
                               else "")
        # a just-confirmed resume is live evidence even before the app writes
        # the new turn or flips the goal row; without this the next tick
        # flips the panel back to "waiting" for tens of seconds. A fresh
        # interruption (last_kind re-armed) or an authoritative block wins.
        if (not t.last_kind and goal_status != "blocked"
                and self._resume_grace_active(t)):
            return "running", ("goal" if (goal_status is not None or t.is_goal)
                               else "")
        if goal_status in ("usage_limited", "budget_limited", "blocked"):
            if (t.last_outcome == "writer_busy"
                    and goal_status != "budget_limited"
                    and self._quota_has_headroom()):
                # the app owns the thread and the only remaining path is
                # its own Continue button; quota is NOT the blocker
                return "waiting", "app"
            if goal_status == "budget_limited":
                return "waiting", "budget"
            if goal_status == "blocked":
                return "waiting", "blocked"
            return "waiting", "quota"
        if t.last_kind:
            if t.last_kind == "server_overloaded":
                return "waiting", "capacity"
            return "waiting", "quota"
        if goal_status is not None:
            if lt is not None and lt.status == "completed":
                return "stage", "goal"
            return "watching", ""
        if (t.delivered_turn_id is not None and lt is not None
                and lt.turn_id == t.delivered_turn_id
                and lt.status == "completed"):
            return "delivered", ""
        return "watching", ""

    def _quota_has_headroom(self) -> bool:
        """Both windows have room right now (evidence applied, not raw)."""
        snap = self._effective_snapshot(self._snapshot)
        if snap is None:
            return False
        for w in (snap.primary, snap.secondary):
            if w.used_percent is not None and w.used_percent >= 100:
                return False
        return True

    def _refresh_phases(self, latest, goal_statuses, busy, now) -> None:
        for thread_id, t in list(self.state.threads.items()):
            lt = latest.get(thread_id)
            goal_status = goal_statuses.get(thread_id)
            self._note_delivery(t, lt, goal_status)
            phase, reason = self._phase_of(
                thread_id, t, goal_status, lt, busy)
            if phase == "off":
                if t.phase or t.phase_reason or t.phase_at:
                    t.phase = ""
                    t.phase_reason = ""
                    t.phase_at = None
                    t.phase_turn_id = None
                continue
            if phase == t.phase and reason == t.phase_reason:
                continue
            prev = t.phase
            t.phase = phase
            t.phase_reason = reason
            t.phase_at = now.isoformat(timespec="seconds")
            if phase in ("completed", "stage", "delivered"):
                t.phase_turn_id = lt.turn_id if lt is not None else None
            log.info("%s guard phase %s -> %s%s", thread_id[:8],
                     prev or "off", phase,
                     (" (%s)" % reason) if reason else "")
            if phase == "completed" and prev != "completed":
                t.append_history({"at": now.isoformat(),
                                  "kind": "goal_complete", "ok": True})
                self._notify(thread_id, "goal_complete")
            elif phase == "delivered" and prev != "delivered":
                t.append_history({"at": now.isoformat(),
                                  "kind": "delivered", "ok": True})

    def _limit_backed_by_threads(self) -> bool:
        now = _now()
        for t in self.state.threads.values():
            if not (t.tracked or t.manual):
                continue
            if t.last_kind == "goal_limited":
                # goal rows carry no reset time; only the snapshot gates them
                return True
            if not t.last_reset_at:
                continue
            if t.last_kind not in ("usage_primary", "usage_weekly"):
                continue
            try:
                if datetime.fromisoformat(t.last_reset_at) > now:
                    return True
            except ValueError:
                continue
        return False

    def _interruption_still_owns_thread(self, thread_id: str, t) -> bool:
        """Send-time recheck of the newest turn (the user may have moved on)."""
        from .codexenv import CodexState as _CS
        try:
            codex = _CS(self.codex_home)
            lt = codex.latest_turn(thread_id)
            if lt is None or lt.status == "failed":
                return True
            if lt.status == "inProgress":
                if thread_id in codex.busy_threads():
                    log.info("%s resume deferred: its turn went live",
                             thread_id[:8])
                    t.next_wake_iso = (_now() + timedelta(
                        seconds=self.cfg["general"]["poll_interval_sec"]
                    )).isoformat()
                    return False
                return True
            if lt.status in ("completed", "interrupted"):
                log.info("%s resume cancelled at send time: newest turn is %s",
                         thread_id[:8], lt.status)
                t.last_kind = ""
                t.last_reset_at = None
                t.next_wake_iso = None
                save_state(self.state)
                return False
            return True
        except Exception as e:
            log.warning("%s resume cancelled: cannot verify the newest turn "
                        "(%s)", thread_id[:8], e)
            return False

    def _synthetic_event(self, thread_id: str, t, snapshot):
        from .detect import InterruptionEvent
        from .timeparse import classify_window
        reset = None
        if t.last_reset_at:
            try:
                reset = datetime.fromisoformat(t.last_reset_at)
            except ValueError:
                reset = None
        kind = t.last_kind or "usage_primary"
        if kind == "usage_primary" and reset is not None:
            window = classify_window(reset)
            if window == "weekly":
                kind = "usage_weekly"
        return InterruptionEvent(
            thread_id=thread_id, kind=kind,
            reset_at=reset, source="synthetic")

    def _bump_watermark(self, codex: CodexState) -> None:
        con_max = 0
        try:
            import sqlite3
            from .codexenv import _connect_ro
            con = _connect_ro(codex.history_db)
            try:
                row = con.execute(
                    "SELECT MAX(completed_at) FROM thread_turns "
                    "WHERE error_json IS NOT NULL AND error_json != ''").fetchone()
                con_max = int(row[0] or 0)
            finally:
                con.close()
        except Exception:
            pass
        if con_max > self.state.turns_watermark:
            self.state.turns_watermark = con_max

    # --------------------------------------------------------------- quota

    def _snapshot_interval(self) -> float:
        """Quota poll cadence; switch to 15s near a known window reset.

        The normal 60–83s cadence delayed noticing the 01:44 reset until
        01:45:12. Inside the last three minutes before a recorded window
        deadline, probe more often so the resume starts promptly.
        """
        base = float(self.cfg["limits_probe"]["poll_sec"])
        floor = self.cfg["general"]["reserve_percent"]
        if floor and self._snapshot and self.state and any(
                t.manual and t.tracked for t in self.state.threads.values()) and any(
                w.used_percent is not None and 95 - floor <= w.used_percent < 100 - floor
                for w in (self._snapshot.primary, self._snapshot.secondary)):
            base = min(base, 15.0)
        lim = self._active_limit()
        if lim is not None:
            remain = (lim[1] - _now()).total_seconds()
            if remain <= 180:
                return min(base, 15.0)
        return base

    def _need_snapshot(self) -> bool:
        return (time.monotonic() - self._snapshot_at) >= self._snapshot_interval()

    def cached_models(self) -> list[dict]:
        """Cache-only read for HTTP handlers (never spawns)."""
        return self._models or []

    def cached_announcement(self) -> dict | None:
        """Cache-only read for HTTP handlers (never fetches)."""
        return self._announcement

    def model_catalog(self) -> list[dict]:
        """Model list for the control UI.

        Primary source is the app-maintained models_cache.json (zero
        network, no app-server spawn); the app-server path is only a
        fallback when that file is missing. Refreshed ~10 min in the tick.
        """
        if (self._models is not None
                and time.monotonic() - self._models_at < 600):
            return self._models
        from .ratelimits import models_from_cache, list_models
        cached = models_from_cache(self.codex_home)
        if cached:
            self._models = cached
            self._models_at = time.monotonic()
        else:
            try:
                self._models = list_models(self.codex_bin)
                self._models_at = time.monotonic()
                log.info("model catalog via app-server: %d models",
                         len(self._models))
            except Exception as e:
                log.warning("model/list unavailable: %s", e)
                if self._models is None:
                    self._models = []
        return self._models or []

    def _log_event(self, kind: str, zh: str, en: str,
                   thread_id: str | None = None) -> None:
        """Append one guard event to the 7-day panel log (zh/en text)."""
        st = self.state
        now = _now()
        st.event_log.append({
            "at": now.isoformat(timespec="seconds"),
            "kind": kind, "zh": zh, "en": en,
            "thread": thread_id[:8] if thread_id else ""})
        cutoff = now - timedelta(days=7)
        kept = []
        for e in st.event_log:
            try:
                if datetime.fromisoformat(e.get("at", "")) >= cutoff:
                    kept.append(e)
            except ValueError:
                continue
        st.event_log = kept[-400:]
        save_state(st)

    def _prune_event_log(self) -> None:
        """Enforce the 7-day window even after a long idle period."""
        st = self.state
        cutoff = _now() - timedelta(days=7)
        kept = []
        for e in st.event_log:
            try:
                if datetime.fromisoformat(e.get("at", "")) >= cutoff:
                    kept.append(e)
            except ValueError:
                continue
        if len(kept) != len(st.event_log):
            st.event_log = kept
            save_state(st)

    def _seed_event_log(self) -> None:
        """One-time backfill so the Log view is useful right after upgrade."""
        st = self.state
        if st.event_log:
            return
        rows = []
        for c in st.credit_events or []:
            at = c.get("landed_at") or ""
            exp = c.get("expires_at")
            exp_txt = (datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M")
                       if exp else "—")
            rows.append({"at": at, "kind": "credit_granted",
                         "zh": "重置卡到账（回溯），到期 %s" % exp_txt,
                         "en": "Reset credit granted (backfill), expires %s"
                         % exp_txt, "thread": ""})
        for r in st.reset_events or []:
            at = r.get("at") or ""
            if r.get("kind") == "weekly":
                rows.append({"at": at, "kind": "reset_weekly",
                             "zh": "周窗口已重置（回溯）",
                             "en": "Weekly window reset (backfill)",
                             "thread": ""})
            else:
                rows.append({"at": at, "kind": "reset_primary",
                             "zh": "5h 窗口已重置（回溯）",
                             "en": "5h window reset (backfill)",
                             "thread": ""})
        if st.secondary_exhausted_at:
            rows.append({"at": st.secondary_exhausted_at,
                         "kind": "exhausted_weekly",
                         "zh": "周额度耗尽（回溯）",
                         "en": "Weekly quota exhausted (backfill)",
                         "thread": ""})
        # the log window is 7 days: a restart after a quiet week must not
        # resurrect month-old credits/resets from the state lists
        cutoff = _now() - timedelta(days=7)
        fresh = []
        for r in rows:
            try:
                if datetime.fromisoformat(r["at"]) >= cutoff:
                    fresh.append(r)
            except ValueError:
                continue
        rows = fresh
        if not rows:
            return
        rows.sort(key=lambda e: e.get("at") or "")
        st.event_log = rows[-400:]
        save_state(st)

    def _watch_reset_credits(self) -> None:
        """Monitor officially granted reset credits and announce new ones.

        Landing time = local detection wall time (persisted to state as
        credit_events); the external tracker feed only provides 预告.
        """
        snap = self._snapshot
        if snap is None:
            return
        credits = snap.available_reset_credits
        ids = {c.id for c in credits}
        if self._seen_credit_ids:
            fresh = ids - self._seen_credit_ids
            for c in credits:
                if c.id in fresh:
                    landed = _now().isoformat(timespec="seconds")
                    log.info("reset credit granted: %s (%s, expires %s) "
                             "landed %s", c.title or c.id, c.status,
                             c.expires_at or "never", landed)
                    self.state.credit_events.append({
                        "id": c.id, "title": c.title or c.id,
                        "status": c.status, "expires_at": c.expires_at,
                        "landed_at": landed})
                    self.state.credit_events = self.state.credit_events[-20:]
                    save_state(self.state)
                    exp = (datetime.fromtimestamp(c.expires_at)
                           .strftime("%Y-%m-%d %H:%M")
                           if c.expires_at else "—")
                    self._log_event(
                        "credit_granted",
                        "重置卡到账，到期 %s（共 %d 张可用）" % (
                            exp, snap.reset_credits_count),
                        "Reset credit granted, expires %s (%d available)"
                        % (exp, snap.reset_credits_count))
                    self._notify("account", "reset_credit_granted",
                                 "%s landed=%s expires=%s" % (
                                     c.title or c.id, landed, c.expires_at))
        self._seen_credit_ids = ids

    def announcement(self) -> dict | None:
        """Merged Tibo news feed (cached, best-effort)."""
        acfg = self.cfg.get("announcements", {}) or {}
        if acfg.get("enabled") is False:
            return None
        refresh = float(acfg.get("refresh_sec", 120) or 120)
        if (self._announcement is not None
                and time.monotonic() - self._announcement_at < refresh):
            return self._announcement
        from .announcements import (CODEX_RESET_URL, DEFAULT_URL,
                                    WILLRESET_URL, fetch_news)
        ann = fetch_news(
            acfg.get("url", DEFAULT_URL),
            acfg.get("codex_reset_url", CODEX_RESET_URL),
            acfg.get("willreset_url", WILLRESET_URL),
            float(acfg.get("timeout_sec", 10) or 10))
        self._announcement = ann
        self._announcement_at = time.monotonic()
        src = ann.get("sources") or {}
        log.info("news sync: %d posts (codex-reset=%d%s, willreset=%d%s, "
                 "opentherank=%d%s)",
                 len(ann.get("posts") or []),
                 src.get("codex-reset", {}).get("posts", 0),
                 "" if src.get("codex-reset", {}).get("ok") else "!",
                 src.get("willreset", {}).get("posts", 0),
                 "" if src.get("willreset", {}).get("ok") else "!",
                 src.get("opentherank", {}).get("posts", 0),
                 "" if src.get("opentherank", {}).get("ok") else "!")
        if ann.get("latest_reset"):
            log.info("reset tracker: latest=%s landing=%s",
                     ann.get("latest_reset"), ann.get("landing"))
        return ann

    # ------------------------------------------------------------- updates

    def cached_update(self) -> dict:
        """Cache-only update snapshot for /api/status (never fetches)."""
        ucfg = self.cfg.get("update") or {}
        if self._update is None:
            return {"enabled": ucfg.get("enabled") is not False,
                    "current": __version__, "latest": None,
                    "available": False, "can_update": False,
                    "reason": "check has not run yet",
                    "in_progress": self._update_started,
                    "last": self._update_last}
        out = dict(self._update)
        out["in_progress"] = self._update_started
        out["last"] = self._update_last
        return out

    # a failed check is retried soon (network/proxy may not be up yet at
    # logon); only a successful check earns the full check_sec interval
    UPDATE_RETRY_SEC = (300.0, 900.0, 3600.0)

    def _update_retry_delay(self) -> float:
        n = max(1, self._update_fails)
        return self.UPDATE_RETRY_SEC[
            min(n - 1, len(self.UPDATE_RETRY_SEC) - 1)]

    def update_info(self, force: bool = False) -> dict:
        """Latest-release check (cached for ``[update].check_sec``)."""
        ucfg = self.cfg.get("update") or {}
        if ucfg.get("enabled") is False:
            self._update_fails = 0
            self._update = {"enabled": False, "current": __version__,
                            "latest": None, "available": False,
                            "can_update": False,
                            "reason": "update checks are disabled"}
            return self.cached_update()
        refresh = float(ucfg.get("check_sec", 86400) or 86400)
        if not force and self._update is not None:
            wait = refresh
            if self._update.get("error"):
                wait = min(refresh, self._update_retry_delay())
            if time.monotonic() - self._update_at < wait:
                return self.cached_update()
        info: dict = {"enabled": True, "current": __version__,
                      "latest": None, "tag": None, "url": "",
                      "published_at": "", "available": False,
                      "can_update": False, "reason": "", "error": "",
                      "checked_at": _now().isoformat(timespec="seconds")}
        try:
            rel = updater.fetch_latest_release(
                str(ucfg.get("release_url")
                    or updater.DEFAULT_RELEASE_URL),
                float(ucfg.get("timeout_sec", 8) or 8))
            info.update({"latest": rel["version"], "tag": rel["tag"],
                         "url": rel["url"],
                         "published_at": rel["published_at"]})
            info["available"] = updater.is_newer(rel["version"],
                                                 __version__)
            if info["available"]:
                ok, reason, _src = updater.preflight(self.cfg)
                info["can_update"] = ok
                info["reason"] = reason
                log.info("update available: %s (current %s)%s",
                         rel["version"], __version__,
                         "" if ok else " -- cannot update: " + reason)
            self._update_fails = 0
        except Exception as e:
            # network/proxy hiccups are not fatal; retry soon, then back off
            info["error"] = str(e)[:300]
            self._update_fails += 1
            log.warning("update check failed (retry in %ds): %s",
                        int(self._update_retry_delay()), e)
        self._update = info
        self._update_at = time.monotonic()
        return self.cached_update()

    def begin_update(self) -> dict:
        """Start the detached updater; the run loop exits right after."""
        if self._update_started:
            return {"started": False,
                    "error": "an update is already in progress"}
        info = self.update_info()
        if not info.get("available"):
            return {"started": False,
                    "error": info.get("error")
                    or "this install is already up to date"}
        with self._inflight_lock:
            busy = bool(self._inflight)
        if busy:
            return {"started": False,
                    "error": "a resume is in progress; try again shortly"}
        ok, reason, src = updater.preflight(self.cfg)
        if not ok or src is None:
            return {"started": False, "error": reason or "update unavailable"}
        try:
            release = {"tag": info.get("tag"),
                       "version": info.get("latest")}
            job = updater.build_job(self.cfg, self.state_dir,
                                    self.codex_bin, src, release,
                                    __version__)
            helper = updater.write_helper(self.state_dir)
            updater.launch_helper(helper, job)
        except Exception as e:
            log.exception("failed to start the updater")
            return {"started": False, "error": str(e)[:300]}
        self._update_started = True
        self._update = dict(info, in_progress=True)
        self._exit_after = time.monotonic() + 2.5
        self._wake.set()
        log.info("self-update started: %s -> %s (helper pid job=%s)",
                 __version__, info.get("latest"),
                 os.path.basename(job["job_path"]))
        return {"started": True, "from": __version__,
                "to": info.get("latest")}

    def _weekly_blocked_threads(self) -> list[tuple[str, object]]:
        """Threads whose Credits switch is on and that wait on the weekly window.

        The switch is the opt-in; ``tracked`` is deliberately NOT required —
        the user may pause auto-resume and still ask for the credit to be
        spent. ``goal_limited`` carries no reset time of its own, so it
        counts whenever the weekly window is the one at 100%.
        """
        from .timeparse import classify_window
        out = []
        for tid, t in self.state.threads.items():
            if t.excluded or t.idle_closed or not t.guard_reset_card:
                continue
            if t.last_kind in ("usage_weekly", "goal_limited"):
                out.append((tid, t))
                continue
            if t.last_kind == "usage_primary" and t.last_reset_at:
                try:
                    reset = datetime.fromisoformat(t.last_reset_at)
                except ValueError:
                    continue
                if classify_window(reset) == "weekly":
                    out.append((tid, t))
        return out

    def _reset_card_idempotency_key(self, snapshot) -> str:
        """One key per logical redemption attempt (per weekly window).

        Reusing it across retries is what makes a lost RPC response safe:
        the backend dedupes the retry instead of burning a second credit.
        """
        import uuid
        st = self.state
        window = snapshot.secondary.resets_at
        try:
            window_id = int(window) if window is not None else None
        except (TypeError, ValueError):
            window_id = None
        if st.reset_card_key and st.reset_card_key_window == window_id:
            return st.reset_card_key
        st.reset_card_key = str(uuid.uuid4())
        st.reset_card_key_window = window_id
        save_state(st)
        return st.reset_card_key

    def credit_status(self, thread_id: str) -> dict:
        """Explain what the Credits switch can do right now (panel toast)."""
        t = self.state.threads.get(thread_id)
        if t is None or not t.guard_reset_card:
            return {"state": "off"}
        snap = self._effective_snapshot(self._snapshot)
        if snap is None:
            return {"state": "pending"}
        if snap.reset_credits_count <= 0:
            return {"state": "no_credits"}
        sec = snap.secondary.used_percent
        if sec is None or sec < 100:
            return {"state": "armed"}
        if any(tid == thread_id for tid, _ in self._weekly_blocked_threads()):
            return {"state": "redeeming"}
        return {"state": "not_waiting"}

    def _maybe_consume_reset_card(self, snapshot) -> None:
        """Auto-redeem a reset credit when the weekly window is exhausted.

        Only fires when (a) a thread opted in via the panel and is waiting
        on the weekly window (auto-resume may be off), (b) the secondary
        window is at 100%, and (c) a credit is actually available. One
        redemption frees the whole account; a 30-minute cooldown prevents
        runaway loops.
        """
        if snapshot is None or snapshot.reset_credits_count <= 0:
            return
        if snapshot.secondary.used_percent is None \
                or snapshot.secondary.used_percent < 100:
            return
        qualifying = self._weekly_blocked_threads()
        if not qualifying:
            return
        # credits belong to the account the snapshot was read for; never
        # spend them on a thread created by another workspace
        active_acc = snapshot.account_id
        if active_acc:
            view = self.codex_view()
            acc_by = {i.id: getattr(i, "creator_account_id", None)
                      for i in (view.get("threads") or [])}
            keep, skipped = [], []
            for tid, t in qualifying:
                ta = acc_by.get(tid)
                if ta and ta != active_acc:
                    skipped.append(tid)
                else:
                    keep.append((tid, t))
            if skipped:
                log.warning("reset credit skipped for %s: thread belongs to "
                            "another account", [t[:8] for t in skipped])
            qualifying = keep
            if not qualifying:
                return
        last = None
        for tid, t in self.state.threads.items():
            for h in t.history[-3:]:
                if h.get("kind") == "reset_card_consumed":
                    ts = h.get("at")
                    if ts and ts > (last or ""):
                        last = ts
        if last:
            try:
                age_min = (_now() - datetime.fromisoformat(last)).total_seconds() / 60
                if age_min < 30:
                    return
            except ValueError:
                pass
        from .ratelimits import consume_reset_credit, RateLimitError
        before = snapshot.reset_credits_count
        key = self._reset_card_idempotency_key(snapshot)
        try:
            result = consume_reset_credit(self.codex_bin, key)
            log.info("reset credit consumed for weekly-exhausted guarded "
                     "threads (%s): %s", [tid[:8] for tid, _ in qualifying],
                     json.dumps(result, ensure_ascii=False)[:200])
            self.state.reset_card_key = None
            self.state.reset_card_key_window = None
            # prove the redemption moved the backend count; a delayed
            # counter is not fatal but must be visible in the log
            try:
                from .ratelimits import fetch_quota_http
                after = fetch_quota_http(self.codex_home).reset_credits_count
            except Exception:
                after = None
            if after is not None and after >= before:
                log.warning("reset credit accepted (%s) but the available "
                            "count did not drop (before=%d after=%d)",
                            json.dumps(result, ensure_ascii=False)[:120],
                            before, after)
            tids = ", ".join(tid[:8] for tid, _ in qualifying)
            left = after if after is not None else max(0, before - 1)
            self._log_event(
                "credit_consumed",
                "已消耗 1 张重置卡（周额度耗尽；线程 %s）；剩余 %d 张"
                % (tids, left),
                "Spent one reset credit (weekly exhausted; threads %s); %d left"
                % (tids, left))
            # the credit refilled the account: the evidence that parked
            # these threads is obsolete, and the next tick must re-read
            # usage instead of re-using the pre-credit snapshot
            self._clear_limit()
            self._snapshot_at = 0.0
            for tid, t in qualifying:
                t.append_history({"at": _now().isoformat(),
                                  "kind": "reset_card_consumed", "ok": True})
                t.last_kind = ""
                t.last_reset_at = None       # do not resurrect the limit
                t.next_wake_iso = None       # re-evaluate next tick
                self._notify(tid, "reset_card_consumed")
            save_state(self.state)
        except (RateLimitError, OSError) as e:
            log.warning("reset credit consumption failed: %s", e)
            self._log_event("credit_failed",
                            "重置卡消耗失败：%s" % str(e)[:160],
                            "Reset credit redemption failed: %s"
                            % str(e)[:160])

    def _quota_snapshot(self, force: bool = False) -> QuotaSnapshot | None:
        """Quota snapshot with NO app-server spawns in the normal path.

        Direct backend HTTP (wham/usage with the auth.json token) is the
        primary source: spawning ``codex app-server`` per poll made every
        child fight the desktop app's remote-control websocket (the app
        showed constant "reconnecting to network"). The app-server path is
        kept only as a rare fallback (at most once per 5 minutes).
        """
        if not self.cfg["limits_probe"]["use_app_server"]:
            return None
        if not force and not self._quota_failed and self._snapshot and \
                (time.monotonic() - self._snapshot_at) < self._snapshot_interval():
            return self._snapshot
        from .ratelimits import fetch_quota_http, fetch_quota_snapshot
        try:
            self._snapshot = fetch_quota_http(self.codex_home)
            self._snapshot_at = time.monotonic()
            self._snapshot_wall = _now().isoformat(timespec="seconds")
            self._last_spawn_fallback = 0.0     # http healthy again
        except RateLimitError as e:
            now_mono = time.monotonic()
            last = getattr(self, "_last_spawn_fallback", 0.0)
            if not last or now_mono - last >= 300:
                # rare fallback; guarded so it cannot fight the app's
                # websocket on a regular cadence
                self._last_spawn_fallback = now_mono
                try:
                    self._snapshot = fetch_quota_snapshot(self.codex_bin,
                                                          attempts=1)
                    self._snapshot_at = time.monotonic()
                    self._snapshot_wall = _now().isoformat(timespec="seconds")
                    log.warning("quota http failed (%s); app-server fallback "
                                "used (throttled to 1/5min)", e)
                except (RateLimitError, OSError) as e2:
                    log.warning("quota snapshot unavailable (http: %s; "
                                "fallback: %s)", e, e2)
                    self._quota_failed = True
                    return None
            else:
                log.warning("quota snapshot unavailable (http: %s)", e)
                self._quota_failed = True
                return None
        if self._quota_failed:
            log.info("quota connection restored")
        self._quota_failed = False
        if self._snapshot is not None:
            from .usage import add_sample
            self._usage_samples = add_sample(
                self._usage_samples,
                self._snapshot.primary.used_percent,
                self._snapshot.secondary.used_percent,
                self._snapshot.primary.resets_at,
                self._snapshot.secondary.resets_at)
            self._track_weekly_ratio()
            self._watch_reset_credits()
            self._record_reset_events()
            p, s = self._snapshot.primary, self._snapshot.secondary
            acc = self._snapshot.account_id
            prev_acc = getattr(self, "_quota_account", None)
            if acc and prev_acc and acc != prev_acc:
                log.warning("quota account changed: %s*** -> %s*** (plan %s)",
                            prev_acc[:8], acc[:8], self._snapshot.plan_type)
                self._log_event(
                    "account_switch",
                    "额度账号切换：%s… → %s…（%s）" % (
                        prev_acc[:6], acc[:6], self._snapshot.plan_type or "?"),
                    "Quota account switched: %s… -> %s… (%s)" % (
                        prev_acc[:6], acc[:6], self._snapshot.plan_type or "?"))
                # the old account's window evidence must not gate the new one
                self._on_identity_switch()
            self._quota_account = acc
            log.info("quota snapshot: allowed=%s primary=%s%% "
                     "secondary=%s%% credits=%d account=%s plan=%s",
                     self._snapshot.ordinary_usage_allowed,
                     p.used_percent, s.used_percent,
                     self._snapshot.reset_credits_count,
                     (acc[:8] + "***") if acc else "?", self._snapshot.plan_type)
        return self._snapshot

    # ------------------------------------------------ quota-limit evidence
    #
    # The backend usage number trails an exhaustion by up to a poll interval
    # (and can keep reading 99% while the account already refuses turns).
    # An interruption itself is first-hand proof: its reset time is the
    # moment the window is known to be empty until. That evidence is
    # persisted (limit_until_iso/limit_window) so it survives restarts and
    # drives BOTH resuming and the panel ring; raw numbers stay untouched
    # for sampling and reset detection.

    def _active_limit(self) -> tuple[str, datetime] | None:
        st = self.state
        if st is None or not st.limit_until_iso:
            return None
        try:
            until = datetime.fromisoformat(st.limit_until_iso)
        except ValueError:
            st.limit_until_iso = None
            st.limit_window = None
            return None
        if _now() >= until:
            st.limit_until_iso = None
            st.limit_window = None
            return None
        return (st.limit_window or "primary", until)

    def _set_limit(self, window: str, until: datetime | None) -> None:
        """Assert a window limit until *until* (extend only, future only)."""
        if until is None or until <= _now():
            return
        until = until + LIMIT_GRACE
        cur = self._active_limit()
        if cur is not None and cur[1] >= until:
            return
        self.state.limit_window = window
        self.state.limit_until_iso = until.isoformat()
        log.info("quota-limit evidence: %s window empty until %s",
                 window, until.isoformat(timespec="seconds"))

    def _clear_limit(self, window: str | None = None) -> None:
        st = self.state
        if st is None or not st.limit_until_iso:
            return
        if window is not None and st.limit_window not in (None, window):
            return
        st.limit_until_iso = None
        st.limit_window = None
        log.info("quota-limit evidence cleared%s",
                 (" (%s window reset)" % window) if window else "")

    def _on_identity_switch(self) -> None:
        """A different account/plan now owns the quota windows.

        Interruption evidence and thread reset markers describe the previous
        identity's windows; re-applying them under the new identity parks
        healthy threads until an old boundary. Events recorded before the
        switch are ignored via ``_identity_switch_at`` so the same tick
        cannot write the old evidence back.
        """
        self._identity_switch_at = _now()
        self._clear_limit()
        # model availability differs per plan; don't serve the old catalog
        self._models = None
        self._models_at = 0.0
        changed = False
        for t in self.state.threads.values():
            if t.last_reset_at:
                t.last_reset_at = None
                changed = True
        if changed:
            save_state(self.state)

    def _restore_limit_evidence(self) -> None:
        """Re-derive the limit from persisted thread evidence.

        Covers state written before this field existed and a crash between
        the event fold and the state save.
        """
        from .timeparse import classify_window
        now = _now()
        for t in self.state.threads.values():
            if not (t.tracked or t.manual) or not t.last_reset_at:
                continue
            if t.last_kind not in ("usage_primary", "usage_weekly",
                                   "goal_limited"):
                continue
            try:
                reset = datetime.fromisoformat(t.last_reset_at)
            except ValueError:
                continue
            if reset > now:
                window = ("weekly" if classify_window(reset) == "weekly"
                          else "primary")
                self._set_limit(window, reset)

    def _reconcile_limit(self, raw: QuotaSnapshot | None) -> None:
        """Drop a restored block once a fresh snapshot proves its window ended.

        Only a strictly NEWER window (resets_at advanced beyond the block +
        grace) with LOW usage proves the interruption's window is over: a
        trailing snapshot still describes the old window (resets_at
        unchanged, often 99% used) and must keep the block. 100% on the new
        window means it is already empty again, so the block moves to its
        reset; 50-99% is ambiguous and stays conservative until the block
        expires on its own.
        """
        lim = self._active_limit()
        if lim is None or raw is None:
            return
        window, until = lim
        w = raw.secondary if window == "weekly" else raw.primary
        if not w.resets_at:
            return
        reset = datetime.fromtimestamp(w.resets_at).astimezone()
        if reset <= until + LIMIT_GRACE:
            return
        used = w.used_percent or 0
        if used >= 100:
            self._set_limit(window, reset)
            return
        if used >= 50:
            return
        self._clear_limit(window)
        self._drop_stale_reset_markers(until)

    def _drop_stale_reset_markers(self, until: datetime) -> None:
        """Forget per-thread reset times belonging to the window just proven over.

        Keeps last_kind so the thread stays planned; only the stale boundary
        goes, which is what _restore_limit_evidence would otherwise re-assert
        on the next tick.
        """
        changed = False
        for t in self.state.threads.values():
            if not t.last_reset_at:
                continue
            try:
                reset = datetime.fromisoformat(t.last_reset_at)
            except ValueError:
                t.last_reset_at = None
                changed = True
                continue
            if reset <= until + LIMIT_GRACE:
                t.last_reset_at = None
                changed = True
        if changed:
            save_state(self.state)

    def _note_limit_evidence(self, events, raw: QuotaSnapshot | None) -> None:
        """Turn interruption evidence into a persisted window limit."""
        from .timeparse import classify_window
        now = _now()
        switched = getattr(self, "_identity_switch_at", None)
        for e in events:
            if e.kind in ("usage_primary", "usage_weekly"):
                window = "weekly" if e.kind == "usage_weekly" else "primary"
                # an interruption recorded under the previous account/plan
                # describes windows this identity does not have
                if (switched is not None and e.occurred_at is not None
                        and e.occurred_at < switched):
                    continue
                if e.reset_at is not None:
                    # only a boundary still in the future proves the CURRENT
                    # window empty. Once it has passed, the interrupted
                    # window ended and the next one starts usable: a refusal
                    # seconds before a rollover is processed after it and
                    # must not gate the fresh window until its own reset
                    # (2026-12-09: 5h reset at 11:58, panel pinned at 100%
                    # until 16:58).
                    if e.reset_at > now:
                        self._set_limit(window, e.reset_at)
                    continue
                # reset time absent/unparsable: the CURRENT window's reset is
                # still the right boundary; only fall back to a blind block
                w = ((raw.secondary if window == "weekly" else raw.primary)
                     if raw is not None else None)
                if w is not None and w.resets_at:
                    until = datetime.fromtimestamp(w.resets_at).astimezone()
                    if until > now:
                        self._set_limit(window, until)
                        continue
                self._set_limit(
                    window,
                    now + (timedelta(hours=1) if window == "weekly"
                           else timedelta(minutes=15)))
                continue
            if e.kind != "goal_limited":
                continue
            t = self.state.threads.get(e.thread_id)
            reset = None
            if t is not None and t.last_reset_at:
                try:
                    reset = datetime.fromisoformat(t.last_reset_at)
                except ValueError:
                    reset = None
            if reset is not None and reset > now:
                self._set_limit(
                    "weekly" if classify_window(reset) == "weekly" else "primary",
                    reset)
            elif (e.goal_status == "usage_limited" and raw is not None
                  and (raw.secondary.used_percent or 0) >= 99
                  and raw.secondary.resets_at):
                # goal rows carry no reset time; only extend the limit when
                # the snapshot itself corroborates exhaustion
                self._set_limit(
                    "weekly",
                    datetime.fromtimestamp(raw.secondary.resets_at).astimezone())

    def _effective_snapshot(self, snap: QuotaSnapshot | None) -> QuotaSnapshot | None:
        """Snapshot with first-hand evidence applied (never mutates raw).

        Planning, the reset-card gate and the panel see the window that an
        interruption proved empty as 100% (ring + ETAs follow); sampling
        and reset detection keep using the raw numbers.
        """
        if snap is None:
            return None
        lim = self._active_limit()
        if lim is None:
            return snap
        window = lim[0]
        w = snap.primary if window == "primary" else snap.secondary
        if w.used_percent is not None and w.used_percent >= 100:
            return snap
        import copy
        eff = copy.copy(snap)
        eff.primary = copy.copy(snap.primary)
        eff.secondary = copy.copy(snap.secondary)
        if window == "primary":
            eff.primary.used_percent = 100
        else:
            eff.secondary.used_percent = 100
        return eff

    def _log_announcement(self, ann: dict | None) -> None:
        """Maintain a rolling 48h window over the merged timelines.

        Entries carry each post's own publication time and X id when known.
        Posts seen by an earlier sync stay in the window while still inside
        48h: a transient source outage must not shrink the visible history,
        and sources rotate their own timelines. Duplicates are dropped by id
        and by normalized text (fresh text wins). When no source yields
        posts, the stored log is left untouched — never append fetch-time
        entries.
        """
        try:
            fresh = [p for p in ((ann or {}).get("posts") or [])
                     if _post_age_hours(p.get("at", "")) <= 48]
            if not fresh:
                return
            fresh.sort(key=lambda q: q.get("at", ""))
            normalized = [{"at": q["at"], "text": q["text"],
                           "kind": q.get("kind") or "post",
                           "key": q.get("id") or q["at"]}
                          for q in fresh]
            from .announcements import _text_key
            seen_keys = {e["key"] for e in normalized}
            seen_text = {_text_key(e["text"]) for e in normalized}
            kept = []
            for e in (self.state.news_log or []):
                at = e.get("at", "")
                if not at or _post_age_hours(at) > 48:
                    continue
                if (e.get("key") or at) in seen_keys:
                    continue
                if _text_key(e.get("text", "")) in seen_text:
                    continue
                kept.append(e)
            combined = kept + normalized
            combined.sort(key=lambda q: q.get("at", ""))
            combined = combined[-200:]
            st = self.state
            if st.news_log != combined:
                st.news_log = combined
                save_state(st)
                self._state_mtime = os.path.getmtime(st.state_path)
        except Exception:
            pass

    def _track_weekly_ratio(self) -> None:
        """Maintain the within-block primary/weekly pair behind ``t``.

        The weekly quota accumulates across 5h blocks, so the burn ratio is
        measurable only inside one block: a block's weekly growth is
        compared with the primary burned in that same block, never across a
        refill or a weekly reset. Completed pairs are pooled; the open
        window's baseline travels in the persisted state so a restart
        neither loses it nor fabricates a window from a cross-block delta.
        """
        from .usage import WINDOW_EPOCH_TOLERANCE
        snap = self._snapshot
        st = self.state
        if snap is None or st is None:
            return
        p = snap.primary.used_percent
        s = snap.secondary.used_percent
        b = snap.primary.resets_at
        if p is None or s is None or b is None:
            return
        plan = snap.plan_type
        if plan is not None and st.weekly_ratio_plan not in (None, plan):
            log.info("plan changed %s -> %s: weekly ratio pool cleared",
                     st.weekly_ratio_plan, plan)
            self._on_identity_switch()
            st.weekly_ratio_windows = []
            st.weekly_ratio_b = None
            st.weekly_ratio_p0 = st.weekly_ratio_s0 = None
            st.weekly_ratio_p1 = st.weekly_ratio_s1 = None
            st.last_weekly_eta = None
        if plan is not None:
            st.weekly_ratio_plan = plan
        b0 = st.weekly_ratio_b
        if b0 is None:
            self._start_ratio_window(b, p, s)
            return
        new_window = abs(b - b0) > WINDOW_EPOCH_TOLERANCE
        primary_drop = (st.weekly_ratio_p1 is not None
                        and st.weekly_ratio_p1 - p >= 10)
        weekly_drop = (st.weekly_ratio_s1 is not None
                       and st.weekly_ratio_s1 - s >= 10)
        if not (new_window or primary_drop or weekly_drop):
            st.weekly_ratio_p1 = p
            st.weekly_ratio_s1 = s
            return
        # a mid-block weekly reset poisons the pair (the weekly delta goes
        # negative); anything with a primary refill is a completed block
        if not weekly_drop or new_window or primary_drop:
            self._close_ratio_window()
        if weekly_drop:
            st.last_weekly_eta = None
        self._start_ratio_window(b, p, s)
        save_state(st)
        self._state_mtime = os.path.getmtime(st.state_path)

    def _start_ratio_window(self, b: int, p: int, s: int) -> None:
        st = self.state
        st.weekly_ratio_b = int(b)
        st.weekly_ratio_p0 = st.weekly_ratio_p1 = int(p)
        st.weekly_ratio_s0 = st.weekly_ratio_s1 = int(s)

    def _close_ratio_window(self) -> None:
        st = self.state
        if None in (st.weekly_ratio_b, st.weekly_ratio_p0,
                    st.weekly_ratio_s0, st.weekly_ratio_p1,
                    st.weekly_ratio_s1):
            return
        dp = st.weekly_ratio_p1 - st.weekly_ratio_p0
        ds = st.weekly_ratio_s1 - st.weekly_ratio_s0
        if dp < 10 or ds <= 0:
            return
        st.weekly_ratio_windows.append({"b": int(st.weekly_ratio_b),
                                        "dp": int(dp), "ds": int(ds)})
        cutoff = int(time.time() - 30 * 86400)
        st.weekly_ratio_windows = [
            w for w in st.weekly_ratio_windows
            if w.get("b", 0) >= cutoff][-40:]
        log.info("weekly ratio window closed: dP=%d dS=%d (t=%.4f)",
                 dp, ds, ds / dp)

    def _record_reset_events(self) -> None:
        """Record quota windows ACTUALLY resetting (used% big drop).

        The panel shows these as observed landing times, distinct from the
        tracker site's announcements (which are forecasts/global data).
        The previous percentages live in the PERSISTED state: a daemon
        restart must not blind the detector to a reset that happened
        across it (that is exactly how the weekly reset went unrecorded).
        """
        try:
            snap = self._snapshot
            if snap is None:
                return
            st = self.state
            prev_p, prev_s = st.prev_primary_pct, st.prev_secondary_pct
            cur_p, cur_s = snap.primary.used_percent, snap.secondary.used_percent
            now_iso = _now().isoformat(timespec="seconds")
            events = []
            exhausted_changed = False
            if prev_p is not None and cur_p is not None and prev_p - cur_p >= 10:
                events.append({"kind": "primary", "at": now_iso})
            if prev_s is not None and cur_s is not None and prev_s - cur_s >= 10:
                events.append({"kind": "weekly", "at": now_iso})
            if cur_p is not None:
                st.prev_primary_pct = cur_p
                if (prev_p is not None and prev_p < 100 and cur_p >= 100):
                    self._log_event("exhausted_primary",
                                    "5h 额度耗尽（100%）",
                                    "5h window exhausted (100%)")
            if cur_s is not None:
                st.prev_secondary_pct = cur_s
                if cur_s >= 100:
                    # only a climb we actually saw says when it ran dry; a
                    # daemon that starts (or upgrades) while already
                    # exhausted has no timestamp and must not claim "now"
                    if (prev_s is not None and prev_s < 100
                            and not st.secondary_exhausted_at):
                        st.secondary_exhausted_at = now_iso
                        exhausted_changed = True
                        self._log_event("exhausted_weekly",
                                        "周额度耗尽（100%）",
                                        "Weekly quota exhausted (100%)")
                elif st.secondary_exhausted_at:
                    st.secondary_exhausted_at = None
                    exhausted_changed = True
            if events:
                st.reset_events = (st.reset_events or [])[-19:] + events
                for ev in events:
                    log.info("reset observed: %s window rolled over at %s",
                             ev["kind"], ev["at"])
                    if ev["kind"] == "weekly":
                        self._log_event("reset_weekly", "周窗口已重置",
                                        "Weekly window reset")
                    else:
                        self._log_event("reset_primary", "5h 窗口已重置",
                                        "5h window reset")
                    # the window really rolled: its interruption evidence is
                    # spent, snapshots are authoritative again
                    self._clear_limit(ev["kind"])
                    # Otherwise the next poll restores this same block from
                    # the failed turn, even after an early manual refill.
                    from .timeparse import classify_window
                    for t in st.threads.values():
                        if not t.last_reset_at or t.last_kind not in (
                                "usage_primary", "usage_weekly", "goal_limited"):
                            continue
                        try:
                            reset = datetime.fromisoformat(t.last_reset_at)
                        except ValueError:
                            continue
                        window = ("weekly" if t.last_kind == "usage_weekly"
                                  else classify_window(reset))
                        if window == ev["kind"]:
                            t.last_reset_at = None
            if events or exhausted_changed or cur_p is not None or cur_s is not None:
                # persist moved baselines and exhaustion state even without
                # a rollover event
                save_state(st)
                self._state_mtime = os.path.getmtime(st.state_path)
        except Exception:
            pass

    def _effective_thread_config(self, thread_id: str, t) -> dict:
        """Config [threads] merged with state-level control-UI overrides."""
        tc = dict(thread_config(self.cfg, thread_id))
        if t is not None:
            if t.guard_weekly is not None:
                tc["weekly_resume"] = t.guard_weekly
            if t.guard_model:
                tc["model"] = t.guard_model
            if t.guard_effort:
                tc["reasoning_effort"] = t.guard_effort
            if t.guard_prompt:
                tc["prompt"] = t.guard_prompt
            if t.guard_reset_card is not None:
                tc["reset_card"] = t.guard_reset_card
        return tc

    def _sync_external_edits(self, force: bool = False) -> None:
        """Pick up pause/unwatch/watch edits made via the CLI while running."""
        try:
            mtime = os.path.getmtime(self.state_path)
        except OSError:
            return
        if not force and mtime <= self._state_mtime:
            return
        self._state_mtime = mtime
        try:
            fresh = load_state(self.state_path)
        except Exception:
            return
        st = self.state
        st.paused = fresh.paused
        for tid, ts in fresh.threads.items():
            cur = st.threads.get(tid)
            if cur is None:
                st.threads[tid] = ts
            else:
                cur.excluded = ts.excluded
                cur.idle_closed = ts.idle_closed
                if ts.manual and not cur.manual:
                    # explicit re-arm via the CLI: retry from a clean slate
                    cur.fail_streak = 0
                    cur.overload_streak = 0
                    cur.next_wake_iso = None
                    cur.phase = "watching"
                    cur.phase_reason = ""
                    cur.phase_at = None
                    cur.phase_turn_id = None
                    cur.resume_floor_turn_id = None
                    cur.resume_floor_open = False
                    cur.delivered_turn_id = None
                elif (not ts.tracked and not ts.manual
                      and (cur.tracked or cur.manual)):
                    # external unwatch: the user turned guarding off
                    cur.phase = ""
                    cur.phase_reason = ""
                    cur.phase_at = None
                    cur.phase_turn_id = None
                cur.manual = ts.manual
                cur.guard_weekly = ts.guard_weekly
                cur.guard_model = ts.guard_model
                cur.guard_effort = ts.guard_effort
                cur.guard_prompt = ts.guard_prompt
                cur.guard_reset_card = ts.guard_reset_card
                cur.priority = ts.priority
                if not ts.tracked and cur.tracked:
                    log.info("unwatched %s via CLI", tid[:8])
                cur.tracked = ts.tracked

    # -------------------------------------------------------------- resumes

    def _launch_resume(self, thread_id: str, t, decision, info) -> bool:
        """Returns True when the resume was submitted (the priority gate
        treats a submitted resume as an active high-priority task)."""
        if self._update_started or t.excluded or t.idle_closed:
            return False
        # send-time recheck: an interruption may have established a window
        # limit while this decision was being made
        lim = self._active_limit()
        if lim is not None:
            window, until = lim
            log.info("%s resume deferred: %s window empty until %s "
                     "(interruption evidence)", thread_id[:8], window,
                     until.isoformat(timespec="seconds"))
            t.next_wake_iso = until.isoformat()
            return False
        with self._inflight_lock:
            if thread_id in self._inflight:
                log.debug("%s resume already in flight", thread_id[:8])
                return False
            self._inflight[thread_id] = time.monotonic()
        g = self.cfg["general"]
        if decision.kind == "server_overloaded":
            # a capacity outage can last hours; the exponential backoff in
            # the planner paces these retries. Charging them to the daily
            # resume budgets would silently end guarding for the rest of the
            # day while the model pool is still full.
            t.total_resumes += 1
        elif not self.state.bump_global_counter(_today(), g["max_resumes_per_day"]):
            log.warning("global daily resume cap reached; not resuming %s",
                        thread_id[:8])
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)
            return False
        elif not t.bump_resume_counter(_today(), self._thread_cap(thread_id)):
            log.warning("per-thread daily cap reached for %s", thread_id[:8])
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)
            return False
        t.last_resume_iso = _now().isoformat()
        log.info("resuming %s (%s, model=%s effort=%s mode=%s)", thread_id[:8],
                 decision.reason, decision.model, decision.reasoning_effort,
                 decision.mode)
        self._resume_pool.submit(self._do_resume, thread_id, decision)
        return True

    def _priority_of(self, thread_id: str, t=None, tc=None) -> int:
        """Scheduling priority, 0 = highest.

        Panel/state override wins over the config [threads] value; the
        default is 0, so unconfigured conversations behave exactly as
        before (everything resumes together).
        """
        if t is None:
            t = self.state.threads.get(thread_id)
        if t is not None and t.priority is not None:
            return max(0, int(t.priority))
        if tc is None:
            tc = self._effective_thread_config(thread_id, t)
        prio = tc.get("priority")
        return max(0, int(prio)) if prio is not None else 0

    def _wake_in_future(self, t) -> bool:
        if not t.next_wake_iso:
            return False
        try:
            return datetime.fromisoformat(t.next_wake_iso) > _now()
        except ValueError:
            return False

    def _launch_jobs(self, jobs, busy) -> None:
        """Launch due work through the priority gate.

        Same priority launches together; while a higher-priority guarded
        conversation is running (live turn, in-flight resume, or a resume
        submitted earlier in this tick) lower priorities wait. Only work
        actually RUNNING gates: a high-priority thread waiting on its quota
        must not starve the rest.
        """
        active: set[int] = set()
        with self._inflight_lock:
            inflight = set(self._inflight)
        for tid in busy | inflight:
            th = self.state.threads.get(tid)
            if th is not None and (th.tracked or th.manual):
                active.add(self._priority_of(tid, th))
        gate = min(active) if active else None

        for prio, kind, thread_id, t, decision, info, stopped in sorted(
                jobs, key=lambda j: (j[0], j[1])):
            if gate is not None and prio > gate:
                log.info("%s (P%d) held back: higher-priority guard P%d "
                         "is active", thread_id[:8], prio, gate)
                continue
            if kind == 0:
                ok = self._launch_resume(thread_id, t, decision, info)
            else:
                ok = self._launch_continue(thread_id, t, stopped)
            if ok:
                gate = prio if gate is None else min(gate, prio)

    def _launch_continue(self, thread_id: str, t, stopped) -> bool:
        """Continue a stopped turn like the app's Continue button would.

        Stop button / app quit mid-turn leaves the newest turn
        ``interrupted``; the app then shows Continue (play) instead of
        Send. We never inject a prompt there -- only thread/resume +
        turn/start with an empty input, which is the protocol twin of
        that button.
        """
        if self._update_started or t.excluded or t.idle_closed:
            return False
        lim = self._active_limit()
        if lim is not None:
            return False
        with self._inflight_lock:
            if thread_id in self._inflight:
                return False
            self._inflight[thread_id] = time.monotonic()
        g = self.cfg["general"]
        if not self.state.bump_global_counter(_today(),
                                              g["max_resumes_per_day"]):
            log.warning("global daily resume cap reached; not continuing %s",
                        thread_id[:8])
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)
            return False
        if not t.bump_resume_counter(_today(), self._thread_cap(thread_id)):
            log.warning("per-thread daily cap reached for %s", thread_id[:8])
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)
            return False
        t.continued_turn_id = stopped.turn_id
        t.last_resume_iso = _now().isoformat()
        log.info("continuing stopped turn %s of %s",
                 stopped.turn_id[:8], thread_id[:8])
        self._resume_pool.submit(self._do_continue, thread_id, stopped.turn_id)
        return True

    def _do_continue(self, thread_id: str, turn_id: str) -> None:
        try:
            t = self.state.thread(thread_id)
            if t.excluded or t.idle_closed:
                return
            if self.cfg["general"]["dry_run"]:
                log.info("[dry-run] would continue stopped turn %s of %s",
                         turn_id[:8], thread_id[:8])
                t.append_history({"at": _now().isoformat(),
                                  "kind": "dry_run_skipped", "ok": None})
                t.last_outcome = "dry_run_skipped"
                save_state(self.state)
                return
            lim = self._active_limit()
            if lim is not None:
                window, until = lim
                log.info("%s continue deferred in worker: %s window empty "
                         "until %s", thread_id[:8], window,
                         until.isoformat(timespec="seconds"))
                t.next_wake_iso = until.isoformat()
                save_state(self.state)
                return
            from .ratelimits import TurnBusyError, turn_continue
            self._capture_resume_floor(thread_id, t)
            try:
                # no model/effort override: the app's Continue button keeps
                # the conversation's own settings, and so do we
                turn_continue(self.codex_bin, thread_id)
            except TurnBusyError as e:
                # the app owns the thread: click its own Continue button
                if self._uia_turn_continue(thread_id, turn_id, t):
                    return
                t.last_outcome = "writer_busy"
                t.next_wake_iso = (_now() + timedelta(
                    seconds=RETRY_BACKOFF_CAP_SEC)).isoformat()
                self._refund_resume_budget(t)
                log.info("continue %s has an active writer (app owns it); "
                         "recheck in 3 min", thread_id[:8])
                save_state(self.state)
                return
            except (RateLimitError, OSError) as e:
                outcome = classify_output(1, str(e), "")
                if outcome.kind in ("usage_limit", "overloaded"):
                    # quota/capacity is not this turn's failure: route it
                    # through the regular interruption bookkeeping so the
                    # window evidence and backoff stay consistent
                    self._record(thread_id, outcome, None)
                else:
                    spawn = _is_spawn_error(e)
                    if not spawn:
                        t.continue_fails += 1
                    t.last_error = "continue_error"
                    entry = {"at": _now().isoformat(),
                             "kind": "continue_error", "ok": False,
                             "error_tail": str(e)[:400]}
                    if spawn:
                        entry["spawn_error"] = True
                    t.append_history(entry)
                    t.next_wake_iso = (_now() + timedelta(
                        seconds=RETRY_BACKOFF_CAP_SEC)).isoformat()
                    if spawn:
                        log.warning("continue %s could not spawn codex "
                                    "(%s); not counted as a thread failure, "
                                    "retrying in 3 min", thread_id[:8], e)
                    else:
                        log.warning("continue %s failed (%s); retrying in "
                                    "3 min", thread_id[:8], e)
                    save_state(self.state)
                return
            self._record(thread_id, ResumeOutcome(ok=True, kind="continued",
                                                  exit_code=0), None)
            log.info("continued stopped turn %s of %s",
                     turn_id[:8], thread_id[:8])
        except Exception:
            log.exception("continue worker crashed for %s", thread_id)
        finally:
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)

    def _uia_turn_continue(self, thread_id: str, turn_id: str, t) -> bool:
        """Writer held by the app: click its own Continue button (UIA).

        Fires only when exactly one guarded non-goal thread has a stopped
        turn, so the visible button cannot belong to a different
        conversation. Success is VERIFIED by the interrupted turn actually
        losing its ``interrupted`` status.
        """
        if not self.cfg["general"].get("uia_resume", True):
            return False
        try:
            stopped = CodexState(self.codex_home).stopped_turns()
            cands = [s.thread_id for s in stopped
                     if ((th := self.state.threads.get(s.thread_id))
                         is not None and th.tracked and not th.is_goal)]
            if cands != [thread_id]:
                log.info("uia turn continue skipped: %d stopped candidates "
                         "(ambiguous)", len(cands))
                return False
            from .uia import click_continue
            self._capture_resume_floor(thread_id, t)
            try:
                res = click_continue(["Continue", "继续", "Resume", "恢复"])
            except subprocess.TimeoutExpired:
                log.warning("uia Continue (turn) timed out (app not "
                            "responding); will retry")
                return False
            if not res.get("clicked"):
                log.info("uia Continue (turn) not clickable: %s",
                         res.get("detail"))
                return False
            time.sleep(3)
            still = {s.thread_id: s.turn_id
                     for s in CodexState(self.codex_home).stopped_turns()}
            if still.get(thread_id) == turn_id:
                log.info("uia click did not continue %s; busy",
                         thread_id[:8])
                return False
            t.append_history({"at": _now().isoformat(),
                              "kind": "uia_continue", "ok": True,
                              "detail": str(res.get("detail"))[:200]})
            t.success_resumes += 1
            t.last_outcome = "uia_continue"
            t.continue_fails = 0
            t.fail_streak = 0
            t.next_wake_iso = None
            self._mark_resume_ok(t)
            self._set_phase(t, "running", "")
            log.info("%s continued via the app's own Continue button (%s)",
                     thread_id[:8], res.get("detail"))
            self._play_sound("resume")
            self._notify(thread_id, "uia_continue")
            save_state(self.state)
            return True
        except Exception:
            log.exception("uia turn continue failed")
            return False

    def _thread_cap(self, thread_id: str) -> int:
        tc = thread_config(self.cfg, thread_id)
        settings = merge_settings(self.cfg, tc)
        return settings.per_thread_cap

    def _capacity_model(self, thread_id: str, t,
                        current: str | None) -> str | None:
        """Model for a capacity retry: never the one that just hit capacity.

        The app's own error says "Please try a different model"; walk
        general.fallback_models instead of guessing. With no fallback
        configured the same model is retried after the backoff, which is
        what the app's Retry button does (capacity is often short-lived).
        """
        tried = [m for m in (t.overload_model,) if m]
        if current and current not in tried:
            tried.append(current)
        nxt = pick_fallback_model(self.cfg, tried)
        if not nxt or nxt == current:
            return current
        log.info("%s at capacity on %s; retrying with fallback model %s",
                 thread_id[:8], current or "?", nxt)
        return nxt

    def _do_resume(self, thread_id: str, decision) -> None:
        try:
            r = self.cfg["resume"]
            prompt = decision.prompt or r["prompt_generic"]
            t = self.state.thread(thread_id)
            if t.excluded or t.idle_closed:
                return
            lim = self._active_limit()
            if lim is not None:
                window, until = lim
                log.info("%s resume deferred in worker: %s window empty "
                         "until %s (interruption evidence)", thread_id[:8],
                         window, until.isoformat(timespec="seconds"))
                t.next_wake_iso = until.isoformat()
                save_state(self.state)
                return
            if self.cfg["general"]["dry_run"]:
                log.info("[dry-run] would resume %s (model=%s effort=%s "
                         "mode=%s) prompt=%.80s", thread_id[:8],
                         decision.model, decision.reasoning_effort,
                         decision.mode, prompt)
                t.append_history({"at": _now().isoformat(),
                                  "kind": "dry_run_skipped", "ok": None,
                                  "model": decision.model})
                t.last_outcome = "dry_run_skipped"
                save_state(self.state)
                return
            if t.is_goal:
                # goal threads are ONLY ever continued via the official
                # goal-continue action -- never via injected messages, even
                # if the RPC path fails (retry later instead)
                self._goal_resume(thread_id, t, decision)
                return
            if not self._interruption_still_owns_thread(thread_id, t):
                return
            self._capture_resume_floor(thread_id, t)
            tried: list[str] = []
            model = decision.model
            for attempt in range(
                    max(1, int(self.cfg["general"]["server_overloaded_retries"]) + 1)):
                if decision.mode == "queue":
                    argv = build_queue_command(self.codex_bin, thread_id, prompt)
                else:
                    argv = build_exec_resume_command(
                        self.codex_bin, thread_id, prompt,
                        model=model or "",
                        reasoning_effort=decision.reasoning_effort or "",
                        extra_config=list(r["extra_config"]),
                        codex_extra_args=list(r["codex_extra_args"]))
                if r["probe_first"] and decision.mode != "queue":
                    probe = run_command(
                        build_probe_command(self.codex_bin, thread_id, model=model or ""),
                        timeout=300)
                    if probe.kind == "usage_limit":
                        outcome = probe
                        self._record(thread_id, outcome, model)
                        return
                if t.excluded or t.idle_closed:
                    return
                outcome = run_command(
                    argv, timeout=float(self.cfg["general"]["resume_timeout_sec"]))
                if (outcome.kind == "writer_conflict"
                        and decision.mode != "queue"):
                    # the desktop app (or another session) holds the thread's
                    # writer: deliver through codex queue instead, which goes
                    # via the app's own daemon and preserves thread settings.
                    # Re-check busy first: never inject into a live turn.
                    from .codexenv import CodexState
                    if thread_id in CodexState(self.codex_home).busy_threads():
                        log.info("%s turn went live; skipping queue fallback",
                                 thread_id[:8])
                        self._record(thread_id, ResumeOutcome(
                            ok=False, kind="other_error", exit_code=None,
                            stderr_tail="skipped: turn became live"), model)
                        return
                    log.info("%s writer conflict; falling back to codex queue",
                             thread_id[:8])
                    argv = build_queue_command(self.codex_bin, thread_id, prompt)
                    if t.excluded or t.idle_closed:
                        return
                    outcome = run_command(
                        argv,
                        timeout=float(self.cfg["general"]["resume_timeout_sec"]))
                self._record(thread_id, outcome, model)
                if outcome.kind != "overloaded":
                    return
                if model:
                    tried.append(model)
                nxt = pick_fallback_model(self.cfg, tried)
                if nxt is None:
                    return
                log.info("%s overloaded; retrying with fallback model %s",
                         thread_id[:8], nxt)
                model = nxt
                time.sleep(min(60, self.cfg["general"]["server_overloaded_cooldown_sec"]))
        except Exception:
            log.exception("resume worker crashed for %s", thread_id)
        finally:
            with self._inflight_lock:
                self._inflight.pop(thread_id, None)

    def _goal_resume(self, thread_id: str, t, decision) -> bool:
        """Resume a parked goal like the app's Continue button.

        Preconditions re-verified at send time: the goal must still be
        parked by a usage/budget limit (not running, not user-paused) and
        the thread must not have a live turn. Then: optional per-resume
        model/effort via thread/settings/update, then
        thread/goal/set {status: active, origin: user}. No message is ever
        injected. Always returns True: goal threads never fall back to the
        exec/queue message path (failures retry later instead).
        """
        from .codexenv import CodexState
        from .ratelimits import goal_continue, RateLimitError, GoalBusyError
        try:
            floor = float(self.cfg["general"]["server_overloaded_cooldown_sec"])
            last = t.history[-1] if t.history else None
            if isinstance(last, dict) and last.get("at"):
                try:
                    from datetime import datetime as _dt
                    age = (_now() - _dt.fromisoformat(last["at"])).total_seconds()
                    if age < floor and last.get("kind") in (
                            "goal_continue", "uia_continue",
                            "goal_continue_error"):
                        t.next_wake_iso = (_dt.fromisoformat(last["at"])
                                           + timedelta(seconds=floor)
                                           ).isoformat()
                        save_state(self.state)
                        return True
                except ValueError:
                    pass
            goals = {g["thread_id"]: g["status"]
                     for g in CodexState(self.codex_home).goals()}
            status = goals.get(thread_id)
            if status not in ("usage_limited", "budget_limited", "blocked"):
                log.info("goal %s state is %r (running/paused/done); "
                         "not touching it", thread_id[:8], status)
                t.last_kind = ""
                t.overload_streak = 0
                t.overload_model = None
                t.next_wake_iso = None
                save_state(self.state)
                return True
            if thread_id in CodexState(self.codex_home).busy_threads():
                log.info("goal %s has a live turn; deferring", thread_id[:8])
                t.next_wake_iso = (_now() + timedelta(
                    seconds=self.cfg["general"]["poll_interval_sec"])).isoformat()
                save_state(self.state)
                return True
            self._capture_resume_floor(thread_id, t)
            if t.excluded or t.idle_closed:
                return False
            result = goal_continue(self.codex_bin, thread_id,
                                   model=decision.model,
                                   effort=decision.reasoning_effort)
            new_status = (result.get("goal") or {}).get("status")
            entry = {"at": _now().isoformat(), "kind": "goal_continue",
                     "ok": True, "model": decision.model,
                     "effort": decision.reasoning_effort,
                     "goal_status": new_status}
            t.append_history(entry)
            t.success_resumes += 1
            t.last_outcome = "goal_continue"
            t.fail_streak = 0
            if t.last_kind == "server_overloaded":
                # a capacity re-arm does not prove capacity cleared: keep the
                # thread planned (with backoff) so a re-park retries again
                # instead of being re-armed as a fresh quota wait
                t.overload_model = decision.model or t.overload_model
            else:
                t.last_kind = ""      # handed back to the goal engine
            t.next_wake_iso = None
            getattr(self, "_goal_busy_backoff", {}).pop(thread_id, None)
            self._mark_resume_ok(t)
            self._set_phase(t, "running", "goal")
            log.info("goal %s continued via thread/goal/set (status=%s, "
                     "model=%s effort=%s)", thread_id[:8], new_status,
                     decision.model, decision.reasoning_effort)
            self._play_sound("resume")
            self._notify(thread_id, "goal_continue")
            save_state(self.state)
            return True
        except GoalBusyError:
            # the app owns the thread: the ONLY safe move left is clicking
            # the app's own Continue button (user-approved UI automation)
            if self._uia_goal_continue(thread_id, t):
                return True
            # stand down quietly. Back off 1m, 2m, then every 3 min (cap)
            # so a held writer does not keep spawning app-servers every poll.
            bo = getattr(self, "_goal_busy_backoff", None)
            if bo is None:
                bo = self._goal_busy_backoff = {}
            prev = bo.get(thread_id, 0)
            wait = 60 if prev < 60 else min(RETRY_BACKOFF_CAP_SEC, prev * 2)
            bo[thread_id] = wait
            t.last_outcome = "writer_busy"
            t.next_wake_iso = (_now() + timedelta(seconds=wait)).isoformat()
            self._refund_resume_budget(t)
            log.info("goal %s has an active writer (app owns it); "
                     "standing down, rechecking in %d min", thread_id[:8],
                     wait // 60)
            save_state(self.state)
            return True
        except (RateLimitError, OSError) as e:
            spawn = _is_spawn_error(e)
            if not spawn:
                t.fail_streak += 1
            t.last_error = "goal_continue"
            entry = {"at": _now().isoformat(),
                     "kind": "goal_continue_error", "ok": False,
                     "error_tail": str(e)[:400]}
            if spawn:
                entry["spawn_error"] = True
            t.append_history(entry)
            t.next_wake_iso = (_now() + timedelta(
                seconds=RETRY_BACKOFF_CAP_SEC)).isoformat()
            if spawn:
                log.warning("goal continue %s could not spawn codex (%s); "
                            "not counted as a thread failure, retrying in "
                            "3 min", thread_id[:8], e)
            else:
                log.warning("goal continue %s failed (%s); NO message "
                            "fallback for goal threads, retrying in 3 min",
                            thread_id[:8], e)
            save_state(self.state)
            return True   # handled: caller must not fall back to exec/queue

    def _uia_goal_continue(self, thread_id: str, t) -> bool:
        """Writer held by the app: click its own Continue button (UIA).

        Only fires when exactly ONE goal is usage/budget-limited, so the
        visible button cannot belong to a different goal. Success is
        VERIFIED by the goal status actually flipping; a click that changes
        nothing is treated as busy, not as a resume.
        """
        if not self.cfg["general"].get("uia_resume", True):
            return False
        try:
            from .codexenv import CodexState
            goals = CodexState(self.codex_home).goals()
            limited = [g["thread_id"] for g in goals
                       if g.get("status") in ("usage_limited", "budget_limited",
                                              "blocked")
                       and ((th := self.state.threads.get(g["thread_id"]))
                            is not None and (th.tracked or th.manual))]
            if limited != [thread_id]:
                log.info("uia resume skipped: %d guarded limited goals "
                         "(ambiguous)", len(limited))
                return False
            from .uia import click_continue
            self._capture_resume_floor(thread_id, t)
            try:
                res = click_continue()
            except subprocess.TimeoutExpired:
                log.warning("uia goal Continue timed out (app not "
                            "responding); will retry")
                return False
            if not res.get("clicked"):
                log.info("uia Continue not clickable: %s", res.get("detail"))
                return False
            time.sleep(3)
            after = {g["thread_id"]: g.get("status")
                     for g in CodexState(self.codex_home).goals()}
            status = after.get(thread_id)
            if status in ("usage_limited", "budget_limited", "blocked"):
                wrong = [t for t in limited if t != thread_id
                         and after.get(t) not in
                         ("usage_limited", "budget_limited", "blocked")]
                if wrong:
                    log.warning("uia click resumed a different goal (%s); "
                                "the visible conversation was not the target",
                                ", ".join(t[:8] for t in wrong))
                log.info("uia click did not flip goal %s (%s); busy",
                         thread_id[:8], status)
                return False
            t.append_history({"at": _now().isoformat(), "kind": "uia_continue",
                              "ok": True, "detail": str(res.get("detail"))[:200]})
            t.success_resumes += 1
            t.last_outcome = "uia_continue"
            t.fail_streak = 0
            if t.last_kind != "server_overloaded":
                t.last_kind = ""
            t.next_wake_iso = None
            getattr(self, "_goal_busy_backoff", {}).pop(thread_id, None)
            self._mark_resume_ok(t)
            self._set_phase(t, "running", "goal")
            log.info("goal %s resumed via the app's own Continue button (%s)",
                     thread_id[:8], res.get("detail"))
            self._play_sound("resume")
            self._notify(thread_id, "uia_continue")
            save_state(self.state)
            return True
        except Exception:
            log.exception("uia continue failed")
            return False

    def _record(self, thread_id: str, outcome: ResumeOutcome, model: str | None) -> None:
        t = self.state.thread(thread_id)
        entry = {
            "at": _now().isoformat(), "kind": outcome.kind,
            "ok": outcome.ok, "exit_code": outcome.exit_code,
            "model": model, "duration_sec": round(outcome.duration_sec, 1),
            "reset_at": outcome.reset_at_iso,
            "error_tail": (outcome.stderr_tail or outcome.stdout_tail)[-400:],
        }
        t.append_history(entry)
        t.last_outcome = outcome.kind
        if outcome.ok:
            t.success_resumes += 1
            t.fail_streak = 0
            t.overload_streak = 0
            t.overload_model = None
            t.last_kind = ""            # interruption handled
            t.last_reset_at = None
            t.next_wake_iso = None
            try:
                from .codexenv import CodexState
                lt = CodexState(self.codex_home).latest_turn(thread_id)
            except Exception:
                lt = None
            self._note_delivery(t, lt, None)
            if (t.delivered_turn_id is not None and lt is not None
                    and lt.turn_id == t.delivered_turn_id):
                self._set_phase(t, "delivered", "", lt.turn_id)
            else:
                self._set_phase(t, "watching", "")
            self._play_sound("resume")
            log.info("resume %s -> success (%.0fs)", thread_id[:8],
                     outcome.duration_sec)
        else:
            t.last_error = outcome.kind
            if outcome.kind != "overloaded":
                # capacity retries keep the floor (the same delivery is
                # still pending); a terminal failure must not let an
                # unrelated later turn look like the guard's delivery
                t.resume_floor_turn_id = None
                t.resume_floor_open = False
            if outcome.kind == "writer_conflict":
                # contention with the desktop app, not a real failure:
                # retry later without counting toward the park threshold
                t.next_wake_iso = (_now() + timedelta(
                    seconds=RETRY_BACKOFF_CAP_SEC)).isoformat()
                log.warning("resume %s -> writer conflict (app holds thread); "
                            "recheck in 3 min", thread_id[:8])
                self._notify(thread_id, "writer_conflict")
                save_state(self.state)
                return
            if outcome.kind == "overloaded":
                # capacity is external and transient: it must not consume
                # the failure budget that parks a thread. Remember which
                # model hit it so the next retry rotates the fallback chain.
                t.last_kind = "server_overloaded"
                t.overload_model = model or t.overload_model
                t.next_wake_iso = (_now() + timedelta(seconds=min(
                    RETRY_BACKOFF_CAP_SEC,
                    float(self.cfg["general"]["server_overloaded_cooldown_sec"])
                ))).isoformat()
                log.warning("resume %s -> model at capacity (model=%s); "
                            "retrying later", thread_id[:8], model or "?")
            else:
                t.fail_streak += 1
                if outcome.kind == "usage_limit":
                    from .timeparse import classify_window
                    reset = None
                    if outcome.reset_at_iso:
                        try:
                            reset = datetime.fromisoformat(outcome.reset_at_iso)
                        except ValueError:
                            reset = None
                    if reset is None or reset <= _now():
                        # the attempt just failed on quota: treat the window as
                        # empty even when the message carried no usable clock
                        reset = _now() + timedelta(minutes=15)
                    window = ("weekly" if classify_window(reset) == "weekly"
                              else "primary")
                    self._set_limit(window, reset)
                    t.last_kind = ("usage_weekly" if window == "weekly"
                                   else "usage_primary")
                    t.last_reset_at = reset.isoformat()
                log.warning("resume %s -> %s%s", thread_id[:8], outcome.kind,
                            (" (reset %s)" % outcome.reset_at_iso)
                            if outcome.reset_at_iso else "")
        self._notify(thread_id, outcome.kind,
                     outcome.stderr_tail or outcome.stdout_tail)
        save_state(self.state)

    def _play_sound(self, kind: str) -> None:
        snd = self.cfg.get("sound") or {}
        if not snd.get("enabled", True):
            return
        spec = str(snd.get(kind) or "")
        if not spec:
            return
        from .sound import play
        play(spec)

    def _alert_quota_interrupt(self) -> None:
        """Chime once per quota interruption burst (several threads can be
        parked by the same empty window in one tick)."""
        now = time.monotonic()
        last = getattr(self, "_sound_last", None)
        if last is None:
            last = self._sound_last = {}
        if now - last.get("interrupt", 0.0) < 120:
            return
        last["interrupt"] = now
        self._play_sound("interrupt")

    def _notify(self, thread_id: str, kind: str, detail: str = "") -> None:
        cmd = self.cfg["general"]["notify_command"]
        if not cmd:
            return
        # detail carries model/CLI output and lands in a user shell command
        detail = re.sub(r'[\x00-\x1f\x7f"\'&|<>^%`$\\]', " ", detail[:200])
        sub = (cmd.replace("{event}", "resume_" + kind)
                  .replace("{thread_id}", thread_id)
                  .replace("{reason}", kind)
                  .replace("{detail}", detail))
        try:
            subprocess.run(sub, shell=True, timeout=30,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        except Exception as e:
            log.warning("notify_command failed: %s", e)

    def _reap_finished_resumes(self) -> None:   # placeholder for future stats
        pass


def main_daemon(once: bool = False, config_path: str | None = None,
                verbose: bool = False) -> int:
    cfg = None
    try:
        cfg = load_config(config_path)
        return Daemon(cfg).run(once=once)
    except Exception as exc:
        # pythonw has no stderr. Record frames without arguments, locals,
        # exception messages or source lines, which can contain credentials.
        code = 2 if isinstance(exc, ConfigError) else 1
        if code == 2:
            print("config error: %s" % exc, flush=True)
        try:
            root = resolve_state_dir(cfg) if cfg else default_state_dir()
            os.makedirs(root, exist_ok=True)
            with open(os.path.join(root, "daemon.log"), "a", encoding="utf-8") as f:
                f.write(f"{_now().isoformat()} FATAL exit={code} {_trace(exc)}\n")
        except OSError:
            pass
        return code
