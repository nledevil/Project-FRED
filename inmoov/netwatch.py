"""Knowing the cloud is gone *before* a child asks something.

Without this, the first question after the venue internet dies is the one that
finds out: it waits out the Claude client's timeouts (2.5 s for a dead uplink,
8 s for a connection that opens and then says nothing — see
brain.CLOUD_TIMEOUTS) before the local brain answers. A visitor standing in
front of him pays that, every outage.

So a thread checks, in the background, that a TLS handshake with the API host
completes:

  * every UP_EVERY seconds while the cloud is fine
  * a failure is re-checked after DOWN_EVERY seconds; FAILS_TO_DOWN failures in
    a row mark it down (one dropped packet is not an outage)
  * while down it checks every DOWN_EVERY seconds, and one success marks it up

A full handshake, not a TCP connect: a captive portal or a transparent proxy
accepts the connection on port 443 and then cannot prove it is
api.anthropic.com, which is exactly the "connects, then silence" outage. Each
check is a few kB — ~20 MB a day at 20 s — and is cut off at CHECK_TIMEOUT
even when DNS itself hangs, because it runs on a throwaway worker thread.

The brain asks ``down`` (is the cloud known to be gone right now?) when it
picks a backend. This module only watches; it never decides anything about
local vs cloud by itself, and it never raises into the caller.
"""
from __future__ import annotations

import socket
import ssl
import threading
import time

HOST = "api.anthropic.com"
PORT = 443
UP_EVERY = 20.0          # seconds between checks while the cloud is fine
DOWN_EVERY = 5.0         # ...while it is gone, and to confirm a first failure
FAILS_TO_DOWN = 2        # consecutive failures that make an outage
CHECK_TIMEOUT = 2.5      # one check, DNS + TCP + TLS


def tls_check(host: str = HOST, port: int = PORT, timeout: float = CHECK_TIMEOUT) -> bool:
    """True when a verified TLS handshake with ``host`` completes in time."""
    done = threading.Event()
    ok = [False]

    def work():
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=host):
                    ok[0] = True
        except Exception:  # noqa: BLE001 - any failure is "not reachable"
            pass
        finally:
            done.set()

    # A worker thread, because getaddrinfo ignores socket timeouts: with the
    # venue DNS dead it can block for 10+ s, and that is an outage too.
    threading.Thread(target=work, name="netwatch-check", daemon=True).start()
    return done.wait(timeout) and ok[0]


class NetWatch:
    def __init__(self, check=tls_check, up_every: float = UP_EVERY,
                 down_every: float = DOWN_EVERY, fails_to_down: int = FAILS_TO_DOWN,
                 on_change=None):
        self._check = check
        self.up_every, self.down_every = float(up_every), float(down_every)
        self.fails_to_down = max(1, int(fails_to_down))
        self._on_change = on_change
        self.down = False             # the cloud is known to be gone right now
        self.since = time.time()      # when ``down`` last changed
        self.last_check = None        # wall time of the last check
        self.last_ok = None           # wall time of the last success
        self.checks = 0
        self._fails = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="netwatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def check_now(self) -> bool:
        """Run one check and update the state; returns whether it succeeded."""
        try:
            ok = bool(self._check())
        except Exception:  # noqa: BLE001
            ok = False
        self.checks += 1
        self.last_check = time.time()
        if ok:
            self.last_ok = self.last_check
            self._fails = 0
            self._set(False)
        else:
            self._fails += 1
            if self._fails >= self.fails_to_down:
                self._set(True)
        return ok

    def _set(self, down: bool) -> None:
        if down == self.down:
            return
        self.down = down
        self.since = time.time()
        print(f"[NetWatch] cloud {'unreachable' if down else 'reachable again'}")
        if self._on_change:
            try:
                self._on_change(down)
            except Exception as exc:  # noqa: BLE001
                print(f"[NetWatch] on_change failed: {exc}")

    def _loop(self) -> None:
        while not self._stop.is_set():
            ok = self.check_now()
            wait = self.up_every if ok and not self.down else self.down_every
            self._stop.wait(wait)

    def status(self) -> dict:
        return {"running": self.running, "down": self.down, "since": self.since,
                "last_check": self.last_check, "last_ok": self.last_ok,
                "checks": self.checks}
