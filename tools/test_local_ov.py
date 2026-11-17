#!/usr/bin/env python3
"""The OpenVINO local brain (inmoov/local_ov.py).

Always (no GPU, no model):
  * a tool call is never spoken — tagged, bare JSON, or split across pieces
  * text before a tool call is spoken; a "<" that is not a tag is not lost
  * calls parse from tags, lists and "function" wrappers
  * a missing model falls back to Ollama, with the reason kept

With --live (loads the model on the GPU; makes no sound, moves nothing):
  * the brain's real prompt + tools: a fact question answers in words, a
    head turn becomes turn_head(left), and a second round with the tool
    result in history ends in words — the tool loop's shape

    venv/bin/python tools/test_local_ov.py [--live]
"""
from __future__ import annotations

import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import local_brain as LB                       # noqa: E402
from inmoov import local_ov as OV                          # noqa: E402

FAILURES: list[str] = []


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


def split(pieces):
    s = OV._Splitter()
    said = "".join(s.feed(p) for p in pieces) + s.finish()
    return said, s.calls_text


def main() -> int:
    print("tool calls are never spoken")
    said, calls = split(["<tool", "_call>\n{\"name\": \"nod\", ", "\"arguments\": {}}\n</tool_call>"])
    check("tag split across pieces", said == "" and OV.parse_tool_calls(calls) == [("nod", {})],
          repr(said))
    said, calls = split(["Sure! ", "<tool_call>{\"name\":\"turn_head\",\"arguments\":"
                         "{\"direction\":\"left\"}}</tool_call>"])
    check("text before the call is spoken", said == "Sure! "
          and OV.parse_tool_calls(calls) == [("turn_head", {"direction": "left"})], repr(said))
    said, calls = split(["  ", "{\"name\": \"gesture\", \"arguments\": {\"routine\": \"dance\"}}"])
    check("bare JSON reply is a call", said == ""
          and OV.parse_tool_calls(calls) == [("gesture", {"routine": "dance"})], repr(said))
    said, _ = split(["Three is ", "<", " five, and 2 <", "3."])
    check("a plain '<' is still said", said == "Three is < five, and 2 <3.", repr(said))
    said, _ = split(["I love <", "tools> but no call."])
    check("a near-miss tag is said", said == "I love <tools> but no call.", repr(said))

    print("call parsing")
    check("list with function wrappers",
          OV.parse_tool_calls('[{"type":"function","function":{"name":"nod","arguments":"{\\"times\\": 2}"}}]')
          == [("nod", {"times": 2})])
    check("two tagged calls",
          [n for n, _ in OV.parse_tool_calls('<tool_call>{"name":"a","arguments":{}}</tool_call>'
                                             '<tool_call>{"name":"b","arguments":{}}</tool_call>')]
          == ["a", "b"])
    check("garbage parses to nothing", OV.parse_tool_calls("{oops <tool_call> {") == [])

    print("a missing model falls back to Ollama")
    fb = LB.LocalClient(host="http://127.0.0.1:9", model="qwen2.5:3b")
    c = OV.OVClient("/nonexistent/model", "GPU", fb)
    check("not usable", not c.load() and c.engine == "ollama" and "no OpenVINO model" in (c.load_error or ""))
    check("names the fallback model", c.model == "qwen2.5:3b")
    check("make_client('ollama') is the Ollama client", OV.make_client("ollama", fb) is fb)

    if "--live" in sys.argv:
        live()

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


def live():
    from inmoov import brain as B, sysinfo
    print("live: the brain's real prompt on the GPU")
    ctx = types.SimpleNamespace(controller=None, led=None, tracker=None, sound=None,
                                sensors=None, event=None, camera=None, diagnostic=None)
    b = B.Brain(ctx, api_key=None, backend="local", local_engine="openvino")
    system, tools = b._system_for("local"), b._tools_for("local")
    t0 = time.monotonic()
    b._local.warm(system, tools)
    check("loads and warms", b._local.engine == "openvino", f"{time.monotonic()-t0:.1f}s "
          f"{b._local.load_error or ''}")

    def ask(messages):
        t0, first, text = time.monotonic(), None, ""
        with b._local.messages.stream(system=system, messages=messages, tools=tools,
                                      max_tokens=300) as s:
            for ev in s:
                if ev.type == "text":
                    first = first or time.monotonic() - t0
                    text += ev.text
            final = s.get_final_message()
        return text, final, first, time.monotonic() - t0

    q = f"{sysinfo.context_block()}\n\nhow many computers run you?"
    text, final, first, wall = ask([{"role": "user", "content": q}])
    check("answers in words", final.stop_reason == "end_turn" and "three" in text.lower(),
          f"{first or 0:.2f}s {text[:80]!r}")

    q = f"{sysinfo.context_block()}\n\ncan you turn your head to the left?"
    msgs = [{"role": "user", "content": q}]
    text, final, first, wall = ask(msgs)
    calls = [(c.name, c.input) for c in final.content if c.type == "tool_use"]
    check("becomes turn_head(left), nothing spoken that is JSON",
          calls == [("turn_head", {"direction": "left"})] and "{" not in text,
          f"{wall:.2f}s {calls} {text!r}")

    msgs.append({"role": "assistant", "content": final.content})
    msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "local_1",
                                              "content": "Turned head left."}]})
    text, final, first, wall = ask(msgs)
    check("after the tool result, it finishes in words",
          final.stop_reason == "end_turn" and text.strip(), f"{wall:.2f}s {text[:80]!r}")


if __name__ == "__main__":
    raise SystemExit(main())
