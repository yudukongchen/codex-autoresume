"""Persistent watcher state (atomic JSON) and single-instance lock."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any

# Serialize guard transitions from the poll loop and panel request threads.
GUARD_LOCK = threading.RLock()
STATE_VERSION = 1
LOCK_STALE_SEC = 600


class StateError(Exception):
    pass


@dataclass
class ThreadState:
    tracked: bool = False
    manual: bool = False  # armed for the full guard, including the quota hook
    excluded: bool = False
    idle_closed: bool = False
    auto_turn_id: str | None = None
    last_task_at: float = 0.0
    # None = open, 0 = low quota without a known reset time.
    reserve_until: int | None = None
    reserve_sample_at: float = 0.0  # newest low reading, including across restarts
    is_goal: bool = False
    # per-thread overrides set from the control UI (state-level; merged over
    # config threads table)
    guard_weekly: bool | None = None
    guard_model: str | None = None
    guard_effort: str | None = None
    # custom continue prompt for non-goal threads (None = config default)
    guard_prompt: str | None = None
    # allow auto-consuming an official reset credit when the weekly window
    # is exhausted (financial-ish action: strictly opt-in per thread)
    guard_reset_card: bool | None = None
    # scheduling priority: 0 = highest. Same priority resumes together; a
    # lower priority waits while a higher-priority guarded task is running.
    # None = use config [threads] value (or the default 0).
    priority: int | None = None
    # newest interrupted turn we tried to continue (user pressed Stop, app
    # quit) and how many consecutive attempts failed for that same turn
    continued_turn_id: str | None = None
    continue_fails: int = 0
    last_kind: str = ""                 # last interruption kind
    # newest turn whose interruption the guard has already taken as the
    # cause; a different (newer) turn is a new interruption, and a newest
    # turn that is no longer failed means the evidence is obsolete
    last_turn_id: str | None = None
    last_reset_at: str | None = None    # ISO
    next_wake_iso: str | None = None
    last_resume_iso: str | None = None
    # capacity ("Selected model is at capacity") retry bookkeeping: the model
    # that hit capacity last and how many consecutive hits we have seen
    # (drives the planner's exponential backoff)
    overload_model: str | None = None
    overload_streak: int = 0
    resume_count_today: int = 0
    resume_count_day: str = ""          # YYYY-MM-DD bucket
    total_resumes: int = 0             # attempts (budget cap counter)
    success_resumes: int = 0           # resumes that actually continued work
    fail_streak: int = 0
    last_outcome: str = ""
    last_error: str = ""
    # guard lifecycle shown as one pill in the panel:
    #   watching | waiting | running | delivered | stage | completed |
    #   paused | stopped ("" / not tracked = guard off)
    # Derived from authoritative DB state every tick; persisted so a
    # transition (goal complete -> delivered -> new turn) is not lost
    # between polls.
    phase: str = ""
    phase_reason: str = ""
    phase_at: str | None = None
    phase_turn_id: str | None = None
    # newest turn when the guard last launched/clicked a resume; the first
    # completed turn after it proves the delivery. A floor turn that was
    # still unfinished at capture (failed/interrupted/inProgress) counts
    # when it completes itself -- Continue may finish the same turn in
    # place instead of appending a new one. Goal status remains the ONLY
    # authoritative completion signal.
    resume_floor_turn_id: str | None = None
    resume_floor_open: bool = False
    delivered_turn_id: str | None = None
    # a resume was just confirmed but the app may not have written the live
    # turn / flipped the goal row yet: keep the panel on "running" until this
    # time instead of flapping back to "waiting" (ISO; None = no grace)
    resume_ok_until: str | None = None
    # panel ordering: pinned cards first. ui_order is the last visual rank;
    # ui_order_at marks a manual move and freezes this card's slot for
    # ORDER_HOLD_SECONDS, after which the group follows recency again.
    ui_pin: bool = False
    ui_order: int | None = None
    ui_order_at: float | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def append_history(self, entry: dict[str, Any], keep: int = 50) -> None:
        self.history.append(entry)
        if len(self.history) > keep:
            self.history = self.history[-keep:]

    def bump_resume_counter(self, day: str, cap: int) -> bool:
        if self.resume_count_day != day:
            self.resume_count_day = day
            self.resume_count_today = 0
        if self.resume_count_today >= cap:
            return False
        self.resume_count_today += 1
        self.total_resumes += 1
        return True


def disarm_thread(t: ThreadState) -> None:
    t.manual = t.tracked = False
    t.guard_weekly = False
    t.reserve_until = t.next_wake_iso = None
    t.phase = t.phase_reason = ""
    t.phase_at = t.phase_turn_id = None
    t.resume_floor_turn_id = t.delivered_turn_id = t.resume_ok_until = None
    t.resume_floor_open = False
    t.last_kind = ""
    t.last_reset_at = None


def arm_thread(t: ThreadState) -> None:
    """Explicit guard enable: retry from a clean slate.

    The interruption itself is adopted from the Codex turn history by the
    daemon; guessing a kind here used to arm threads with evidence they
    did not have. A thread parked after repeated failures becomes eligible
    again the moment the user asks for it.
    """
    if t.excluded:
        return
    t.idle_closed = False
    t.manual = True
    t.tracked = True
    t.fail_streak = 0
    t.overload_streak = 0
    t.next_wake_iso = None
    t.phase = "watching"
    t.phase_reason = ""
    t.phase_at = None
    t.phase_turn_id = None
    t.resume_floor_turn_id = None
    t.resume_floor_open = False
    t.delivered_turn_id = None
    t.resume_ok_until = None


@dataclass
class WatcherState:
    threads: dict[str, ThreadState] = field(default_factory=dict)
    seen_sources: set[str] = field(default_factory=set)
    turns_watermark: int = 0            # max completed_at ingested
    global_resume_count_today: int = 0
    global_resume_day: str = ""
    paused: bool = False
    lock_path: str = ""
    state_path: str = ""
    # official reset credits observed arriving (landing times)
    credit_events: list[dict[str, Any]] = field(default_factory=list)
    # quota windows actually observed resetting ({kind, at}; from snapshots)
    reset_events: list[dict[str, Any]] = field(default_factory=list)
    # announcement log: appended whenever the tracker text CHANGES
    # ({at, text, kind}); one row per distinct announcement, per day many
    news_log: list[dict[str, Any]] = field(default_factory=list)
    # guard event log (7-day window): quota exhaustion/reset, reset credits,
    # resumes. Each entry carries zh/en text so the bilingual panel can pick
    # one without duplicating templates in JS.
    event_log: list[dict[str, Any]] = field(default_factory=list)
    # last observed quota percentages, persisted so a daemon restart cannot
    # blind the rollover detector to a reset that happened across it
    prev_primary_pct: int | None = None
    prev_secondary_pct: int | None = None
    # first observation of the weekly window at 100% (actual exhaustion,
    # not the reset timestamp); cleared when the weekly window rolls over
    secondary_exhausted_at: str | None = None
    # set when the operator deliberately zeroed the resume counters; blocks
    # load_state from re-deriving successes from the retained history
    stats_reset_at: str | None = None
    # last valid weekly-exhaustion ETA: frozen on the panel while the 5h
    # block is exhausted (nothing burns, so t is unmeasurable) and the
    # weekly quota is not itself exhausted
    last_weekly_eta: float | None = None
    # weekly%/primary% burn ratio: completed 5h windows and the open
    # window's baseline/last sample. Persisted so a restart neither loses
    # the pooled estimate nor records a phantom window.
    weekly_ratio_plan: str | None = None
    weekly_ratio_windows: list[dict[str, Any]] = field(default_factory=list)
    weekly_ratio_b: int | None = None
    weekly_ratio_p0: int | None = None
    weekly_ratio_s0: int | None = None
    weekly_ratio_p1: int | None = None
    weekly_ratio_s1: int | None = None
    # first-hand quota-limit evidence: while an interruption says the 5h
    # (or weekly) window is empty until <time>, a snapshot that still reads
    # 99% is trailing and must not trigger resumes or the ring
    limit_until_iso: str | None = None
    limit_window: str | None = None     # "primary" | "weekly"
    # idempotency key of the current weekly-exhaustion redemption attempt,
    # tied to the weekly window it was generated for. Reused across retries
    # so a lost RPC response can never burn a second credit; cleared on
    # success and regenerated when the weekly window changes.
    reset_card_key: str | None = None
    reset_card_key_window: int | None = None

    # ------------------------------------------------------------------ io

    def thread(self, thread_id: str) -> ThreadState:
        if thread_id not in self.threads:
            self.threads[thread_id] = ThreadState()
        return self.threads[thread_id]

    def bump_global_counter(self, day: str, cap: int) -> bool:
        if self.global_resume_day != day:
            self.global_resume_day = day
            self.global_resume_count_today = 0
        if self.global_resume_count_today >= cap:
            return False
        self.global_resume_count_today += 1
        return True

    def prune_seen_sources(self, keep: int = 5000) -> None:
        if len(self.seen_sources) > keep:
            self.seen_sources = set(sorted(self.seen_sources)[-keep:])


def load_state(state_path: str) -> WatcherState:
    st = WatcherState(state_path=state_path)
    if os.path.exists(state_path):
        try:
            with open(state_path, encoding="utf-8") as f:
                raw = json.load(f)
            if raw.get("version", STATE_VERSION) != STATE_VERSION:
                raise StateError("state version mismatch: %r" % raw.get("version"))
            stats_reset_at = raw.get("stats_reset_at")
            for tid, t in raw.get("threads", {}).items():
                ts = ThreadState(**{k: v for k, v in t.items()
                                    if k in ThreadState.__dataclass_fields__})
                if ts.excluded or ts.idle_closed:
                    disarm_thread(ts)
                if not ts.success_resumes and not stats_reset_at:
                    # migrate older state (no counter yet): derive successes
                    # from the recorded history
                    ts.success_resumes = sum(
                        1 for h in ts.history if h.get("ok") is True)
                st.threads[tid] = ts
            st.seen_sources = set(raw.get("seen_sources", []))
            st.turns_watermark = int(raw.get("turns_watermark", 0))
            st.global_resume_count_today = int(raw.get("global_resume_count_today", 0))
            st.global_resume_day = raw.get("global_resume_day", "")
            st.paused = bool(raw.get("paused", False))
            st.credit_events = list(raw.get("credit_events", []))[-20:]
            st.reset_events = list(raw.get("reset_events", []))[-20:]
            st.news_log = list(raw.get("news_log", []))[-200:]
            st.event_log = list(raw.get("event_log", []))[-400:]
            st.prev_primary_pct = raw.get("prev_primary_pct")
            st.prev_secondary_pct = raw.get("prev_secondary_pct")
            st.secondary_exhausted_at = raw.get("secondary_exhausted_at")
            st.stats_reset_at = stats_reset_at
            st.last_weekly_eta = raw.get("last_weekly_eta")
            st.weekly_ratio_plan = raw.get("weekly_ratio_plan")
            st.weekly_ratio_windows = list(
                raw.get("weekly_ratio_windows", []))[-40:]
            st.weekly_ratio_b = raw.get("weekly_ratio_b")
            st.weekly_ratio_p0 = raw.get("weekly_ratio_p0")
            st.weekly_ratio_s0 = raw.get("weekly_ratio_s0")
            st.weekly_ratio_p1 = raw.get("weekly_ratio_p1")
            st.weekly_ratio_s1 = raw.get("weekly_ratio_s1")
            st.limit_until_iso = raw.get("limit_until_iso")
            st.limit_window = raw.get("limit_window")
            st.reset_card_key = raw.get("reset_card_key")
            st.reset_card_key_window = raw.get("reset_card_key_window")
        except (ValueError, TypeError) as e:
            raise StateError("corrupt state file %s: %s" % (state_path, e)) from e
    return st


# resume worker threads and the main loop save concurrently; a shared tmp
# name without this lock interleaves two writes and corrupts state.json
# ("Extra data" on the next load)
_SAVE_LOCK = threading.Lock()


def save_state(st: WatcherState) -> None:
    with _SAVE_LOCK:
        _save_state_locked(st)


def _save_state_locked(st: WatcherState) -> None:
    os.makedirs(os.path.dirname(st.state_path), exist_ok=True)
    payload = {
        "version": STATE_VERSION,
        "saved_at": time.time(),
        "threads": {tid: asdict(t) for tid, t in st.threads.items()},
        "seen_sources": sorted(st.seen_sources),
        "turns_watermark": st.turns_watermark,
        "global_resume_count_today": st.global_resume_count_today,
        "global_resume_day": st.global_resume_day,
        "paused": st.paused,
        "credit_events": st.credit_events,
        "reset_events": st.reset_events,
        "news_log": st.news_log,
        "event_log": st.event_log,
        "prev_primary_pct": st.prev_primary_pct,
        "prev_secondary_pct": st.prev_secondary_pct,
        "secondary_exhausted_at": st.secondary_exhausted_at,
        "stats_reset_at": st.stats_reset_at,
        "last_weekly_eta": st.last_weekly_eta,
        "weekly_ratio_plan": st.weekly_ratio_plan,
        "weekly_ratio_windows": st.weekly_ratio_windows,
        "weekly_ratio_b": st.weekly_ratio_b,
        "weekly_ratio_p0": st.weekly_ratio_p0,
        "weekly_ratio_s0": st.weekly_ratio_s0,
        "weekly_ratio_p1": st.weekly_ratio_p1,
        "weekly_ratio_s1": st.weekly_ratio_s1,
        "limit_until_iso": st.limit_until_iso,
        "limit_window": st.limit_window,
        "reset_card_key": st.reset_card_key,
        "reset_card_key_window": st.reset_card_key_window,
    }
    tmp = st.state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    # Windows readers can briefly deny delete sharing during atomic replacement.
    for delay in (0.05, 0.15, 0.4, None):
        try:
            os.replace(tmp, st.state_path)
            break
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


class InstanceLock:
    """Cross-process single-instance lock via an exclusive lock file."""

    def __init__(self, path: str):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if os.path.exists(self.path):
            try:
                age = time.time() - os.path.getmtime(self.path)
                with open(self.path, encoding="utf-8") as f:
                    pid = f.read().strip()
                if pid.isdecimal() and not _pid_alive(pid):
                    os.unlink(self.path)
                elif not pid.isdecimal() and age > LOCK_STALE_SEC:
                    os.unlink(self.path)
            except OSError:
                pass
        try:
            self._fd = os.open(self.path,
                               os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        os.write(self._fd, str(os.getpid()).encode())
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
            try:
                os.unlink(self.path)
            except OSError:
                pass


def _pid_alive(pid_s: str) -> bool:
    try:
        pid = int(pid_s)
    except ValueError:
        return True   # unreadable -> assume alive; stale timer will reap
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            SYNCHRONIZE = 0x00100000
            WAIT_TIMEOUT = 0x102
            k32.OpenProcess.restype = ctypes.c_void_p
            h = k32.OpenProcess(SYNCHRONIZE, False, pid)
            if not h:
                return k32.GetLastError() == 5  # access denied is not a dead PID
            h = ctypes.c_void_p(h)
            try:
                return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
            finally:
                k32.CloseHandle(h)
        else:
            os.kill(pid, 0)
            return True
    except OSError:
        return False
