#!/usr/bin/env python3
"""Smart fillers: what FRED says while a model works fits what was asked.

  * questions are sorted into the right kind of wait (lookup, look, self,
    create, think, chat) — the table below is the spec
  * a fast chit-chat answer gets no filler at all; a slow one gets a short
    "Umm..." and never "let me think"
  * a lookup gets "Let me check."-style lines at once
  * the model starting a search mid-turn upgrades the filler, once
  * the model's own "Let me check that for you." after FRED already said a
    filler is dropped; a real first sentence never is
  * smart_fillers off: the fixed earcon_text, exactly as before
  * the brain reports a tool start only before anything was said

No audio, no API: the sound and the brain are fakes.

    python3 tools/test_fillers.py
"""
from __future__ import annotations

import random
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import assistant as A                          # noqa: E402
from inmoov import brain as B                              # noqa: E402
from inmoov import fillers as F                            # noqa: E402

sys.path.insert(0, str(ROOT / "tools"))
from test_thinking_earcon import FakeController, FakeSound  # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


CASES = [
    # lookup: the web or the weather
    ("what's the weather like tomorrow", "lookup"),
    ("is it going to rain today", "lookup"),
    ("who won the bears game last night", "lookup"),
    ("what's the latest news", "lookup"),
    ("can you look up how tall the sears tower is", "lookup"),
    ("what's going on in chicago this weekend", "lookup"),
    # look: the camera
    ("what do you see", "look"),
    ("what am i holding", "look"),
    ("who's this with me", "look"),
    ("what color is my shirt", "look"),
    ("how many fingers am i holding up", "look"),
    ("what is this", "look"),
    # self: his own body
    ("how hot is your processor", "self"),
    ("check your servos", "self"),
    ("are you ok", "self"),
    # create
    ("draw me a dragon", "create"),
    ("can you make a picture of a cat on the moon", "create"),
    # think
    ("why is the sky blue", "think"),
    ("how do airplanes stay up", "think"),
    ("explain black holes", "think"),
    ("what's 17 times 23", "think"),
    ("what would happen if the moon disappeared", "think"),
    ("tell me a story about a robot", "think"),
    ("what's the biggest animal in the world", "think"),
    ("how many legs does a spider have", "think"),
    # chat: answer fast, no "let me think"
    ("how are you", "chat"),
    ("what's your name", "chat"),
    ("do you like pizza", "chat"),
    ("what's your favorite color", "chat"),
    ("you're funny", "chat"),
    ("hi fred", "chat"),
    ("i love you", "chat"),
]


class ScriptBrain:
    """Plays a turn as a script: [("think", kind, slow) | ("wait", s) |
    ("say", sentence)]. Records nothing; the sound fake does that."""
    def __init__(self, script):
        self.script = script

    def respond(self, text, on_sentence=None, on_thinking=None):
        said = []
        for step in self.script:
            if step[0] == "think":
                on_thinking(*step[1:])
            elif step[0] == "wait":
                time.sleep(step[1])
            else:
                said.append(step[1])
                on_sentence(step[1])
        return {"reply": " ".join(said), "source": "claude", "actions": []}

    def ai_available(self):
        return True


def run(script, **kw):
    s = FakeSound()
    a = A.Assistant(FakeController(), None, None, s, **kw)
    s.assistant = a
    a.brain = ScriptBrain(script)
    a._picker = F.Picker(random.Random(1))
    a.converse("q", source="text")
    return [p[len("/fake/"):-len(".wav")] for p, _ in s.played]


