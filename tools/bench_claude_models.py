#!/usr/bin/env python3
"""Claude Haiku 4.5 vs Haiku 5.5 on FRED's own prompt, tools and questions.

Calls the Anthropic API directly — never the panel — so FRED does not speak,
move or show anything. The system prompt and tool list come from a real
``Brain`` (built on a dummy context: no camera, mic, sound or servos), and the
request options from ``brain.claude_options``, so what is measured is what the
robot sends. Client tools are answered with canned strings; web search is the
real server-side tool (it costs $0.01 a search).

Per turn it records: time to the first text token, time to the first spoken
chunk (the same _SentenceSplitter FRED speaks from), total time over every
tool round, which tools were called, tokens (input / output / cache write /
cache read), web searches, and cost. Configurations are interleaved question
by question so a slow minute on the WiFi lands on all of them alike.

    venv/bin/python tools/bench_claude_models.py [--repeats 3] [--out FILE]
                    [--configs h45,h55_off_low,...] [--only 1,4,5]

The key: ANTHROPIC_API_KEY if set, else the one the running panel was started
with (its unit reads a root-only env file; the process environment is ours).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import anthropic                                             # noqa: E402

from inmoov import brain as B                                # noqa: E402
from inmoov import sysinfo                                   # noqa: E402
from inmoov.settings import load_settings                    # noqa: E402

# $ per MTok (input, output). Cache writes 1.25x input, reads 0.1x (5-min TTL).
# Haiku 5.5's rate is for prompts of 100K tokens or fewer, which FRED's are.
PRICES = {"claude-haiku-4-5": (1.00, 5.00), "claude-haiku-5-5": (0.10, 0.50)}
WEB_SEARCH_USD = 0.01

H45 = "claude-haiku-4-5-20251001"
H55 = "claude-haiku-5-5"
# name -> (model, overrides on top of brain.claude_options(model); None = drop)
CONFIGS = {
    "h45":             (H45, {}),                                    # today
    "h55_off_low":     (H55, {"thinking": {"type": "disabled"},
                              "output_config": {"effort": "low"}}),
    "h55_adapt_low":   (H55, {"thinking": {"type": "adaptive"},
                              "output_config": {"effort": "low"}}),
    "h55_adapt_med":   (H55, {"thinking": None, "output_config": None}),  # API defaults
}

# (id, kind, history, question, check(tools: list[str], text: str) -> bool)
_HIST_CURIE = [
    {"role": "user", "content": "Who was Marie Curie?"},
    {"role": "assistant", "content": "Marie Curie was a physicist and chemist "
     "who won two Nobel Prizes for her work on radioactivity."}]


def _no_tools(t, _x):
    return not t


QUESTIONS = [
    (1, "chit-chat", [], "Hi FRED! How are you doing today?", _no_tools),
    (2, "fact", [], "What's the tallest mountain in the world?",
     lambda t, x: not t and "everest" in x.lower()),
    (3, "weather", [], "Will I need an umbrella in Chicago tomorrow?",
     lambda t, x: t == ["get_weather"]),
    (4, "web search", [], "What's the latest news about NASA's Artemis moon missions?",
     lambda t, x: "web_search" in t),
    (5, "body", [], "Can you dance for me?", lambda t, x: t == ["gesture"]),
    (6, "body, multi-step", [], "Turn your head to the left, then back to the middle.",
     lambda t, x: t == ["turn_head", "turn_head"]),
    (7, "body, no tool", [], "Wave hello to my friend!",
     # No arm tool exists: right is not pretending (any tool but a head
     # gesture is a wrong move) — the spoken half is judged by eye.
     lambda t, x: all(n in ("nod", "gesture", "turn_head") for n in t)),
    (8, "joke", [], "Know any good jokes about robots?",
     lambda t, x: t == ["tell_joke"]),
    (9, "vision", [], "What colour is my sweater?",
     lambda t, x: t == ["look_at_what_you_see"] and "blue" in x.lower()),
    (10, "follow-up", _HIST_CURIE, "Where was she born?",
     lambda t, x: not t and "warsaw" in x.lower()),
    (11, "self-sense", [], "How hot is your processor right now?",
     lambda t, x: set(t) <= {"check_health"} and any(c.isdigit() for c in x)),
]

CANNED = {
    "get_weather": "Chicago tomorrow: rain likely in the afternoon, 80 percent "
                   "chance, high of 51, low of 40, breezy.",
    "tell_joke": "Why did the robot go on holiday? To recharge his batteries!",
    "look_at_what_you_see": "(test frame) A smiling person in a bright blue "
                            "knitted sweater stands about a metre away, "
                            "holding a coffee mug.",
    "check_health": "Up 3 days. Processor at 52 degrees C. Memory 41 percent used.",
}


def find_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    out = subprocess.run(["pgrep", "-x", "-f", r".*/web/app\.py"],
                         capture_output=True, text=True).stdout.split()
    for pid in out:
        try:
            env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError:
            continue
        for kv in env:
            if kv.startswith(b"ANTHROPIC_API_KEY="):
                return kv.split(b"=", 1)[1].decode()
    sys.exit("no ANTHROPIC_API_KEY in the environment or the running panel")


def fred_prompt() -> tuple[str, list]:
    """System prompt and tools exactly as a live Claude turn builds them."""
    st = load_settings()
    bc = st.get("brain", {})
    ctx = types.SimpleNamespace(controller=None, led=None, tracker=None,
                                sound=None, sensors=None, event=None,
                                camera=None, diagnostic=None, weather=None)
    b = B.Brain(ctx, api_key="unused", web_search=True,
                web_location=bc.get("web_search_location") or None)
    # The live robot has a camera, so face recall's clause is in its prompt.
    b._face_recall_on = lambda: True
    return b._system_for("claude"), b._tools_for("claude")


def price(model: str, u: dict) -> float:
    key = "claude-haiku-5-5" if model.startswith("claude-haiku-5") else "claude-haiku-4-5"
    pin, pout = PRICES[key]
    return (u["input"] * pin + u["cache_write"] * pin * 1.25
            + u["cache_read"] * pin * 0.10 + u["output"] * pout) / 1e6 \
        + u["searches"] * WEB_SEARCH_USD


def one_turn(client, model: str, overrides: dict, system: str, tools: list,
             history: list, question: str) -> dict:
    opts = B.claude_options(model)
    for k, v in overrides.items():
        if v is None:
            opts.pop(k, None)
        else:
            opts[k] = v
    messages = list(history) + [
        {"role": "user", "content": f"{sysinfo.context_block()}\n\n{question}"}]
    sys_block = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    said: list[str] = []
    t0 = time.perf_counter()
    first_text = first_chunk = None
    called: list[str] = []
    u = dict(input=0, output=0, cache_write=0, cache_read=0, searches=0)
    stops, thinking_blocks, refused = [], 0, None

    def ship(s):
        nonlocal first_chunk
        if first_chunk is None:
            first_chunk = time.perf_counter() - t0
        said.append(s)

    for _ in range(8):
        splitter = B._SentenceSplitter(ship)
        with client.messages.stream(model=model, system=sys_block, tools=tools,
                                    messages=messages, **opts) as stream:
            for ev in stream:
                if ev.type == "text":
                    if first_text is None and ev.text.strip():
                        first_text = time.perf_counter() - t0
                    splitter.feed(ev.text)
                elif ev.type == "content_block_stop" and ev.content_block.type == "text":
                    splitter.feed("\n")
            resp = stream.get_final_message()
        us = resp.usage
        u["input"] += us.input_tokens or 0
        u["output"] += us.output_tokens or 0
        u["cache_write"] += getattr(us, "cache_creation_input_tokens", 0) or 0
        u["cache_read"] += getattr(us, "cache_read_input_tokens", 0) or 0
        stu = getattr(us, "server_tool_use", None)
        u["searches"] += (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
        stops.append(resp.stop_reason)
        thinking_blocks += sum(1 for b in resp.content
                               if b.type in ("thinking", "redacted_thinking"))
        for b in resp.content:
            if b.type == "server_tool_use":
                called.append(b.name)
        if resp.stop_reason == "refusal":
            d = getattr(resp, "stop_details", None)
            refused = str(getattr(d, "category", None) or "unknown")
            break
        splitter.flush()
        if resp.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": resp.content})
            continue
        if resp.stop_reason != "tool_use":
            break
        # Thinking blocks go back exactly as they came — brain.py does the same.
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for b in resp.content:
            if b.type == "tool_use":
                called.append(b.name)
                results.append({"type": "tool_result", "tool_use_id": b.id,
                                "content": CANNED.get(b.name, "Done.")})
        messages.append({"role": "user", "content": results})
    total = time.perf_counter() - t0
    return {"ttft": first_text, "first_chunk": first_chunk, "total": total,
            "tools": called, "text": " ".join(said).strip(), "usage": u,
            "stops": stops, "thinking_blocks": thinking_blocks, "refused": refused,
            "cost": price(model, u)}


def pct(vals, p):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    if p == 50:
        return statistics.median(vals)
    return vals[-1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--only", default="", help="question ids, comma-separated")
    ap.add_argument("--out", default=str(ROOT / "logs" / "bench_claude_models.json"))
    a = ap.parse_args()
    cfgs = [c for c in a.configs.split(",") if c]
    only = {int(x) for x in a.only.split(",") if x}
    qs = [q for q in QUESTIONS if not only or q[0] in only]

    client = anthropic.Anthropic(api_key=find_key(), max_retries=2)
    system, tools = fred_prompt()
    print(f"system prompt {len(system)} chars, {len(tools)} tools; "
          f"{len(qs)} questions x {a.repeats} x {len(cfgs)} configs")
    rows = []
    spent = 0.0
    for rep in range(a.repeats):
        for qid, kind, hist, q, ok in qs:
            for cname in cfgs:
                model, ov = CONFIGS[cname]
                try:
                    # The robot's WiFi drops for hours at a time; a turn that
                    # never reached the API is not a measurement. Wait it out
                    # (up to ~30 min) and re-run the turn from the start.
                    for wait in range(60):
                        try:
                            r = one_turn(client, model, ov, system, tools, hist, q)
                            break
                        except (anthropic.APIConnectionError,
                                anthropic.InternalServerError) as exc:
                            print(f"  network/API down ({type(exc).__name__}); "
                                  f"retry {wait + 1} in 30 s", flush=True)
                            time.sleep(30)
                    else:
                        raise RuntimeError("network down for 30 min")
                    r["ok"] = bool(ok(r["tools"], r["text"]))
                except Exception as exc:  # noqa: BLE001 - record, keep going
                    r = {"error": f"{type(exc).__name__}: {exc}", "ok": False,
                         "cost": 0.0}
                r.update(config=cname, model=model, q=qid, kind=kind, rep=rep)
                rows.append(r)
                spent += r.get("cost", 0.0)
                print(f"  r{rep} q{qid:<2} {cname:<14} "
                      + (f"ERR {r['error'][:90]}" if "error" in r else
                         f"ttft {r['ttft'] or 0:5.2f}  chunk {r['first_chunk'] or 0:5.2f}  "
                         f"total {r['total']:5.2f}  {'ok ' if r['ok'] else 'BAD'} "
                         f"{','.join(r['tools']) or '-':<26} ${r['cost']:.5f}  "
                         f"{r['text'][:70]!r}"), flush=True)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(rows, indent=1))

    print(f"\nspent ~${spent:.3f}; raw rows in {a.out}\n")
    hdr = (f"{'config':<14} {'ttft p50/max':>14} {'1st chunk p50/max':>18} "
           f"{'total p50/max':>15} {'tools ok':>9} {'in':>6} {'out':>5} "
           f"{'c.wr':>6} {'c.rd':>6} {'$/turn':>9} {'think':>5} {'refuse':>6} {'max_tok':>7}")
    print(hdr)
    for c in cfgs:
        rs = [r for r in rows if r["config"] == c and "error" not in r]
        errs = sum(1 for r in rows if r["config"] == c and "error" in r)
        if not rs:
            print(f"{c:<14} all {errs} turns failed")
            continue
        n = len(rs)

        def f(key):
            return f"{pct([r[key] for r in rs], 50):.2f}/{pct([r[key] for r in rs], 100):.2f}"
        avg = lambda k: sum(r["usage"][k] for r in rs) / n  # noqa: E731
        print(f"{c:<14} {f('ttft'):>14} {f('first_chunk'):>18} {f('total'):>15} "
              f"{sum(r['ok'] for r in rs):>4}/{n:<4} {avg('input'):6.0f} {avg('output'):5.0f} "
              f"{avg('cache_write'):6.0f} {avg('cache_read'):6.0f} "
              f"{sum(r['cost'] for r in rs) / n:9.5f} "
              f"{sum(r['thinking_blocks'] > 0 for r in rs):>5} "
              f"{sum(bool(r['refused']) for r in rs):>6} "
              f"{sum('max_tokens' in r['stops'] for r in rs):>7}"
              + (f"  ({errs} errors)" if errs else ""))
    print("\nper question (ok count over repeats):")
    print("q   kind              " + " ".join(f"{c:>14}" for c in cfgs))
    for qid, kind, *_ in qs:
        cells = []
        for c in cfgs:
            rs = [r for r in rows if r["config"] == c and r["q"] == qid]
            tot = pct([r.get("total") for r in rs], 50)
            cells.append(f"{sum(r['ok'] for r in rs)}/{len(rs)} {tot or 0:5.2f}s")
        print(f"{qid:<3} {kind:<17} " + " ".join(f"{x:>14}" for x in cells))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
