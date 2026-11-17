#!/usr/bin/env python3
"""When the venue internet dies, the child waits seconds, not minutes.

The Claude client is built with FRED's own timeouts (brain.CLOUD_TIMEOUTS, no
SDK retries), and a dead cloud hands the turn to the local brain fast:

  * a refused connection: at once
  * a connection that opens and then says nothing (captive portal, dead
    proxy): within the read timeout, not the SDK's 600 s x 3 tries
  * the next question inside CLOUD_RETRY_SECS goes straight to local

No network, no GPU, no sound: fake endpoints on localhost and a stub local
brain. (The real drill, with the OpenVINO brain and a blackholed address,
measured refused 0.0 s, dead uplink 2.5 s, silent connection 8.0 s.)

    venv/bin/python tools/test_cloud_timeouts.py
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

import anthropic                                           # noqa: E402
from inmoov import brain as B                              # noqa: E402
from inmoov import local_brain as LB                       # noqa: E402

FAILURES: list[str] = []


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


class StubLocal:
    """Answers every question with one sentence, instantly."""
    model, host, engine, load_error = "stub", "stub", "stub", None

    def available(self, force=False):
        return True

    def models(self):
        return ["stub"]

    def warm(self, *a, **k):
        pass

    class _S:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            yield LB._TextEvent("Local answer.")
            yield LB._BlockStopEvent("text")

        def get_final_message(self):
            return LB._FinalMessage([LB._TextBlock("Local answer.")], "end_turn")

    @property
    def messages(self):
        return types.SimpleNamespace(stream=lambda **k: StubLocal._S())


def silent_server() -> int:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    held = []

    def run():
        while True:
            c, _ = s.accept()
            held.append(c)
    threading.Thread(target=run, daemon=True).start()
    return s.getsockname()[1]


def ask(brain, text, cap=40.0):
    t0, said, out = time.monotonic(), [], {}
    th = threading.Thread(target=lambda: out.update(
        r=brain.respond(text, on_sentence=said.append)), daemon=True)
    th.start()
    th.join(cap)
    return time.monotonic() - t0, said, out.get("r") or {}, th.is_alive()


def main() -> int:
    print("the client is built with FRED's timeouts, not the SDK's")
    kw = B.cloud_client_kw()
    check("read timeout is seconds, not minutes", kw["timeout"].read <= 10, str(kw["timeout"]))
    check("connect timeout is short", kw["timeout"].connect <= 3, str(kw["timeout"]))
    check("no SDK retries (the local brain is the retry)", kw["max_retries"] == 0)
    ctx = types.SimpleNamespace(controller=None, led=None, tracker=None, sound=None,
                                sensors=None, event=None, camera=None, diagnostic=None)
    b = B.Brain(ctx, api_key="sk-test", backend="auto")
    check("the brain's own client carries them",
          b._client is not None and b._client.max_retries == 0
          and b._client.timeout.read == kw["timeout"].read, str(getattr(b._client, "timeout", None)))

    for name, url, limit in (("refused", "http://127.0.0.1:9", 1.5),
                             ("silent", f"http://127.0.0.1:{silent_server()}",
                              B.CLOUD_TIMEOUTS["read"] + 2.0)):
        print(f"a {name} cloud falls back to the local brain")
        b = B.Brain(ctx, api_key="sk-test", backend="auto")
        b._local = StubLocal()
        b._client = anthropic.Anthropic(api_key="sk-test", base_url=url, **B.cloud_client_kw())
        took, said, r, hung = ask(b, "why is the sky blue?")
        check(f"answered locally within {limit:.1f} s", not hung and took <= limit
              and r.get("source") == "local", f"{took:.1f}s {r.get('source')}")
        check("and said the cloud is out, once", said[:1] == [B.CLOUD_LOST_LINE], str(said))
        took, said, r, hung = ask(b, "what's your name?")
        check("the next question goes straight to local", took < 0.5
              and r.get("source") == "local" and B.CLOUD_LOST_LINE not in said,
              f"{took:.2f}s {said}")

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
