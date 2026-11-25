"""What FRED says to fill the silence while a model works — chosen to fit the question.

The earcon (V1) used to be one line for every turn: "Hmm, let me think." It is
the right thing to say before "why is the sky blue?" and the wrong thing before
"how are you?" — Claude answers that in ~0.6 s, so he announced deep thought
and then blurted the answer straight after, which sounds like a glitch rather
than a pause. Before a weather question the honest line is "Checking."; before
"what am I holding?" it is "Let me look."

So the line is picked from what was asked, before any model has seen it:

  lookup  the web or the weather       "Let me check."     at once — a search is seconds
  look    the camera                   "Let me look."      at once — a frame + a round trip
  self    his own temperature/health   "Let me check."     at once — a tool round trip
  create  a picture                    "Ooh, let me get my paints."
  think   why / how / explain / maths  "Hmm, let me think."
  chat    everything else              "Umm..."            only after CHAT_DELAY of silence
  still   (never picked from text)     "Still thinking."   once, STILL_AFTER after a filler
                                                           ended with still no answer

Chit-chat waits: a fast answer is its own signal, and a filler in front of it
is the awkward case this module exists to fix. If the answer is slow anyway he
says a short "Umm..." that runs straight into it, the way a person would.

A turn can be *upgraded* once it is under way: the brain reports a tool the
model actually started (``tool_kind``), so "what's going on in Chicago?" that
the text rules took for chat still gets "Let me check." when the search starts.

Pure text in, text out: no audio, no model, safe to unit-test (test_fillers.py).
"""
from __future__ import annotations

import random
import re

# Seconds of silence each kind waits before its line, on top of the panel's
# earcon_after. Only chat waits; for the rest the wait is known to be long.
CHAT_DELAY = 0.7
# Seconds of silence after a filler *ends* before the one "still working on it"
# line. Covers the long waits — a cloud that connects and then says nothing
# (up to the 8 s read timeout before the local brain takes over), a slow search
# — where one "Hmm, let me think." and then dead air reads as being ignored.
STILL_AFTER = 4.0
DELAYS = {"lookup": 0.0, "look": 0.0, "self": 0.0, "create": 0.0,
          "think": 0.0, "chat": CHAT_DELAY}

LINES: dict[str, tuple[str, ...]] = {
    "lookup": ("Let me check.", "Checking.", "One sec, let me look that up."),
    "look":   ("Let me look.", "Let me see.", "Let me take a look."),
    "self":   ("Let me check.", "One sec, checking."),
    "create": ("Ooh, let me get my paints.", "Ooh, fun. One moment."),
    "think":  ("Hmm, let me think.", "Let me think about that.", "Good question. Hmm."),
    "chat":   ("Umm...", "Hmm...", "Well..."),
    "still":  ("Still thinking.", "Almost there.", "Hang on, still working on it."),
}

# Tools the model can start mid-turn, and the kind of wait each one means.
# Movement tools are absent on purpose: a nod is instant and needs no filler.
TOOL_KINDS = {
    "web_search": "lookup", "get_weather": "lookup",
    "look_at_what_you_see": "look",
    "check_health": "self", "read_sensors": "self", "diagnostic": "self",
    "make_picture": "create",
}

