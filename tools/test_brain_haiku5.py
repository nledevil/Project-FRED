#!/usr/bin/env python3
"""The Claude request shape per model, thinking blocks, and refusals.

Claude Haiku 5.5 differs from 4.5 in ways that fail quietly or loudly:

  * request shape — 5.5 takes output_config.effort (4.5 400s on it) and thinks
    by default; brain.claude_options decides both per family, and 4.5 must keep
    getting exactly what it always got so voice.model can be flipped back.
  * thinking blocks — never spoken, and handed back unmodified in the tool loop
    (the API rejects an edited one).
  * refusals — HTTP 200 with stop_reason "refusal". Not an outage: no
    cloud->local fallback, no "trouble reaching my brain", a short kind line,
    nothing remembered, and a half sentence cut off by the decline unspoken.

Stubbed client, no network:

    venv/bin/python tools/test_brain_haiku5.py
"""
from __future__ import annotations

import copy
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import brain as B                               # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


NS = types.SimpleNamespace


class _Stream:
    """One scripted round: events to yield, then the final message."""
    def __init__(self, events, final):
        self._events, self._final = events, final

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        yield from self._events

    def get_final_message(self):
        return self._final


class ScriptClient:
    """Plays back one scripted round per stream() call; keeps deep copies of
    every request so later mutation of the messages list can't hide a bug."""
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []
        self.messages = NS(stream=self._stream)

    def _stream(self, **kw):
        self.requests.append(copy.deepcopy(kw))
        return _Stream(*self.rounds.pop(0))


def text_ev(t):
    return NS(type="text", text=t)


def stop_ev(kind):
    return NS(type="content_block_stop", content_block=NS(type=kind))


def make_brain(model, client, local=None):
    ctx = NS(controller=None, led=None, tracker=None, sound=None, sensors=None,
             event=None, camera=None, diagnostic=None, weather=None)
    b = B.Brain(ctx, model=model, web_search=False)
    b._client = client
    b.backend = "auto"
    if local is not None:
        b._local = local
    return b


