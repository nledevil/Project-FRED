#!/usr/bin/env python3
"""Field-test mode records what a field test needs, and nothing when it is off.

  * off: no file is written, turns cost nothing
  * on: one row per turn with heard text, both engines' words, route, the
    filler that played, timings (model, filler, first sentence, first audio),
    the brain's model/tokens, and interruptions with their reason
  * the operator's 👍/👎 attaches to the last turn; notes and health land too
  * tools/fieldtest_report.py reads it all and produces a fix list

No audio, no API, no hardware.

    python3 tools/test_fieldlog.py
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from inmoov import assistant as A                          # noqa: E402
from inmoov import fieldlog as FL                          # noqa: E402
from inmoov import fillers as F                            # noqa: E402
from test_thinking_earcon import FakeController, FakeSound  # noqa: E402
import fieldtest_report as R                               # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


class ScriptBrain:
    def __init__(self, script, info=None):
        self.script, self.info = script, info or {}
        self.turn_info = {}

    def respond(self, text, on_sentence=None, on_thinking=None):
        self.turn_info = dict(self.info)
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


def make(log, script, info=None):
    s = FakeSound()
    a = A.Assistant(FakeController(), None, None, s)
    s.assistant = a
    a.brain = ScriptBrain(script, info)
    a._picker = F.Picker(random.Random(2))
    return a, s


def rows(d: Path) -> list[dict]:
    out = []
    for f in sorted(d.glob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
    return out


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    log = FL.FieldLog(tmp / "ft", enabled=False)
    FL._LOG = log                                   # the module singleton the assistant uses

    print("off: nothing is written")
    a, _ = make(log, [("think", "chat", False), ("say", "Hi.")])
    a.converse("hello", source="text")
    check("no files", rows(tmp / "ft") == [])
    check("a turn while off is the null turn", log.begin("x", "voice") is FL.NULL_TURN)

    print("on: a slow lookup turn is recorded in full")
    log.set(True, by="test")
    info = {"backend": "claude", "model": "claude-haiku-4-5-20251001",
            "input_tokens": 300, "cache_read_input_tokens": 1200, "output_tokens": 40,
            "web_searches": 1, "tool_waits": ["lookup"]}
    a, _ = make(log, [("think", "lookup", False), ("wait", 0.3),
                      ("say", "Let me check that."), ("say", "It's sunny and 70.")], info)
    a.listener.last_hearing = {"vosk": "what's the whether", "refined": "what's the weather",
                               "asr_s": 0.12, "secs": 1.6, "path": "refined"}
    a.converse("what's the weather", source="voice")
    r = [x for x in rows(tmp / "ft") if x["kind"] == "turn"]
    check("one turn row", len(r) == 1, str(len(r)))
    t = r[0] if r else {}
    check("heard + route + reply", t.get("heard") == "what's the weather"
          and t.get("route") == "claude" and t.get("reply") == "It's sunny and 70.", str(t))
    check("both engines' words", (t.get("hearing") or {}).get("vosk") == "what's the whether")
    check("the filler that played", (t.get("fillers") or [{}])[0].get("kind") == "lookup",
          str(t.get("fillers")))
    check("the dropped duplicate announcement", t.get("dropped") == ["Let me check that."])
    at = t.get("at", {})
    check("timings in order: model ≤ filler ≤ first sentence ≤ first audio ≤ end",
          all(k in at for k in ("model", "filler", "first_sentence", "first_audio", "end"))
          and at["model"] <= at["filler"] <= at["first_sentence"] <= at["first_audio"] <= at["end"],
          str(at))
    check("the brain's model and tokens", (t.get("brain") or {}).get("output_tokens") == 40)

    print("an interruption is recorded with its reason")
    a, _ = make(log, [("think", "think", False), ("wait", 0.1),
                      ("say", "Well, the sky is blue because of Rayleigh scattering."),
                      ("say", "Sunlight hits the air and blue scatters most of all.")])
    real_play = a._sound.play_file
    a._sound.CLIP = 0.4
    threading.Timer(0.6, lambda: a.interrupt("walked_away")).start()
    a.converse("why is the sky blue", source="voice")
    t = [x for x in rows(tmp / "ft") if x["kind"] == "turn"][-1]
    check("walked_away recorded", t.get("interrupted") == "walked_away", str(t.get("interrupted")))
    check("...with when", "interrupted" in t.get("at", {}))

    print("operator flags, notes and health")
    f = log.flag("bad", "too slow")
    check("the 👎 lands on the last turn", f["turn"] == t["id"] and f["heard"] == "why is the sky blue",
          str(f))
    log.note("gym got loud")
    log.set_health_source(lambda: {"soc_c": 71.0, "internet": False})
    log.sample_health()
    kinds = [x["kind"] for x in rows(tmp / "ft")]
    check("flag, note, health and session rows", {"flag", "note", "health", "session"} <= set(kinds),
          str(kinds))
    log.set(False, by="test")
    n = len(rows(tmp / "ft"))
    log.note("after")
    log.flag("good")
    check("nothing after it is switched off", len(rows(tmp / "ft")) == n)

    print("the report reads it and makes a fix list")
    text = R.report(R.load([str(tmp / "ft")], None))
    for section in ("## Overview", "## Speed", "## Fillers", "## Hearing", "## Interruptions",
                    "## Operator flags", "## Cost", "## Health", "## Fix list"):
        check(f"has {section}", section in text)
    check("the 👎 note is in it", "too slow" in text)
    check("the engines' disagreement is in it", "what's the whether" in text)
    check("the walk-away is in the fix list", "walked away" in text.split("## Fix list")[1])
    check("internet drop flagged", "Internet was down" in text)
    check("cost counted", "Total ≈ **$0.01" in text, text.split("## Cost")[1][:300])
    check("an empty log says so", "No field-test rows" in R.report([]))

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
