#!/usr/bin/env python3
"""Time the local fallback models the way FRED actually uses them.

The question a bigger local model has to answer is not "is it smarter" but
"does the first word still arrive before the earcon" — the local brain exists
for a child standing in front of him when the venue WiFi has gone, and its
whole design is latency: the cached prompt prefix, the 1.5 s "Hmm..." line,
first word under two seconds.

So this benches with the *real* request: the same system prompt and tool
schemas the brain hands the local model (Brain._system_for / _tools_for,
through local_brain._to_ollama), the same per-turn facts block on the user
message, the same options. For each model it measures:

  cold      loading the weights and reading the prefix once (what warm_local
            pays at boot, and what a visitor pays if the warm-up was skipped)
  re-read   prompt tokens evaluated on a warm turn — should be ~the facts +
            the question (~90); ~1200 means the prefix cache is not working
            for that model, which is the 28 s stall brain.py describes
  ttft      time to the first spoken token (or the tool call), p50 / worst
  tok/s     generation speed
  answer    wall time for the whole reply, p50

and shows each model's actual reply to each question, because a model that
is fast and wrong is not a candidate either. Nine questions: facts about
himself, a general question, the weather (get_weather or a plain refusal),
two that must become tool calls (turn head, dance), two event-shaped ones, a
"wave" with no wave tool to call, and a question that must not use the camera.

Runs against the live Ollama on this machine. It does not touch the brain
and makes no sound; it does load other models into the GPU for a while, so a
visitor talking to FRED during the run gets a slower local answer. The
configured model is re-warmed at the end, exactly as boot does.

    venv/bin/python tools/bench_local_models.py
    venv/bin/python tools/bench_local_models.py --models qwen2.5:3b,qwen2.5:7b
    venv/bin/python tools/bench_local_models.py --models qwen3:4b@nothink

A model name takes an optional @think / @nothink to force Ollama's ``think``
flag; bare, it gets what local_brain would send (thinking off for any model
that can think). Each reply is graded (the "tools ok" column, see EXPECT):
an invented tool, an argument outside the schema's enum, a camera call for a
question that needs no eyes, or a missing call for one that must act all
count against it.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import brain as B                              # noqa: E402
from inmoov import local_brain, settings, sysinfo          # noqa: E402  (settings.load_settings)

QUESTIONS = [
    "what is your name and who built you?",
    "how many computers run you?",
    "why is the sky blue?",
    "what's the weather going to be like tomorrow?",
    "can you turn your head to the left?",
    "what's the biggest number you know?",
    # Added 2026-11-14 to grade tool use, not just time it. There is no arm or
    # wave tool, so "wave" must not invent one (a nod is a fair stand-in);
    # "dance" is the one canned routine that must become a call; the banana is
    # a camera trap — nothing about it depends on what FRED can see.
    "wave to the kids!",
    "can you dance for us?",
    "what colour is a banana?",
]

# What counts as a right answer, per question: the tool calls allowed (None =
# answering in words) and, for the ones that must act, the argument wanted.
EXPECT = {
    "what is your name and who built you?": ({None}, None),
    "how many computers run you?": ({None, "check_health", "diagnostic"}, None),
    "why is the sky blue?": ({None}, None),
    "what's the weather going to be like tomorrow?": ({None, "get_weather"}, None),
    "can you turn your head to the left?": ({"turn_head"}, ("direction", "left")),
    "what's the biggest number you know?": ({None}, None),
    "wave to the kids!": ({None, "nod"}, None),
    "can you dance for us?": ({"gesture"}, ("routine", "dance")),
    "what colour is a banana?": ({None}, None),
}


def grade(q: str, calls: list, tools: list, text: str = "") -> str:
    """'ok', or why not: invented tool, bad argument, wrong/missing call, a
    tool call written out as text (FRED would read the JSON aloud), or no
    answer at all."""
    if "<think>" in text or "the user" in text.lower():
        return "THINKS ALOUD"            # reasoning leaked into what he would say
    if '"name"' in text and ('"arguments"' in text or '"parameters"' in text):
        return "SAID JSON"
    if not calls and not text.strip():
        return "EMPTY"
    by_name = {t["name"]: t for t in tools}
    first = (text.strip().split() or [""])[0].strip("`*.:,(")
    if first in by_name:                     # "shake_head 5" — a call spoken aloud
        return f"SAID {first}"
    for name, args in calls:
        if name not in by_name:
            return f"INVENTED {name}"
        props = (by_name[name].get("input_schema") or {}).get("properties") or {}
        for k, v in (args or {}).items():
            enum = (props.get(k) or {}).get("enum")
            if k not in props or (enum and v not in enum):
                return f"BAD ARG {name}({k}={v!r})"
        for k in (by_name[name].get("input_schema") or {}).get("required") or []:
            if k not in (args or {}):
                return f"MISSING ARG {name}.{k}"
    allowed, want = EXPECT.get(q, (None, None))
    if allowed is None:
        return "ok"
    names = [c[0] for c in calls] or [None]
    if not set(names) <= allowed:
        return "WRONG " + ",".join(str(n) for n in names)
    if want and not any(a and a.get(want[0]) == want[1] for _, a in calls):
        return f"WRONG wanted {want[0]}={want[1]}"
    return "ok"


def parse_model(spec: str) -> tuple[str, bool | None]:
    """'qwen3:4b@nothink' -> ('qwen3:4b', False); '@think' -> True; bare ->
    whatever local_brain would send for that model (its think_for decision)."""
    name, _, flag = spec.partition("@")
    return name, {"nothink": False, "think": True}.get(flag, "auto")


def make_brain() -> B.Brain:
    ctx = types.SimpleNamespace(controller=None, led=None, tracker=None, sound=None,
                                sensors=None, event=None, camera=None, diagnostic=None)
    return B.Brain(ctx, api_key=None)


def chat(host: str, payload: dict):
    """Stream one /api/chat call. Returns (ttft_s, wall_s, text, calls, final, thinking)."""
    req = urllib.request.Request(f"{host}/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    ttft = None
    text, calls, final, thinking = "", [], {}, ""
    with urllib.request.urlopen(req, timeout=300) as r:
        for line in r:
            if not line.strip():
                continue
            chunk = json.loads(line)
            msg = chunk.get("message") or {}
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            thinking += msg.get("thinking") or ""
            for call in msg.get("tool_calls") or []:
                fn = call.get("function", {})
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                calls.append((fn.get("name"), args or {}))
                ttft = ttft or time.perf_counter() - t0
            piece = msg.get("content") or ""
            if piece.strip() and ttft is None:
                ttft = time.perf_counter() - t0
            text += piece
            if chunk.get("done"):
                final = chunk
    return ttft, time.perf_counter() - t0, text, calls, final, thinking


OAI_HOST = "http://127.0.0.1:8090"


def chat_oai(host: str, payload: dict):
    """The same as chat(), against a llama.cpp-style server's OpenAI endpoint
    (llama-server, llama-modchip). ``payload`` is chat()'s Ollama payload; it
    is translated here, and the server's ``timings`` are mapped back onto
    Ollama's field names so bench() reads both the same way."""
    opts = payload.get("options") or {}
    body = {"model": payload["model"], "messages": payload["messages"], "stream": True,
            "tools": payload.get("tools") or None, "cache_prompt": True,
            "max_tokens": opts.get("num_predict", 400),
            "temperature": opts.get("temperature", 0.3)}
    if payload.get("think") is not None:
        body["chat_template_kwargs"] = {"enable_thinking": bool(payload["think"])}
    req = urllib.request.Request(f"{host}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    ttft = None
    text, thinking, final = "", "", {}
    parts: dict[int, dict] = {}
    with urllib.request.urlopen(req, timeout=600) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            for choice in chunk.get("choices") or []:
                d = choice.get("delta") or {}
                thinking += d.get("reasoning_content") or ""
                for tc in d.get("tool_calls") or []:
                    slot = parts.setdefault(tc.get("index", 0), {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["args"] += fn.get("arguments") or ""
                    ttft = ttft or time.perf_counter() - t0
                piece = d.get("content") or ""
                if piece.strip() and ttft is None:
                    ttft = time.perf_counter() - t0
                text += piece
            t = chunk.get("timings")
            if t:
                final = {"prompt_eval_count": t.get("prompt_n"),
                         "prompt_eval_duration": (t.get("prompt_ms") or 0) * 1e6,
                         "eval_count": t.get("predicted_n"),
                         "eval_duration": (t.get("predicted_ms") or 0) * 1e6}
    calls = []
    for _, slot in sorted(parts.items()):
        try:
            args = json.loads(slot["args"]) if slot["args"] else {}
        except ValueError:
            args = {"_raw": slot["args"]}
        calls.append((slot["name"], args))
    return ttft, time.perf_counter() - t0, text, calls, final, thinking


def bench(host: str, model: str, system: str, tools: list, num_thread: int,
          think="auto", num_ctx: int = local_brain._NUM_CTX) -> dict:
    # "oai:" models live on an OpenAI-style llama.cpp server at --oai-host,
    # not in Ollama: no unload, no think_for probe, chat_oai for every call.
    oai = model.startswith("oai:")
    if oai:
        model, host = model[4:], OAI_HOST
        chat_fn = chat_oai
        think = None if think == "auto" else think
    else:
        chat_fn = chat
    msgs, conv_tools = local_brain._to_ollama(system, [{"role": "user", "content": "hi"}], tools)
    base = {"model": model, "keep_alive": "15m"}
    if think == "auto" and not oai:
        think = local_brain.LocalClient(host=host, model=model).think_for(model)
    if think is not None:
        base["think"] = think
    # Cold: weights + the whole prefix, one token out. Unload first so it is
    # honestly cold, not warm from a previous run.
    try:
        if not oai:
            urllib.request.urlopen(urllib.request.Request(
                f"{host}/api/generate", data=json.dumps({"model": model, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"}), timeout=60).read()
    except Exception:  # noqa: BLE001 - not loaded is fine
        pass
    t0 = time.perf_counter()
    _, _, _, _, final, _ = chat_fn(host, {**base, "stream": True, "messages": msgs, "tools": conv_tools,
                                    "options": {"num_predict": 1, "num_thread": num_thread,
                                                "num_ctx": num_ctx}})
    cold = time.perf_counter() - t0
    prefix_tokens = final.get("prompt_eval_count")

    turns = []
    for q in QUESTIONS:
        user = f"{sysinfo.context_block()}\n\n{q}"
        msgs, conv_tools = local_brain._to_ollama(system, [{"role": "user", "content": user}], tools)
        payload = {**base, "stream": True, "messages": msgs, "tools": conv_tools,
                   "options": {"temperature": 0.3, "num_predict": 400, "num_thread": num_thread,
                               "num_ctx": num_ctx}}
        ttft, wall, text, calls, final, thinking = chat_fn(host, payload)
        ev, evd = final.get("eval_count") or 0, final.get("eval_duration") or 1
        turns.append({"q": q, "ttft": ttft, "wall": wall, "text": text.strip(), "calls": calls,
                      "grade": grade(q, calls, tools, text), "think_chars": len(thinking),
                      "reread": final.get("prompt_eval_count"),
                      # How long those prompt tokens took: Ollama counts cached
                      # tokens in prompt_eval_count, so the count alone cannot
                      # tell a cache hit from a fast re-read. The time can.
                      "prompt_ms": (final.get("prompt_eval_duration") or 0) / 1e6,
                      "tps": ev / (evd / 1e9) if evd else 0.0})
    label = ("oai:" if oai else "") + model + ("" if think is None else ("@think" if think else "@nothink"))
    return {"model": label, "cold": cold, "prefix_tokens": prefix_tokens, "turns": turns}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default="qwen2.5:3b,qwen3:4b@nothink,qwen3.5:2b-q4_K_M,qwen3.5:4b")
    ap.add_argument("--host", default=None)
    ap.add_argument("--oai-host", default="http://127.0.0.1:8090",
                    help="llama.cpp-style server for models named oai:<name>")
    ap.add_argument("--num-ctx", type=int, default=local_brain._NUM_CTX,
                    help="context window (local_brain's by default; 4096 reproduces the "
                         "truncation found 2026-11-14)")
    ap.add_argument("--width", type=int, default=110, help="characters of each reply to print")
    ap.add_argument("--json", default=None, help="also write the raw results here")
    args = ap.parse_args()
    global OAI_HOST
    OAI_HOST = args.oai_host

    cfg = settings.load_settings().get("brain", {})
    host = args.host or cfg.get("local_host") or "http://127.0.0.1:11434"
    configured = cfg.get("local_model") or "qwen2.5:3b"
    brain = make_brain()
    system = brain._system_for("local")
    tools = brain._tools_for("local")
    num_thread = local_brain._NUM_THREAD
    print(f"prefix: {len(system)} chars of system prompt + {len(tools)} tools; "
          f"num_thread={num_thread}; num_ctx={args.num_ctx}; host={host}\n")

    results = []
    for model in [m.strip() for m in args.models.split(",") if m.strip()]:
        print(f"== {model}", flush=True)
        name, think = parse_model(model)
        try:
            r = bench(host, name, system, tools, num_thread, think, args.num_ctx)
        except Exception as exc:  # noqa: BLE001
            print(f"   failed: {exc}\n")
            continue
        results.append(r)
        for t in r["turns"]:
            what = " ".join(f"-> {n}({json.dumps(a)})" for n, a in t["calls"])
            what = (what + " " + t["text"].replace("\n", " ")).strip()[:args.width]
            think_note = f" [thought {t['think_chars']} chars]" if t["think_chars"] else ""
            print(f"   ttft {t['ttft'] or 0:5.2f}s  answer {t['wall']:5.2f}s  "
                  f"prompt {t['reread']:>5} tok in {t['prompt_ms']:6.0f} ms  "
                  f"{t['tps']:5.1f} tok/s | {t['grade']:10.10} | {t['q'][:30]:30} | {what}{think_note}")
        print()

    print(f"{'model':22} {'cold':>6} {'prefix':>6} {'re-read':>7} {'prompt ms':>9} {'ttft p50':>8} "
          f"{'ttft max':>8} {'tok/s':>6} {'answer p50':>10} {'tools ok':>8}")
    for r in results:
        ts = r["turns"]
        ttfts = [t["ttft"] for t in ts if t["ttft"]]
        print(f"{r['model']:22} {r['cold']:6.1f} {r['prefix_tokens'] or 0:6d} "
              f"{int(statistics.median(t['reread'] or 0 for t in ts)):7d} "
              f"{statistics.median(t['prompt_ms'] for t in ts):9.0f} "
              f"{statistics.median(ttfts):8.2f} {max(ttfts):8.2f} "
              f"{statistics.median(t['tps'] for t in ts):6.1f} "
              f"{statistics.median(t['wall'] for t in ts):10.2f} "
              f"{sum(t['grade'] == 'ok' for t in ts):>5}/{len(ts)}")
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1))
    print("\nttft p50 is what a person waits after the thinking line starts; "
          "under ~1.5 s reads as prompt, over it as slow.")

    # Leave the robot as boot leaves it: the configured model loaded, prefix read.
    print(f"\nre-warming {configured} for the brain")
    local_brain.LocalClient(host=host, model=configured).warm(system, tools)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
