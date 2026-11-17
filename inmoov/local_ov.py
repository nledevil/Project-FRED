"""The local brain on OpenVINO GenAI, in-process on the Arc iGPU.

Same SDK-shaped surface as local_brain.LocalClient (``messages.stream``,
``available``, ``warm``, ``models``, ``model``, ``host``), so brain.py drives it
unchanged; the brain picks it with ``brain.local_engine = "openvino"``.

Why (benched 2026-11-16, tools/bench_local_models.py, FRED's real 4.6k-token
prompt and 24 tools, nine event questions):

    qwen2.5:3b, Ollama/Vulkan          8/9   first word 0.27 s   25 tok/s   cold 9 s
    Qwen3-4B-Instruct-2507, Ollama     9/9              0.35 s   18 tok/s   cold 13 s
    Qwen3-4B-Instruct-2507, OpenVINO   9/9              0.20 s   36 tok/s   cold 2.2 s

The model is converted locally from Qwen's own release (int4 sym, group 128;
see TODO.md "Local brain on OpenVINO") into ~/fred/ov-llm/. Prefix caching
keeps the system prompt + tool schemas read once; a warm turn reads ~60 ms.

Tool calls: Qwen3 writes ``<tool_call>{"name":…,"arguments":…}</tool_call>``.
Text before the tag streams as it is written; from the tag on nothing is
spoken, and the calls are parsed when generation ends. A model that writes
bare JSON as its whole reply is treated the same way, so FRED never reads a
tool call aloud.

Fallback: if the model directory is missing, openvino_genai will not import,
or the pipeline fails to load, every call goes to the Ollama client instead —
the robot never ends up with no local brain because of this module. The
reason is kept in ``load_error`` and shown on the admin page.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from pathlib import Path

from . import local_brain as LB

DEFAULT_MODEL_DIR = str(Path.home() / "fred" / "ov-llm" / "Qwen3-4B-Instruct-2507-int4-ov")
DEFAULT_DEVICE = "GPU"
# KV cache for prefix caching, GB. FRED's prefix + six exchanges is ~6k
# tokens; on a 4B model that is a few hundred MB, so 2 GB keeps several
# prefixes (the faces clause flips the system prompt) without evicting.
_CACHE_GB = 2

_TAG_OPEN = "<tool_call>"
_TAG_CLOSE = "</tool_call>"


def parse_tool_calls(text: str) -> list[tuple[str, dict]]:
    """Every {"name", "arguments"} object in ``text`` — inside <tool_call> tags
    or bare, single or in a list. Unparseable fragments are skipped."""
    calls: list[tuple[str, dict]] = []
    dec = json.JSONDecoder()
    i = 0
    while i < len(text):
        starts = [k for k in (text.find("{", i), text.find("[", i)) if k >= 0]
        if not starts:
            break
        j = min(starts)
        try:
            obj, end = dec.raw_decode(text, j)
        except ValueError:
            i = j + 1
            continue
        for o in (obj if isinstance(obj, list) else [obj]):
            if not isinstance(o, dict):
                continue
            o = o.get("function", o)
            name = o.get("name")
            args = o.get("arguments", o.get("parameters", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if isinstance(name, str) and name:
                calls.append((name, args if isinstance(args, dict) else {}))
        i = end
    return calls


def _looks_like_bare_call(s: str) -> bool:
    s = s.lstrip()
    return s.startswith("{") or s.startswith("[{")


class _Splitter:
    """Separates what may be spoken from what is a tool call, as text streams.

    ``feed`` returns the part that is safe to say now. A tail that could be the
    start of ``<tool_call>`` is held until the next piece settles it; once the
    tag (or a bare JSON reply) begins, nothing more is spoken."""

    def __init__(self):
        self.spoken = ""
        self.calls_text = ""
        self._held = ""
        self._in_call = False
        self._started = False

    def feed(self, piece: str) -> str:
        if self._in_call:
            self.calls_text += piece
            return ""
        buf = self._held + piece
        self._held = ""
        if not self._started:
            if not buf.strip():
                self._held = buf
                return ""
            if _looks_like_bare_call(buf):
                self._in_call = True
                self.calls_text += buf
                return ""
            self._started = True
        k = buf.find(_TAG_OPEN)
        if k >= 0:
            self._in_call = True
            self.calls_text += buf[k:]
            out = buf[:k]
        else:
            # Hold back a tail that might be the first characters of the tag.
            keep = 0
            for n in range(min(len(_TAG_OPEN) - 1, len(buf)), 0, -1):
                if _TAG_OPEN.startswith(buf[-n:]):
                    keep = n
                    break
            out, self._held = (buf[:-keep], buf[-keep:]) if keep else (buf, "")
        self.spoken += out
        return out

    def finish(self) -> str:
        """End of generation: whatever was held back is text after all."""
        out, self._held = ("" if self._in_call else self._held), ""
        self.spoken += out
        return out


class _OVStream:
    """Context manager over one generation; events shaped like local_brain's."""

    def __init__(self, client: "OVClient", prompt: str, max_tokens: int):
        self._c, self._prompt, self._max = client, prompt, max_tokens
        self._q: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._split = _Splitter()
        self._error: str | None = None
        self._done = False

    def __enter__(self):
        self._thread = threading.Thread(target=self._run, name="ov-generate", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        # An exception mid-stream (or a caller that stops reading) must not
        # leave the GPU generating into a queue nobody drains.
        self._cancel.set()
        if self._thread is not None:
            self._thread.join(timeout=LB._TIMEOUT)
        return False

    def _run(self):
        og = self._c._og
        cfg = og.GenerationConfig()
        cfg.max_new_tokens = int(self._max)
        cfg.do_sample, cfg.temperature = True, 0.3
        cfg.apply_chat_template = False
        if self._c._stop_ids:
            cfg.stop_token_ids = set(self._c._stop_ids)

        def streamer(piece: str):
            self._q.put(piece)
            return og.StreamingStatus.CANCEL if self._cancel.is_set() else og.StreamingStatus.RUNNING

        try:
            with self._c._gen_lock:
                self._c._pipe.generate([self._prompt], cfg, streamer)
        except Exception as exc:  # noqa: BLE001 - reported through the stream
            self._error = str(exc)
        finally:
            self._q.put(None)

    def __iter__(self):
        deadline = time.monotonic() + LB._TIMEOUT
        while True:
            try:
                piece = self._q.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                self._cancel.set()
                raise LB.LocalBrainError("OpenVINO generation timed out")
            if piece is None:
                break
            out = self._split.feed(piece)
            if out:
                yield LB._TextEvent(out)
        if self._error:
            raise LB.LocalBrainError(f"OpenVINO generation failed: {self._error}")
        tail = self._split.finish()
        if tail:
            yield LB._TextEvent(tail)
        self._done = True
        yield LB._BlockStopEvent("text")

    @property
    def text_stream(self):
        for ev in self:
            if ev.type == "text":
                yield ev.text

    def get_final_message(self) -> LB._FinalMessage:
        if not self._done:
            for _ in self:
                pass
        content: list = []
        text = self._split.spoken.strip()
        if text:
            content.append(LB._TextBlock(text))
        calls = parse_tool_calls(self._split.calls_text)
        for n, (name, args) in enumerate(calls, 1):
            content.append(LB._ToolUseBlock(f"local_{n}", name, args))
        if not calls and self._split.calls_text.strip() and not text:
            # It started a call it never finished: say nothing rather than JSON.
            print(f"[LocalOV] unparsed tool call: {self._split.calls_text[:200]!r}")
        return LB._FinalMessage(content, "tool_use" if calls else "end_turn")


class OVClient:
    """Anthropic-SDK-shaped local brain on OpenVINO, with Ollama behind it."""

    def __init__(self, model_dir: str = DEFAULT_MODEL_DIR, device: str = DEFAULT_DEVICE,
                 fallback: LB.LocalClient | None = None):
        self.model_dir = str(Path(model_dir).expanduser())
        self.device = device or DEFAULT_DEVICE
        self.fallback = fallback or LB.LocalClient()
        self.load_error: str | None = None
        self._pipe = None
        self._tok = None
        self._og = None
        self._stop_ids: set[int] = set()
        self._load_lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._tried = False
        self.messages = self._Messages(self)

    # ---- identity ---------------------------------------------------------
    @property
    def engine(self) -> str:
        return "openvino" if self._usable() else "ollama"

    @property
    def model(self) -> str:
        if self._usable():
            return f"{Path(self.model_dir).name} (OpenVINO {self.device})"
        return self.fallback.model

    @property
    def host(self) -> str:
        return f"in-process {self.device}" if self._usable() else self.fallback.host

    # ---- loading ----------------------------------------------------------
    def _usable(self) -> bool:
        return self._pipe is not None or (not self._tried and self._loadable())

    def _loadable(self) -> bool:
        return (Path(self.model_dir) / "openvino_model.xml").is_file()

    def load(self) -> bool:
        """Load the pipeline once. True when it is ready; on failure the reason
        is in load_error and everything goes to Ollama from then on."""
        with self._load_lock:
            if self._pipe is not None:
                return True
            if self._tried:
                return False
            self._tried = True
            if not self._loadable():
                self.load_error = f"no OpenVINO model at {self.model_dir}"
                print(f"[LocalOV] {self.load_error}; using Ollama")
                return False
            try:
                os.environ.setdefault("OPENVINO_TELEMETRY_OPT_OUT", "1")
                import openvino_genai as og
                t0 = time.monotonic()
                sc = og.SchedulerConfig()
                sc.enable_prefix_caching = True
                sc.cache_size = _CACHE_GB
                pipe = og.LLMPipeline(self.model_dir, self.device, scheduler_config=sc)
                try:
                    gc = json.loads((Path(self.model_dir) / "generation_config.json").read_text())
                    eos = gc.get("eos_token_id")
                    self._stop_ids = set(eos if isinstance(eos, list) else [eos]) - {None}
                except (OSError, ValueError):
                    self._stop_ids = set()
                self._og, self._pipe, self._tok = og, pipe, pipe.get_tokenizer()
                print(f"[LocalOV] {Path(self.model_dir).name} on {self.device} "
                      f"in {time.monotonic() - t0:.1f}s")
                return True
            except Exception as exc:  # noqa: BLE001 - fall back, never crash the brain
                self.load_error = f"{type(exc).__name__}: {exc}"
                print(f"[LocalOV] load failed ({self.load_error}); using Ollama")
                return False

    # ---- health -----------------------------------------------------------
    def available(self, force: bool = False) -> bool:
        if self._pipe is not None:
            return True
        if not self._tried and self._loadable():
            # Loading takes a few seconds; the 'auto' backend asks this every
            # turn, so only a real load answers True.
            if self.load():
                return True
        return self.fallback.available(force)

    def models(self) -> list[str]:
        ov = [f"{Path(self.model_dir).name} (OpenVINO)"] if self._loadable() else []
        return ov + self.fallback.models()

    def think_for(self, model: str | None = None):
        return None if self._usable() else self.fallback.think_for(model)

    def _prompt(self, system: str, messages: list, tools: list | None) -> str:
        msgs, conv_tools = LB._to_ollama(system, messages, tools)
        for m in msgs:
            # The Qwen template wants call arguments as a mapping and ignores
            # Ollama's role "tool" naming; both forms already match it.
            for c in m.get("tool_calls") or []:
                fn = c.get("function") or {}
                if isinstance(fn.get("arguments"), str):
                    try:
                        fn["arguments"] = json.loads(fn["arguments"])
                    except ValueError:
                        fn["arguments"] = {}
        return self._tok.apply_chat_template(msgs, add_generation_prompt=True,
                                             tools=conv_tools,
                                             extra_context={"enable_thinking": False})

    def warm(self, system: str = "", tools: list | None = None) -> None:
        """Load, then read the prompt prefix once so the first visitor doesn't.
        Never raises (a boot thread runs it)."""
        if not self.load():
            self.fallback.warm(system, tools)
            return
        try:
            prompt = self._prompt(system, [{"role": "user", "content": "hi"}], tools)
            with _OVStream(self, prompt, 1) as s:
                s.get_final_message()
            # Ollama may still be holding the old model on the same GPU from
            # before the switch; it is only the fallback now, so let it go.
            self._unload_ollama()
        except Exception as exc:  # noqa: BLE001
            print(f"[LocalOV] warm-up failed: {exc}")

    def _unload_ollama(self) -> None:
        try:
            import urllib.request
            req = urllib.request.Request(
                f"{self.fallback.host}/api/generate",
                data=json.dumps({"model": self.fallback.model, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:  # noqa: BLE001 - not loaded / not running is fine
            pass

    # ---- the SDK-shaped surface ------------------------------------------
    class _Messages:
        def __init__(self, client: "OVClient"):
            self._c = client

        def stream(self, *, model=None, max_tokens: int = 400, system: str = "",
                   messages: list | None = None, tools: list | None = None, **kw):
            c = self._c
            if not c.load():
                return c.fallback.messages.stream(model=None, max_tokens=max_tokens,
                                                  system=system, messages=messages,
                                                  tools=tools, **kw)
            prompt = c._prompt(system, messages or [], tools)
            return _OVStream(c, prompt, max_tokens)


def make_client(engine: str, ollama: LB.LocalClient, model_dir: str | None = None,
                device: str | None = None):
    """The local client the brain should use for ``engine``."""
    if (engine or "").lower() == "openvino":
        return OVClient(model_dir or DEFAULT_MODEL_DIR, device or DEFAULT_DEVICE, ollama)
    return ollama