_RULES: list[tuple[str, re.Pattern]] = [
    # Order matters: first match wins. Vision before lookup ("look at this"
    # is not a search), self before think ("how hot is your processor").
    ("create", re.compile(
        r"\b(draw|paint|sketch)\b|\b(make|create)\b.{0,20}\b(picture|painting|drawing|image)\b"
        r"|\bpicture of\b", re.I)),
    ("look", re.compile(
        r"\bwhat (do|can) you see\b|\b(can|do) you see\b|\blook at (me|this|that|my)\b"
        r"|\bwhat am i (holding|wearing|doing)\b|\bwho('?s| is) (this|that|here|with me|in front)\b"
        r"|\bwhat colou?r (is|are) (my|this|that|these)\b|\bhow many fingers\b"
        r"|\bdescribe (me|this|what)\b|\bwhat('?s| is) (this|that)\b(?!.{0,6}\b(song|word|mean))"
        r"|\bwhat do i look like\b|\bhow do i look\b", re.I)),
    ("self", re.compile(
        r"\byour (temperature|temp|cpu|processor|chip|battery|health|systems?|servos?"
        r"|sensors?|motors?|fans?)\b|\bhow hot are you\b|\bcheck yourself\b"
        r"|\bdiagnos|\bself.?test\b|\bare you (ok|okay|working|broken)\b", re.I)),
    ("lookup", re.compile(
        r"\b(weather|forecast|raining|snowing|rain|snow|news|headlines?|scores?|stocks?"
        r"|traffic|election)\b|\bwho won\b|\blook (it |that )?up\b|\bsearch\b|\bgoogle\b"
        r"|\b(latest|current(ly)?|right now|tonight|this (week|weekend)"
        r"|yesterday|last night)\b|\bhow much (does|is|are) .{0,30}\b(cost|worth)\b"
        r"|\bprice of\b|\bwhat time (does|is) .{0,30}\b(open|close|start|game|show)\b"
        r"|\bwhen (is|does) the next\b|\bhappening\b|\bgoing on in\b", re.I)),
    ("think", re.compile(
        r"^\s*(why|how come)\b|\bwhy (is|are|do|does|did|can|can't|would)\b"
        r"|\bhow (does|do|did|would|could|can|is it)\b|\bhow are (?!you\b)"
        r"|\bexplain\b|\bwhat (would|if|happens)\b|\bshould i\b|\bdifference between\b"
        r"|\b(better|bigger|faster|smarter|stronger) than\b|\bcompare\b|\bcalculate\b"
        r"|\d+\s*(times|plus|minus|divided by|x|\*|\+|-|/)\s*\d+"
        r"|\bsquare root\b|\briddle\b|\b(write|make up|tell) (me )?a (story|poem|song)\b"
        r"|\bhow (many|much|long|far|big|old|fast)\b|\bmeaning of\b"
        r"|\bwhat('?s| is) the (biggest|smallest|fastest|tallest|oldest|best|largest|longest)\b",
        re.I)),
]


def classify(text: str) -> str:
    """The kind of wait ``text`` will cause: one of the LINES keys."""
    t = " ".join((text or "").split())
    for kind, rx in _RULES:
        if rx.search(t):
            return kind
    return "chat"


def tool_kind(name: str) -> str | None:
    """The filler kind a tool means, or None for tools that need no filler."""
    return TOOL_KINDS.get(name or "")


class Picker:
    """Chooses a line for a kind, never the same line twice running — a robot
    that says "Let me check." identically every time sounds like a recording."""

    def __init__(self, rng: random.Random | None = None):
        self._rng = rng or random.Random()
        self._last: dict[str, str] = {}

    def line(self, kind: str) -> str:
        options = LINES.get(kind) or LINES["think"]
        fresh = [o for o in options if o != self._last.get(kind)] or list(options)
        pick = self._rng.choice(fresh)
        self._last[kind] = pick
        return pick


def all_lines() -> list[str]:
    """Every line, once — what warm-up renders into the TTS cache."""
    seen: list[str] = []
    for options in LINES.values():
        for o in options:
            if o not in seen:
                seen.append(o)
    return seen


# A model's own opening sentence that only announces a wait ("Let me check
# the weather for you."). After FRED has already said a filler it is the same
# thing twice, so the assistant drops it — but only that: short, and nothing
# in it but the announcement.
_ANNOUNCE = re.compile(
    r"^\s*(ok(ay)?,?\s+|sure,?\s+|alright,?\s+|great,?\s+)?"
    r"(let me (check|look|see|think|find|search|take a look|look that up|get)"
    r"|i('ll| will) (check|look|search|find)|one (sec|second|moment)|checking|hmm+|umm+)\b",
    re.I)


def is_announcement(sentence: str) -> bool:
    s = (sentence or "").strip()
    return bool(s) and len(s.split()) <= 9 and bool(_ANNOUNCE.match(s))