def main() -> int:
    print("questions sort into the right kind of wait")
    for text, want in CASES:
        got = F.classify(text)
        check(f"{text!r} -> {want}", got == want, f"got {got}")

    print("every kind has lines, and the picker never repeats itself back to back")
    p = F.Picker(random.Random(7))
    for kind, lines in F.LINES.items():
        check(f"{kind} has at least two lines", len(lines) >= 2)
        picks = [p.line(kind) for _ in range(20)]
        check(f"{kind}: no line twice running",
              all(x != y for x, y in zip(picks, picks[1:])), str(picks[:6]))
    check("chit-chat never says 'think'",
          not any("think" in x.lower() for x in F.LINES["chat"]))

    print("a fast chit-chat answer: no filler at all")
    played = run([("think", "chat", False), ("wait", 0.3), ("say", "I'm great!")])
    check("just the answer", played == ["I'm great!"], str(played))

    print("a slow chit-chat answer: a short 'Umm', then the answer")
    played = run([("think", "chat", False), ("wait", F.CHAT_DELAY + 0.3),
                  ("say", "I'm great!")])
    check("filler then answer", len(played) == 2 and played[0] in F.LINES["chat"]
          and played[1] == "I'm great!", str(played))

    print("chit-chat on the local model: no waiting for the filler")
    played = run([("think", "chat", True), ("wait", 0.3), ("say", "Hi.")])
    check("the slow backend fills at once", played[:1] and played[0] in F.LINES["chat"],
          str(played))

    print("a lookup: 'Let me check' at once")
    played = run([("think", "lookup", False), ("wait", 0.3), ("say", "It's sunny.")])
    check("lookup line first", played[0] in F.LINES["lookup"], str(played))

    print("the model starts a search mid-turn: the filler is upgraded")
    played = run([("think", "chat", False), ("wait", 0.1), ("think", "lookup", True),
                  ("wait", 0.3), ("say", "There's a parade.")])
    check("the search line replaces the pending 'Umm'",
          played[0] in F.LINES["lookup"] and played[-1] == "There's a parade.", str(played))
    played = run([("think", "chat", False), ("wait", F.CHAT_DELAY + 0.15),
                  ("think", "lookup", True), ("wait", 0.3), ("say", "There's a parade.")])
    check("'Umm...' already said: then 'Let me check.', then the answer",
          len(played) == 3 and played[0] in F.LINES["chat"]
          and played[1] in F.LINES["lookup"], str(played))
    played = run([("think", "lookup", False), ("wait", 0.15), ("think", "lookup", True),
                  ("wait", 0.2), ("say", "Sunny.")])
    check("the same kind twice is said once", played[1:] == ["Sunny."] and len(played) == 2,
          str(played))

    print("the model's own announcement after a filler is dropped")
    played = run([("think", "lookup", False), ("wait", 0.15),
                  ("say", "Let me check the weather for you."), ("say", "It's 70 and sunny.")])
    check("one 'let me check', not two", played[1:] == ["It's 70 and sunny."], str(played))
    played = run([("think", "chat", False), ("wait", 0.1),
                  ("say", "Let me check the weather for you."), ("say", "It's sunny.")])
    check("...but kept when no filler was said (it *is* the filler)",
          played == ["Let me check the weather for you.", "It's sunny."], str(played))
    played = run([("think", "lookup", False), ("wait", 0.15),
                  ("say", "It's sunny."), ("say", "Let me check the radar too.")])
    check("never dropped once the answer has started",
          played[1:] == ["It's sunny.", "Let me check the radar too."], str(played))
    check("a long sentence is not an announcement",
          not F.is_announcement("Let me check, the moon is about two hundred and "
                                "thirty nine thousand miles from Earth."))

    print("smart_fillers off: the fixed line, as before")
    played = run([("think", "chat", False), ("wait", 0.3), ("say", "Hi.")],
                 smart_fillers=False)
    check("earcon_text, at once", played == [A.EARCON_TEXT, "Hi."], str(played))

    print("the brain names the tool the model started, only before it spoke")

    class Ev(types.SimpleNamespace):
        pass

    class Stream:
        def __init__(self, events, text):
            self.events, self.text = events, text

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(self.events)

        def get_final_message(self):
            return types.SimpleNamespace(
                stop_reason="end_turn",
                content=[types.SimpleNamespace(type="text", text=self.text)])

    def brain_with(events, text="Sunny."):
        ctx = types.SimpleNamespace(controller=None, led=None, tracker=None,
                                    sound=None, sensors=None, event=None,
                                    camera=None, diagnostic=None)
        b = B.Brain(ctx)
        b.backend = "claude"
        b._client = types.SimpleNamespace(messages=types.SimpleNamespace(
            stream=lambda **k: Stream(events, text)))
        return b

    start = Ev(type="content_block_start",
               content_block=types.SimpleNamespace(type="server_tool_use", name="web_search"))
    stop = Ev(type="content_block_stop", content_block=types.SimpleNamespace(type="text"))
    calls = []
    brain_with([start, Ev(type="text", text="Sunny."), stop]).respond(
        "what's up in town", on_thinking=lambda *a: calls.append(a))
    check("first the question's kind, then the search",
          calls == [("chat", False), ("lookup", True)], str(calls))
    calls = []
    brain_with([Ev(type="text", text="Let me look it up. "), stop, start,
                Ev(type="text", text="Sunny."), stop]).respond(
        "what's up in town", on_thinking=lambda *a: calls.append(a))
    check("a search after the model already spoke changes nothing",
          calls == [("chat", False)], str(calls))
    move = Ev(type="content_block_start",
              content_block=types.SimpleNamespace(type="tool_use", name="nod"))
    calls = []
    brain_with([move, Ev(type="text", text="Yes."), stop]).respond(
        "show me you agree with that", on_thinking=lambda *a: calls.append(a))
    check("a nod needs no filler", calls == [("chat", False)], str(calls))

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
