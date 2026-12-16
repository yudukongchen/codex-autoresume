"""Environment discovery and read-only access to Codex local state.

Layout notes (Codex app >= 26.x / codex-cli >= 0.15x, sqlite-backed):

    ~/.codex/
      state_*.sqlite         threads table (id, title, model, reasoning_effort,
                             updated_at_ms, archived, cwd, ...)
      thread_history_*.sqlite  thread_turns (status, error_json, completed_at)
                             per turn; status in
                             {completed, failed, interrupted, inProgress}
      goals_*.sqlite         thread_goals (status in {active, paused, blocked,
                             usage_limited, budget_limited, complete})
      sessions/YYYY/MM/DD/rollout-*.jsonl   legacy rollout files

Error payloads seen in thread_turns.error_json:

    {"message": "You've hit your usage limit. ... try again at 1:51 PM.",
     "codexErrorInfo": "usageLimitExceeded", ...}
    {"message": "Selected model is at capacity. ...",
     "codexErrorInfo": "serverOverloaded", ...}

All database connections are opened read-only (URI mode=ro) so WAL writers
are never blocked.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from typing import Any

WIN_APP_GLOBS = [
    os.path.join("~", "AppData", "Local", "OpenAI", "Codex", "bin", "*", "codex.exe"),
]

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                      re.IGNORECASE)

# the daemon runs under pythonw (no console); a bare codex.exe probe would
# open a console window every time the binary is re-checked
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class CodexEnvError(Exception):
    pass


def find_codex_bin(cfg_codex_bin: str = "") -> str:
    """Locate the codex executable."""
    if cfg_codex_bin:
        expanded = os.path.expanduser(cfg_codex_bin)
        if os.path.isfile(expanded):
            return os.path.abspath(expanded)
        on_path = shutil.which(cfg_codex_bin)
        if on_path:
            return on_path
        raise CodexEnvError("configured codex_bin not found: %r" % cfg_codex_bin)
    on_path = shutil.which("codex")
    if on_path:
        return on_path
    for pattern in WIN_APP_GLOBS:
        hits = glob.glob(os.path.expanduser(pattern))
        if hits:
            return os.path.abspath(max(hits, key=os.path.getmtime))
    raise CodexEnvError(
        "codex executable not found; set general.codex_bin in config.toml")


def codex_version(codex_bin: str) -> str:
    try:
        out = subprocess.run([codex_bin, "--version"], capture_output=True,
                             text=True, timeout=30,
                             creationflags=CREATE_NO_WINDOW)
        return (out.stdout or out.stderr).strip()
    except Exception as e:  # pragma: no cover - environment dependent
        return "unknown: %s" % e


def _connect_ro(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise CodexEnvError("database not found: %s" % path)
    uri = "file:%s?mode=ro" % path.replace("\\", "/").replace("?", "%3f")
    return sqlite3.connect(uri, uri=True, timeout=10)


def _latest_db(codex_home: str, prefix: str) -> str:
    """Newest state_N.sqlite matching *prefix* (Codex bumps the number)."""
    pattern = os.path.join(codex_home, "%s*.sqlite" % prefix)
    hits = [p for p in glob.glob(pattern)
            if not p.endswith(("-wal", "-shm"))]
    if not hits:
        raise CodexEnvError(
            "no %s*.sqlite under %s (Codex >= 0.15x with sqlite state "
            "required)" % (prefix, codex_home))
    return max(hits, key=lambda p: (os.path.getmtime(p), p))


def _error_fields(error_json: str | None) -> tuple[str, str]:
    """(codexErrorInfo, message) from a thread_turns.error_json blob."""
    if not error_json:
        return "", ""
    try:
        payload = json.loads(error_json)
    except (ValueError, TypeError):
        payload = {"message": str(error_json)[:500]}
    if not isinstance(payload, dict):
        return "", ""
    info = str(payload.get("codexErrorInfo")
               or payload.get("codex_error_info") or "")
    return info, str(payload.get("message") or "")


# ---------------------------------------------------------------- turn scans

@dataclass
class TurnFailure:
    thread_id: str
    turn_id: str
    completed_at: int | None          # unix seconds (may be None)
    codex_error_info: str            # usageLimitExceeded / serverOverloaded / ...
    message: str
    reset_at_iso: str | None = None  # filled by detect.py
    window: str = "unknown"          # primary / weekly / unknown

@dataclass
class ThreadInfo:
    id: str
    title: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    updated_at_ms: int = 0
    archived: int = 0
    cwd: str = ""
    name: str | None = None
    # ChatGPT workspace/account that created the thread; None for old rows
    creator_account_id: str | None = None


@dataclass
class StoppedTurn:
    """A thread whose NEWEST turn was interrupted (Stop button / app quit).

    Not a quota failure: status is ``interrupted`` and error_json is empty.
    A thread continued afterwards has a newer turn and is never reported.
    """
    thread_id: str
    turn_id: str
    stopped_at: int | None          # unix seconds when the stop was recorded


@dataclass
class LatestTurn:
    """Newest turn of one thread (max rowid = latest started turn).

    A quota failure only owns a thread while it is still that thread's
    newest turn: a later completed turn means the user continued the work
    themselves, and an interrupted newest turn belongs to the Stop-button
    / Continue path, never to prompt injection.

    ``final_answer`` is read from the turn's ``final_agent_item_id`` item
    (``phase == "final_answer"``). A completed turn always has one; failed
    and interrupted turns have none. It distinguishes a turn that really
    delivered an answer from one the app marked completed anyway.
    """
    thread_id: str
    turn_id: str
    status: str                      # completed | failed | interrupted | inProgress
    started_at: int | None = None
    completed_at: int | None = None
    last_item_ms: int | None = None
    codex_error_info: str = ""
    message: str = ""
    final_answer: bool = False

    def as_failure(self) -> "TurnFailure":
        return TurnFailure(
            thread_id=self.thread_id, turn_id=self.turn_id,
            completed_at=self.completed_at,
            codex_error_info=self.codex_error_info, message=self.message)


class CodexState:
    """Read-only view over the Codex state databases."""

    def __init__(self, codex_home: str):
        self.home = codex_home
        self._state_db = _latest_db(codex_home, "state_")
        self._history_db = _latest_db(codex_home, "thread_history_")
        self._goals_db: str | None = None
        for p in glob.glob(os.path.join(codex_home, "goals_*.sqlite")):
            if not p.endswith(("-wal", "-shm")):
                if self._goals_db is None or os.path.getmtime(p) > os.path.getmtime(self._goals_db):
                    self._goals_db = p

    @property
    def state_db(self) -> str:
        return self._state_db

    @property
    def history_db(self) -> str:
        return self._history_db

    @property
    def goals_db(self) -> str | None:
        return self._goals_db

    def failed_turns(self, since_completed_at: int = 0,
                     limit: int = 200) -> list[TurnFailure]:
        """Turns with a non-empty error_json, newest first.

        *since_completed_at* is a unix-seconds watermark; rows without a
        completed_at are always included (the caller dedups by turn_id).
        Thread ids are canonicalized through :meth:`rollout_alias_map` —
        continuation ids found in a rollout filename (``<idA>_<idB>.jsonl``)
        map to the canonical threads-table id, so the same conversation is
        never tracked (and resumed) twice.
        """
        aliases = self.rollout_alias_map()
        out: list[TurnFailure] = []
        con = _connect_ro(self._history_db)
        try:
            rows = con.execute(
                "SELECT thread_id, turn_id, status, error_json, completed_at "
                "FROM thread_turns "
                "WHERE error_json IS NOT NULL AND error_json != '' "
                "AND (completed_at IS NULL OR completed_at > ?) "
                "ORDER BY completed_at DESC LIMIT ?", (since_completed_at, limit))
            for thread_id, turn_id, status, error_json, completed_at in rows:
                info, message = _error_fields(error_json)
                out.append(TurnFailure(
                    thread_id=aliases.get(thread_id, thread_id),
                    turn_id=turn_id,
                    completed_at=completed_at, codex_error_info=info,
                    message=message))
        finally:
            con.close()
        return out

    def rollout_alias_map(self) -> dict[str, str]:
        """Map continuation thread ids to their canonical threads-table id.

        Rollout filenames may chain ids (``rollout-...-<idA>_<idB>.jsonl``)
        when a thread was forked/continued; turns are recorded under the
        continuation id while the thread registry only knows the original.
        """
        con = _connect_ro(self._state_db)
        try:
            rows = con.execute(
                "SELECT id, rollout_path FROM threads").fetchall()
        finally:
            con.close()
        aliases: dict[str, str] = {}
        for tid, rollout_path in rows:
            for found in _UUID_RE.findall(rollout_path or ""):
                if found.lower() != tid.lower():
                    aliases[found.lower()] = tid
        return aliases

    def conversation_ids(self) -> set[str]:
        """Top-level conversations across all projects, independent of panel paging."""
        con = _connect_ro(self._state_db)
        try:
            return {row[0] for row in con.execute(
                "SELECT id FROM threads WHERE archived = 0 "
                "AND source NOT LIKE '%subagent%'")}
        finally:
            con.close()

    def busy_threads(self, item_fresh_sec: int = 900) -> set[str]:
        """Threads with a turn genuinely in progress.

        Crashed/restarted sessions leave zombie ``inProgress`` rows behind,
        so a live turn additionally requires recent thread activity: a new
        thread_item written within *item_fresh_sec*. Threads whose turn only
        started recently (no items yet) also count as busy.

        Chained rollouts record the continued turn under the new id; fold
        those onto the canonical threads-table id so a guarded conversation
        is recognized while the app runs it.
        """
        import time as _time
        aliases = self.rollout_alias_map()
        con = _connect_ro(self._history_db)
        try:
            now_ms = _time.time() * 1000
            rows = con.execute(
                "SELECT t.thread_id, t.started_at, "
                "(SELECT MAX(i.created_at_ms) FROM thread_items i "
                " WHERE i.thread_id = t.thread_id) AS last_item_ms "
                "FROM thread_turns t WHERE t.status = 'inProgress'")
            busy: set[str] = set()
            for thread_id, started_at, last_item_ms in rows:
                live = False
                if last_item_ms:
                    live = now_ms - last_item_ms <= item_fresh_sec * 1000
                elif started_at:
                    live = now_ms - started_at * 1000 <= 4 * 3600 * 1000
                if live:
                    busy.add(aliases.get(thread_id.lower(), thread_id))
            return busy
        finally:
            con.close()

    def thread(self, thread_id: str) -> ThreadInfo | None:
        con = _connect_ro(self._state_db)
        try:
            row = con.execute(
                "SELECT id, title, model, reasoning_effort, updated_at_ms, "
                "archived, cwd, name FROM threads WHERE id = ?",
                (thread_id,)).fetchone()
        finally:
            con.close()
        if not row:
            return None
        return ThreadInfo(*row)

    def latest_turns(self) -> dict[str, "LatestTurn"]:
        """One newest row per thread, keyed by canonical thread id.

        Continuation ids in a rollout filename are folded onto the
        canonical threads-table id; when two raw ids map to the same
        conversation the later-started turn wins.
        """
        aliases = self.rollout_alias_map()
        con = _connect_ro(self._history_db)
        try:
            rows = con.execute(
                "SELECT t.thread_id, t.turn_id, t.status, t.started_at, "
                "t.completed_at, t.error_json, "
                "(SELECT MAX(i.created_at_ms) FROM thread_items i "
                " WHERE i.thread_id = t.thread_id) AS last_item_ms, "
                "(SELECT i.item_json FROM thread_items i "
                " WHERE i.thread_id = t.thread_id "
                " AND i.item_id = t.final_agent_item_id) AS final_json "
                "FROM thread_turns t WHERE t.rowid IN "
                "(SELECT MAX(rowid) FROM thread_turns GROUP BY thread_id)"
            ).fetchall()
        finally:
            con.close()
        out: dict[str, LatestTurn] = {}
        for (thread_id, turn_id, status, started_at, completed_at,
             error_json, last_item_ms, final_json) in rows:
            info, message = _error_fields(error_json)
            tid = aliases.get(thread_id.lower(), thread_id)
            final_answer = False
            if final_json:
                try:
                    payload = json.loads(final_json)
                    final_answer = (isinstance(payload, dict)
                                    and payload.get("phase") == "final_answer")
                except (ValueError, TypeError):
                    pass
            cand = LatestTurn(
                thread_id=tid, turn_id=turn_id, status=status,
                started_at=started_at, completed_at=completed_at,
                last_item_ms=last_item_ms, codex_error_info=info,
                message=message, final_answer=final_answer)
            prev = out.get(tid)
            if prev is not None and (prev.started_at or 0,
                                     prev.completed_at or 0) > (
                    cand.started_at or 0, cand.completed_at or 0):
                continue
            out[tid] = cand
        return out

    def latest_turn(self, thread_id: str,
                    turns: dict[str, "LatestTurn"] | None = None
                    ) -> "LatestTurn" | None:
        return (turns if turns is not None
                else self.latest_turns()).get(thread_id)

    def stopped_turns(self, min_age_sec: float = 0) -> list[StoppedTurn]:
        """Threads whose newest turn is interrupted, newer than *min_age_sec*.

        Only the latest turn per thread counts (max rowid = latest started
        turn): a thread that was continued afterwards has a newer turn and
        must not be touched. Thread ids are canonicalized through
        :meth:`rollout_alias_map` so a continuation id never looks like a
        second stopped conversation.
        """
        import time as _time
        now = _time.time()
        out: list[StoppedTurn] = []
        for tid, lt in self.latest_turns().items():
            if lt.status != "interrupted":
                continue
            stopped = (lt.completed_at
                       or (lt.last_item_ms / 1000 if lt.last_item_ms else None)
                       or lt.started_at)
            if stopped is not None and now - stopped < min_age_sec:
                continue
            out.append(StoppedTurn(
                thread_id=tid, turn_id=lt.turn_id,
                stopped_at=int(stopped) if stopped is not None else None))
        return out

    def list_threads(self, include_archived: bool = False,
                     limit: int = 100) -> list[ThreadInfo]:
        con = _connect_ro(self._state_db)
        try:
            where = "" if include_archived else "WHERE archived = 0"
            try:
                rows = con.execute(
                    "SELECT id, title, model, reasoning_effort, updated_at_ms, "
                    "archived, cwd, name, creator_account_id FROM threads %s "
                    "ORDER BY updated_at_ms DESC LIMIT %d"
                    % (where, limit)).fetchall()
            except sqlite3.OperationalError:
                # older DBs (and test fixtures) lack creator_account_id
                rows = [r + (None,) for r in con.execute(
                    "SELECT id, title, model, reasoning_effort, updated_at_ms, "
                    "archived, cwd, name FROM threads %s "
                    "ORDER BY updated_at_ms DESC LIMIT %d"
                    % (where, limit)).fetchall()]
        finally:
            con.close()
        return [ThreadInfo(*r) for r in rows]

    def latest_thread_id(self) -> str | None:
        threads = self.list_threads(limit=1)
        return threads[0].id if threads else None

    # ------------------------------------------------------------------ goals

    def goals(self) -> list[dict[str, Any]]:
        if not self._goals_db:
            return []
        con = _connect_ro(self._goals_db)
        try:
            rows = con.execute(
                "SELECT thread_id, goal_id, objective, status, tokens_used, "
                "updated_at_ms FROM thread_goals").fetchall()
        finally:
            con.close()
        keys = ("thread_id", "goal_id", "objective", "status", "tokens_used",
                "updated_at_ms")
        return [dict(zip(keys, r)) for r in rows]
