"""Field-test mode: a detailed record of every turn, for making FRED better after an event.

heard.jsonl says *what* was asked and where it went. That answers "what should
the matcher learn"; it cannot answer the questions a field test is for:

  * how long did the child stand there before he said anything — and where did
    the time go (hearing, the model, the first sentence, the voice)?
  * did the filler fit, and did it ever play right on top of the answer?
  * how often was he talked over, walked away from, refused, or cut off by the
    network — and what was he saying when it happened?
  * what did the operator think of the answer (the 👍/👎 on the event phone)?
  * what was the room like — WiFi, the cloud, the chip's temperature — at the
    moment things went wrong?

So, while the switch is on, every turn writes one row with its timings and
outcome, a health sample lands every ``health_every`` seconds, and the
operator's flags and notes land beside them — all in one JSONL file per day
under logs/fieldtest/, readable by tools/fieldtest_report.py.

**Privacy line: the same as heardlog.py.** Only what FRED was addressed with
(passed the wake gate, or was typed at the panel) is recorded — the room is
never kept. No images, no face data, no audio here; audio is the separate
voice.capture switch (uttercap.py), off unless someone turns it on. Off by
default; when off every call is an immediate return.

Never raises into the caller: a full disk must not make FRED stop answering.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "logs" / "fieldtest"
DEFAULT_HEALTH_EVERY = 60.0
MAX_BYTES = 40 * 1024 * 1024         # per day — a backstop; a fair is ~1-2 MB


class Turn:
    """One turn's record, filled in as it happens. ``mark`` stamps seconds since
    the turn began; ``set`` adds fields. Written by FieldLog.finish()."""

    def __init__(self, log: "FieldLog", turn_id: int, heard: str, source: str):
        self._log = log
        self._t0 = time.monotonic()
        self.id = turn_id
        self.row: dict = {"kind": "turn", "id": turn_id,
                          "t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "heard": heard, "source": source, "at": {}}
        self.done = False

    def mark(self, name: str, once: bool = True) -> None:
        at = self.row["at"]
        if once and name in at:
            return
        at[name] = round(time.monotonic() - self._t0, 3)

    def set(self, **fields) -> None:
        self.row.update(fields)

    def add(self, key: str, value) -> None:
        self.row.setdefault(key, []).append(value)


class _NullTurn(Turn):
    """What a turn is while the switch is off: every call does nothing."""

    def __init__(self):            # noqa: D401 - deliberately no state
        self.id = 0
        self.row = {}
        self.done = True

    def mark(self, *a, **k):
        pass

    def set(self, **k):
        pass

    def add(self, *a):
        pass


NULL_TURN = _NullTurn()


class FieldLog:
    def __init__(self, directory: Path = DEFAULT_DIR, enabled: bool = False,
                 health_every: float = DEFAULT_HEALTH_EVERY):
        self._dir = Path(directory)
        self.enabled = bool(enabled)
        self.health_every = max(10.0, float(health_every))
        self._lock = threading.Lock()
        self._seq = int(time.time()) % 1_000_000 * 100   # unique across restarts
        self._last: Turn | None = None
        self._counts = {"turns": 0, "flags": 0, "notes": 0}
        self._health_fn = None
        self._health_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._since = time.time() if self.enabled else None

    # ---- switch -----------------------------------------------------------
    def set(self, on: bool, by: str = "") -> bool:
        on = bool(on)
        if on == self.enabled:
            return on
        if on:
            self.enabled = True
            self._since = time.time()
            self._write({"kind": "session", "event": "start", "by": by})
            self._start_health()
        else:
            self._write({"kind": "session", "event": "stop", "by": by})
            self.enabled = False
            self._since = None
        return self.enabled

    def status(self) -> dict:
        return {"enabled": self.enabled, "since": self._since,
                "dir": str(self._dir), "file": str(self._path().name),
                "health_every": self.health_every, **self._counts,
                "last_turn": self._last.id if self._last else None,
                "last_heard": (self._last.row.get("heard") if self._last else None)}

    # ---- turns ------------------------------------------------------------
    def begin(self, heard: str, source: str) -> Turn:
        if not self.enabled:
            return NULL_TURN
        with self._lock:
            self._seq += 1
            turn = Turn(self, self._seq, heard, source)
        return turn

    def finish(self, turn: Turn) -> None:
        if turn is NULL_TURN or turn.done or not self.enabled:
            return
        turn.done = True
        turn.mark("end")
        self._last = turn
        self._counts["turns"] += 1
        self._write(turn.row)

    # ---- operator ---------------------------------------------------------
    def flag(self, verdict: str, note: str = "", turn_id: int | None = None) -> dict:
        """The operator's verdict on a turn — the last one unless named."""
        verdict = verdict if verdict in ("good", "bad") else "note"
        target = turn_id or (self._last.id if self._last else None)
        row = {"kind": "flag", "turn": target, "verdict": verdict,
               "note": (note or "")[:500],
               "heard": self._last.row.get("heard") if self._last and
               self._last.id == target else None}
        if self.enabled:
            self._counts["flags"] += 1
            self._write(row)
        return row

    def note(self, text: str, by: str = "operator") -> dict:
        """A free-form observation: "gym got very loud", "WiFi dropped"."""
        row = {"kind": "note", "text": (text or "").strip()[:1000], "by": by}
        if self.enabled and row["text"]:
            self._counts["notes"] += 1
            self._write(row)
        return row

    def event(self, what: str, **fields) -> None:
        """A system happening worth a row of its own (a cloud outage, a restart)."""
        if self.enabled:
            self._write({"kind": "event", "what": what, **fields})

    # ---- health -----------------------------------------------------------
    def set_health_source(self, fn) -> None:
        """``fn()`` -> dict of whatever is cheap to read: temperatures, WiFi,
        whether the cloud and the Pis answer. Sampled while the switch is on."""
        self._health_fn = fn
        if self.enabled:
            self._start_health()

    def sample_health(self) -> None:
        if not self.enabled or self._health_fn is None:
            return
        try:
            data = self._health_fn() or {}
        except Exception as exc:  # noqa: BLE001
            data = {"error": str(exc)}
        self._write({"kind": "health", **data})

    def _start_health(self) -> None:
        if self._health_fn is None:
            return
        if self._health_thread and self._health_thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while self.enabled and not self._stop.is_set():
                self.sample_health()
                self._stop.wait(self.health_every)
        self._health_thread = threading.Thread(target=loop, name="fieldlog-health",
                                               daemon=True)
        self._health_thread.start()

    # ---- storage ----------------------------------------------------------
    def _path(self) -> Path:
        return self._dir / f"{time.strftime('%Y-%m-%d')}.jsonl"

    def files(self) -> list[Path]:
        return sorted(self._dir.glob("*.jsonl")) if self._dir.is_dir() else []

    def _write(self, row: dict) -> None:
        row.setdefault("t", time.strftime("%Y-%m-%dT%H:%M:%S"))
        try:
            line = json.dumps(row, default=str) + "\n"
            with self._lock:
                self._dir.mkdir(parents=True, exist_ok=True)
                path = self._path()
                if path.exists() and path.stat().st_size > MAX_BYTES:
                    return
                with path.open("a", encoding="utf-8") as f:
                    f.write(line)
        except Exception as exc:  # noqa: BLE001 - never stop FRED over a log
            print(f"[FieldLog] write failed: {exc}")


_LOG = FieldLog()


def log() -> FieldLog:
    return _LOG