def main() -> int:
    print("claude_options: request shape per model family")
    o45 = B.claude_options("claude-haiku-4-5-20251001")
    check("haiku 4.5: no effort (it 400s on it)", "output_config" not in o45, str(o45))
    check("haiku 4.5: no thinking field", "thinking" not in o45, str(o45))
    check("haiku 4.5: max_tokens unchanged at 400", o45.get("max_tokens") == 400)
    o55 = B.claude_options("claude-haiku-5-5")
    check("haiku 5.5: effort low", o55.get("output_config") == {"effort": "low"}, str(o55))
    th = o55.get("thinking", {})
    check("haiku 5.5: thinking is set explicitly (it defaults on)",
          th.get("type") in ("disabled", "adaptive"), str(th))
    check("haiku 5.5: no budget_tokens (400)", "budget_tokens" not in th)
    check("haiku 5.5: disabled thinking only with effort <= high",
          th.get("type") != "disabled"
          or o55["output_config"]["effort"] in ("low", "medium", "high"))
    for bad in ("temperature", "top_p", "top_k"):
        check(f"haiku 5.5: no {bad} (non-default 400s)", bad not in o55)
    o_opus = B.claude_options("claude-opus-5-5")
    check("opus keeps effort low, no thinking override",
          o_opus.get("output_config") == {"effort": "low"} and "thinking" not in o_opus)
    check("returned dicts are fresh (callers may mutate)",
          B.claude_options("claude-haiku-5-5")["thinking"] is not
          B.claude_options("claude-haiku-5-5")["thinking"])

    print("the live request carries those options")
    for model in ("claude-haiku-4-5-20251001", "claude-haiku-5-5"):
        c = ScriptClient([([text_ev("Hello there. "), stop_ev("text")],
                           NS(stop_reason="end_turn",
                              content=[NS(type="text", text="Hello there.")]))])
        b = make_brain(model, c)
        b.respond("how are you")
        req = c.requests[0]
        want = B.claude_options(model)
        check(f"{model}: request has exactly the options",
              all(req.get(k) == v for k, v in want.items())
              and ("thinking" in req) == ("thinking" in want)
              and ("output_config" in req) == ("output_config" in want), str(
                  {k: req.get(k) for k in ("max_tokens", "thinking", "output_config")}))
        check(f"{model}: last message is a user turn (no prefill)",
              req["messages"][-1]["role"] == "user")
        check(f"{model}: system still cached",
              req["system"][0].get("cache_control") == {"type": "ephemeral"})

    print("thinking blocks: never spoken, passed back unmodified")
    think = NS(type="thinking", thinking="", signature="sig-abc123")
    tool = NS(type="tool_use", id="tu_1", name="tell_joke", input={})
    round1 = ([NS(type="thinking", thinking="secret plan"), NS(type="signature", signature="sig-abc123"),
               stop_ev("thinking"), stop_ev("tool_use")],
              NS(stop_reason="tool_use", content=[think, tool]))
    round2 = ([text_ev("Here's one for you. "), stop_ev("text")],
              NS(stop_reason="end_turn", content=[NS(type="text", text="Here's one for you.")]))
    c = ScriptClient([round1, round2])
    b = make_brain("claude-haiku-5-5", c)
    B.commands.run_tool = (lambda orig: (lambda ctx, n, i: "A joke." if n == "tell_joke"
                                         else orig(ctx, n, i)))(B.commands.run_tool)
    spoken = []
    r = b.respond("why do zebras have stripes", on_sentence=spoken.append)
    check("reply is only the text", r["reply"] == "Here's one for you.", r["reply"])
    check("nothing from the thinking was spoken",
          not any("secret" in s or "sig" in s for s in spoken), str(spoken))
    sent = c.requests[1]["messages"]
    asst = [m for m in sent if m["role"] == "assistant"][-1]["content"]
    check("round 2 replays the assistant content as returned",
          len(asst) == 2 and asst[0].type == "thinking"
          and asst[0].signature == "sig-abc123" and asst[0].thinking == ""
          and asst[1].type == "tool_use", repr(asst))
    check("tool result follows it", sent[-1]["role"] == "user"
          and sent[-1]["content"][0]["tool_use_id"] == "tu_1")
    check("history keeps text only (no thinking replayed next turn)",
          all(isinstance(m["content"], str) for m in b._history))

    print("refusal: a kind line, not an outage")
    refusal = NS(stop_reason="refusal", content=[],
                 stop_details=NS(type="refusal", category="general_harms",
                                 explanation="x"))
    local = NS(available=lambda: True, model="qwen", warm=lambda *a, **k: None,
               messages=NS(stream=lambda **kw: (_ for _ in ()).throw(
                   AssertionError("local model must not be asked"))))
    c = ScriptClient([([], refusal)])
    b = make_brain("claude-haiku-5-5", c, local=local)
    spoken = []
    r = b.respond("something it declines", on_sentence=spoken.append)
    check("says the refusal line once", spoken == [B.REFUSAL_LINE], str(spoken))
    check("reply is the refusal line", r["reply"] == B.REFUSAL_LINE)
    check("source stays claude (not error)", r["source"] == "claude", r["source"])
    check("category reported", r.get("refused") == "general_harms", str(r.get("refused")))
    check("no cloud->local fallback armed", b._cloud_failed_at == 0.0)
    check("not remembered", b._history == [])
    check("no 'trouble reaching my brain'", "trouble" not in r["reply"])

    print("refusal mid-sentence: spoken sentences stand, the cut-off half is dropped")
    mid = NS(stop_reason="refusal", content=[NS(type="text", text="Well, that is a")],
             stop_details=NS(type="refusal", category=None, explanation=None))
    c = ScriptClient([([text_ev("Sure, I can tell you about that. Well, that is a")], mid)])
    b = make_brain("claude-haiku-5-5", c)
    spoken = []
    r = b.respond("tell me about it", on_sentence=spoken.append)
    check("the half sentence is not spoken",
          not any("that is a" in s for s in spoken), str(spoken))
    check("no refusal line on top of speech already said",
          B.REFUSAL_LINE not in spoken, str(spoken))
    check("unknown category reported as 'unknown'", r.get("refused") == "unknown")

    print("refusal after a tool ran: actions kept")
    c = ScriptClient([([stop_ev("tool_use")],
                       NS(stop_reason="tool_use",
                          content=[NS(type="tool_use", id="tu_9", name="tell_joke", input={})])),
                      ([], refusal)])
    b = make_brain("claude-haiku-5-5", c)
    r = b.respond("explain how volcanoes work")
    check("actions list the tool", r["actions"] == ["tell_joke"], str(r["actions"]))
    check("refusal line used", r["reply"] == B.REFUSAL_LINE)

    print("haiku 4.5 unchanged: a cloud failure still falls back to local")
    boom = NS(stream=lambda **kw: (_ for _ in ()).throw(RuntimeError("net down")))
    loc = ScriptClient([([text_ev("Local answer. "), stop_ev("text")],
                         NS(stop_reason="end_turn",
                            content=[NS(type="text", text="Local answer.")]))])
    loc.available, loc.model, loc.warm = (lambda: True), "qwen", (lambda *a, **k: None)
    b = make_brain("claude-haiku-4-5-20251001", NS(messages=boom), local=loc)
    r = b.respond("what is a robot")
    check("fell back to local", r["source"] == "local", r["source"])
    check("outage announced", r.get("announced") is True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
