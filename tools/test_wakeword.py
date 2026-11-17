#!/usr/bin/env python3
"""The openWakeWord "Fred" detector: streaming agrees with the bench, and stays opt-in.

tools/bench_wake.py scores whole clips through openWakeWord's batch path;
the listener would feed FredWakeWord 125 ms at a time. The numbers the
bench reports are only the listener's numbers if the two agree, so this
pins that — on a piper clip of "Hey Fred, what time is it" (written to a
file, never played) and on silence — and that the gate is off by default.

    venv/bin/python tools/test_wakeword.py

Skips (exit 0, says so) when openwakeword or the trained model is missing.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


def main() -> int:
    from inmoov import listener as L
    check("vosk is the default wake engine", L.DEFAULT_WAKE_ENGINE == "vosk")
    lis = L.Listener(on_command=lambda t: None)
    check("a listener built without one has no openWakeWord detector", lis._oww is None)
    try:
        import openwakeword  # noqa: F401
        from inmoov.wakeword import DEFAULT_MODEL, FredWakeWord, Classifier, _features, embed, windows_of
    except Exception as exc:  # noqa: BLE001
        print(f"SKIP: openwakeword not importable ({exc})")
        return 0
    if not DEFAULT_MODEL.exists():
        print(f"SKIP: no trained model at {DEFAULT_MODEL} (tools/train_wake_fred.py)")
        return 0
    from bench_wake import NAMED_VOICES, read_wav, synth, trim
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "hey.wav"
        synth([("hey fred what time is it", None, wav)], NAMED_VOICES[0])
        pcm = trim(read_wav(wav))
    clf = Classifier(DEFAULT_MODEL)
    batch = float(clf(windows_of(embed(_features(), np.concatenate(
        [pcm, np.zeros(4000, np.float32)])))).max())
    det = FredWakeWord()
    audio = np.concatenate([pcm, np.zeros(4000, np.float32)])
    pcm16 = (np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes()
    stream = max(det.feed(pcm16[i:i + 4000]) for i in range(0, len(pcm16), 4000))
    check("batch scores the clip above threshold", batch >= clf.threshold, f"{batch:.4f}")
    check("streaming 125 ms chunks fires on it too", det.fired(stream), f"{stream:.4f}")
    det.reset()
    quiet = max(det.feed(b"\x00" * 4000) for _ in range(40))
    check("five seconds of silence does not fire", not det.fired(quiet), f"{quiet:.4f}")
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
