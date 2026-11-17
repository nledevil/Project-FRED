#!/usr/bin/env python3
"""The background internet check (inmoov/netwatch.py) and what the brain does with it.

  * one failed check is not an outage; two in a row are; one success ends it
  * a check against a silent or refused server fails within its timeout
  * with the cloud known down, the first question goes local at once —
    no client timeout paid — and says the cloud is out, once per outage
  * when the cloud comes back, the next question goes to Claude again
  * a Brain on its own starts no watcher (tests and benches stay offline)

No sound. Only the last check touches the real network (a TLS handshake
with api.anthropic.com), and it is skipped with --offline.

    venv/bin/python tools/test_netwatch.py [--offline]
"""
from __future__ import annotations

import socket
import sys
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import anthropic                                           # noqa: E402
from inmoov import brain as B                              # noqa: E402
from inmoov import netwatch as N                           # noqa: E402
from test_cloud_timeouts import StubLocal, silent_server   # noqa: E402

FAILURES: list[str] = []


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


def main() -> int:
    print("the watcher's state")
    results = []
    w = N.NetWatch(check=lambda: results.pop(0), fails_to_down=2)
    results[:] = [True, False]
    w.check_now(); w.check_now()
    check("one failure is not an outage", not w.down)
    results[:] = [False]
    w.check_now()
    check("two in a row are", w.down)
    results[:] = [True]
    w.check_now()
    check("one success ends it", not w.down)
    seen = []
    w = N.NetWatch(check=lambda: False, fails_to_down=1, on_change=seen.append)
    w.check_now(); w.check_now()
    check("on_change fires once per change", seen == [True], str(seen))
    w = N.NetWatch(check=lambda: 1 / 0, fails_to_down=1)
    w.check_now()
    check("a crashing check counts as a failure, never raises", w.down)

    print("the loop runs fast while down, slow while up")
    calls = []
    w = N.NetWatch(check=lambda: calls.append(time.monotonic()) or False,
                   up_every=10, down_every=0.05, fails_to_down=2)
    w.start(); time.sleep(0.4); w.stop()
    check("re-checks quickly once a check fails", len(calls) >= 4 and w.down, f"{len(calls)} checks")

    print("a real check fails fast against a dead server")
    t0 = time.monotonic()
    ok = N.tls_check("127.0.0.1", 9, timeout=1.0)
    check("refused: fails at once", not ok and time.monotonic() - t0 < 0.5,
          f"{time.monotonic() - t0:.2f}s")
    port = silent_server()
    t0 = time.monotonic()
    ok = N.tls_check("127.0.0.1", port, timeout=1.0)
    took = time.monotonic() - t0
    check("silent (connects, never handshakes): fails at the timeout", not ok and took < 1.3,
          f"{took:.2f}s")

    print("the brain with the cloud known down")
    ctx = types.SimpleNamespace(controller=None, led=None, tracker=None, sound=None,
                                sensors=None, event=None, camera=None, diagnostic=None)
    b = B.Brain(ctx, api_key="sk-test", backend="auto")
    check("a Brain starts no watcher by itself", not b.net.running)
    b._local = StubLocal()
    # A client that would hang for its full read timeout if it were tried.
    b._client = anthropic.Anthropic(api_key="sk-test", base_url=f"http://127.0.0.1:{port}",
                                    **B.cloud_client_kw())
    b.net.down = True
    said = []
    t0 = time.monotonic()
    r = b.respond("why is the sky blue?", on_sentence=said.append)
    took = time.monotonic() - t0
    check("first question of the outage goes local at once", r["source"] == "local"
          and took < 0.5, f"{took:.2f}s {r['source']}")
    check("...and says the cloud is out", said[:1] == [B.CLOUD_LOST_LINE], str(said))
    said = []
    b.respond("what's your name?", on_sentence=said.append)
    check("said once per outage", B.CLOUD_LOST_LINE not in said, str(said))
    b._on_net_change(False)
    b.net.down = False
    check("back up: the next question goes to Claude", b._pick_backend() == "claude")
    check("...and the next outage will be announced again", not b._outage_announced)
    check("status shows the watcher", "down" in b.status().get("net", {}))

    if "--offline" not in sys.argv:
        print("the real cloud")
        t0 = time.monotonic()
        ok = N.tls_check()
        check("a TLS handshake with api.anthropic.com succeeds", ok,
              f"{time.monotonic() - t0:.2f}s")

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
