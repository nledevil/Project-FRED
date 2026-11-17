#!/usr/bin/env python3
"""How often does he wake when nobody said his name, and miss it when they did?

The wake gate today (inmoov/listener.py) is two Vosk recognisers on the
lgraph model: a *detector* whose grammar is only his name or "[unk]" — it
fires on a final carrying the name, or on NAME_MIN_PARTIALS consecutive
partials that do — and the *full* recogniser's sentence, which must contain
one of WAKE_WORDS. Either is enough: a detector hit with no name in the
sentence is dispatched ``armed`` and taken whole as a command. That is how
"my friend told me" wakes him, and why tools/wake_audit.py cannot see it.

This bench replays that gate offline, chunk for chunk, on files — never the
microphone — next to an openWakeWord model of "Fred" (inmoov/wakeword.py,
trained by tools/train_wake_fred.py), on four sets:

  named     FRED's own phrases ("fred what time is it", 40) and ten "hey fred
            ..." ones in the four piper voices FRED speaks with — clean and
            under 5 dB babble. These voices are *never* in the training data.
  unseen    84 speakers of piper's libritts_r voice (ids 820-903) that the
            training set never used, three sentences each, clean and 10 dB.
  confuse   sentences built round the words a room says that sound like him
            ("my friend told me", "I'm afraid not", "pass the bread"...), by
            the named voices and the unseen speakers. Every wake is false.
  libri     LibriSpeech test-other, the 16 odd-numbered speakers (the even
            ones are training negatives), read speech with no wake word in
            the transcript. Reported as false wakes per hour of talk.

Miss rate is per clip (did the gate open anywhere in it); a false wake is a
clip on which it opened. Vosk is reported three ways — the detector alone,
the sentence alone, and both (what the listener does) — and openWakeWord at
its trained threshold plus a stricter and a looser one.

Synthetic speech is not a child in a hall; the numbers rank detectors on the
same clips, they do not predict the fair. Real "Fred" recordings, if
voice.capture.enabled ever collects them (logs/utterances/*.wav), go in with
``--real DIR``: every wav there is treated as a positive.

    venv/bin/python tools/bench_wake.py                       # everything, ~15 min
    venv/bin/python tools/bench_wake.py --neg-hours 0.3 --skip-vosk
"""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import time
import wave
from multiprocessing import Pool
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

MODELS = ROOT / "models"
RATE = 16000
PIPER = MODELS / "piper" / "bin" / "piper"
NAMED_VOICES = sorted((MODELS / "piper" / "voices").glob("*.onnx"))
MULTI_VOICE = Path.home() / "models" / "piper-extra" / "en_US-libritts_r-medium.onnx"
TRAIN_SPEAKERS = range(0, 800)
EVAL_SPEAKERS = range(820, 904)
LIBRI = Path.home() / "datasets" / "libri" / "LibriSpeech" / "test-other"
TMP = Path(os.environ.get("TMPDIR", "/tmp")) / "bench-wake"

HEY_PHRASES = [
    "hey fred what time is it", "hey fred tell me a joke", "hey fred look at me",
    "hey fred can you dance", "hey fred stop", "hey fred what do you see",
    "hey fred how old are you", "hey fred hello", "hey fred nod your head",
    "hey fred what's my name",
]
# Never used in training (tools/train_wake_fred.py has its own list).
CONFUSE_EVAL = [
    "my friend told me about it", "my friend told me", "she is a good friend of mine",
    "we need a fresh start", "i'm afraid not", "pass the bread please",
    "he fed the dog this morning", "i want the red one", "that was a fraud",
    "the rope frayed at the end", "thread the needle", "spread the butter on it",
    "free food over there", "don't fret about it", "ready when you are",
    "what a friendly robot", "i read that book", "head over there",
    "ted said hello", "he fled the scene", "french fries please", "afraid of the dark",
    "fresh air is good", "friends forever", "say it again fred", "a three foot shelf",
]
# Ordinary lines with no name in them at all, the room's background.
CHATTER = [
    "what time does the show start", "can you see the stage from here",
    "i think we should go get lunch", "look at that robot over there",
    "is this the line for the bathroom", "my phone is almost dead",
]


# ------------------------------------------------------------------ audio --
def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        rate, n = wf.getframerate(), wf.getnframes()
        pcm = np.frombuffer(wf.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
        if wf.getnchannels() > 1:
            pcm = pcm.reshape(-1, wf.getnchannels()).mean(axis=1)
    if rate != RATE:
        from scipy.signal import resample_poly
        from math import gcd
        g = gcd(rate, RATE)
        pcm = resample_poly(pcm, RATE // g, rate // g).astype(np.float32)
    return pcm


def trim(pcm: np.ndarray) -> np.ndarray:
    loud = np.nonzero(np.abs(pcm) > 0.01)[0]
    if loud.size:
        pcm = pcm[max(0, loud[0] - RATE // 10): loud[-1] + RATE // 5]
    return pcm


def read_flac(path: Path) -> np.ndarray:
    import soundfile
    pcm, _ = soundfile.read(str(path), dtype="float32")
    return pcm if pcm.ndim == 1 else pcm.mean(axis=1)


def mix(clean: np.ndarray, others: list[np.ndarray], snr_db: float,
        rng: random.Random, talkers: int = 4) -> np.ndarray:
    """``clean`` under a crowd of other speakers at ``snr_db`` (bench_transcribers' babble)."""
    n = len(clean)
    babble = np.zeros(n, np.float32)
    for _ in range(talkers):
        o = rng.choice(others)
        if len(o) < n:
            o = np.tile(o, n // len(o) + 1)
        s = rng.randrange(0, len(o) - n + 1)
        babble += o[s:s + n]
    p_c = float(np.mean(clean ** 2)) + 1e-9
    p_b = float(np.mean(babble ** 2)) + 1e-9
    return np.clip(clean + babble * np.sqrt(p_c / (p_b * 10 ** (snr_db / 10))), -1, 1).astype(np.float32)


# ------------------------------------------------------------------ piper --
def synth(jobs: list[tuple[str, int | None, Path]], voice: Path,
          length_scale: float = 1.0, noise_scale: float = 0.667, noise_w: float = 0.8) -> None:
    """Speak (text, speaker or None, out.wav) jobs into files — never a sound card."""
    todo = [j for j in jobs if not j[2].exists()]
    if not todo:
        return
    lines = []
    for text, spk, out in todo:
        out.parent.mkdir(parents=True, exist_ok=True)
        d = {"text": text, "output_file": str(out)}
        if spk is not None:
            d["speaker_id"] = int(spk)
        lines.append(json.dumps(d))
    env = {**os.environ, "LD_LIBRARY_PATH": str(PIPER.parent)}
    subprocess.run([str(PIPER), "--model", str(voice), "--json-input", "-q",
                    "--length_scale", str(length_scale), "--noise_scale", str(noise_scale),
                    "--noise_w", str(noise_w)],
                   input=("\n".join(lines) + "\n").encode(), env=env, check=True,
                   capture_output=True)


def libri_items(speakers: str = "odd") -> list[tuple[str, Path, str]]:
    """(speaker, flac, transcript) for half of test-other's speakers."""
    spk = sorted(p.name for p in LIBRI.iterdir() if p.is_dir())
    keep = set(spk[1::2] if speakers == "odd" else spk[0::2])
    out = []
    for trans in sorted(LIBRI.rglob("*.trans.txt")):
        s = trans.parent.parent.name
        if s not in keep:
            continue
        for line in trans.read_text().splitlines():
            uid, _, text = line.partition(" ")
            out.append((s, trans.parent / f"{uid}.flac", text.lower()))
    return out


def has_name(text: str) -> bool:
    from inmoov.listener import WAKE_WORDS
    return any(w in WAKE_WORDS for w in text.lower().split())


# ------------------------------------------------------------------- sets --
def build_sets(tmp: Path, neg_hours: float, rng: random.Random, real: str = "") -> dict:
    from bench_transcribers import FRED_PHRASES
    sets: dict[str, list[tuple[str, np.ndarray]]] = {}
    babble_src = [read_flac(p) for _, p, _ in libri_items("odd")[:200:5]]

    named_pos, named_neg = [], []
    for v in NAMED_VOICES:
        jobs = [(t, None, tmp / "named" / v.stem / f"p{i:02d}.wav")
                for i, t in enumerate(FRED_PHRASES + HEY_PHRASES)]
        cj = [(t, None, tmp / "named" / v.stem / f"c{i:02d}.wav")
              for i, t in enumerate(CONFUSE_EVAL + CHATTER)]
        synth(jobs + cj, v)
        named_pos += [(t, trim(read_wav(p))) for t, _, p in jobs]
        named_neg += [(t, trim(read_wav(p))) for t, _, p in cj]
    sets["named clean"] = named_pos
    sets["named 5dB"] = [(t, mix(p, babble_src, 5, rng)) for t, p in named_pos]

    unseen_pos, unseen_neg = [], []
    if MULTI_VOICE.exists():
        jobs, cj = [], []
        for k, spk in enumerate(EVAL_SPEAKERS):
            for j in range(3):
                t = (FRED_PHRASES + HEY_PHRASES)[(k * 3 + j) % 50]
                jobs.append((t, spk, tmp / "unseen" / f"s{spk}_p{j}.wav"))
            t = CONFUSE_EVAL[k % len(CONFUSE_EVAL)]
            cj.append((t, spk, tmp / "unseen" / f"s{spk}_c.wav"))
        synth(jobs + cj, MULTI_VOICE)
        unseen_pos = [(t, trim(read_wav(p))) for t, _, p in jobs]
        unseen_neg = [(t, trim(read_wav(p))) for t, _, p in cj]
        sets["unseen clean"] = unseen_pos
        sets["unseen 10dB"] = [(t, mix(p, babble_src, 10, rng)) for t, p in unseen_pos]
    if real:
        sets["real"] = [(p.stem, read_wav(p)) for p in sorted(Path(real).glob("*.wav"))]

    sets["confuse"] = [x for x in named_neg + unseen_neg if not has_name(x[0])]
    items = [x for x in libri_items("odd") if not has_name(x[2])]
    random.Random(11).shuffle(items)
    neg, secs = [], 0.0
    for _, p, t in items:
        if secs >= neg_hours * 3600:
            break
        pcm = read_flac(p)
        neg.append((t, pcm))
        secs += len(pcm) / RATE
    sets["libri"] = neg
    return sets


POSITIVE = ("named clean", "named 5dB", "unseen clean", "unseen 10dB", "real")


# --------------------------------------------------------------- vosk gate --
_VOSK = None
LAST_WORD_PARTIALS = 2


def _vosk_init(model_dir: str):
    global _VOSK
    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    _VOSK = Model(model_dir)


def _last_is_name(partial: str) -> bool:
    from inmoov.listener import WAKE_WORDS
    toks = [t for t in partial.split() if t != "[unk]"]
    words = partial.split()
    return bool(words) and words[-1] in WAKE_WORDS and bool(toks)


def vosk_gate(pcm: np.ndarray) -> tuple[bool, bool, str, bool]:
    """The listener's gate, replayed: (detector fired, sentence named him, sentence,
    detector fired under the last-word rule).

    Same model, same grammar, same 125 ms chunks, same NAME_MIN_PARTIALS rule,
    the full recogniser's finals joined — the event-mode knobs left off."""
    from vosk import KaldiRecognizer
    from inmoov.listener import BARGE_GRAMMAR, NAME_MIN_PARTIALS, _wants_him, _strip_wake
    brec = KaldiRecognizer(_VOSK, RATE, BARGE_GRAMMAR)
    rec = KaldiRecognizer(_VOSK, RATE)
    data = (np.clip(np.concatenate([pcm, np.zeros(RATE // 2, np.float32)]), -1, 1)
            * 32767).astype(np.int16).tobytes()
    streak, det, texts, named = 0, False, [], False
    # The variant: a partial only counts while his name is its *last* word.
    # Vosk's partial is the whole hypothesis so far, so once a stray "fred"
    # lands early in a long sentence, every later partial still contains it
    # and the live streak climbs past NAME_MIN_PARTIALS on its own.
    lstreak, ldet = 0, False
    for i in range(0, len(data), 4000):
        c = data[i:i + 4000]
        if not (det and ldet):
            if brec.AcceptWaveform(c):
                streak = lstreak = 0
                fin = _wants_him(json.loads(brec.Result()).get("text", ""))
                det, ldet = det or fin, ldet or fin
            else:
                part = json.loads(brec.PartialResult()).get("partial", "")
                streak = streak + 1 if _wants_him(part) else 0
                lstreak = lstreak + 1 if _last_is_name(part) else 0
                det = det or streak >= NAME_MIN_PARTIALS
                ldet = ldet or lstreak >= LAST_WORD_PARTIALS
        if rec.AcceptWaveform(c):
            t = json.loads(rec.Result()).get("text", "")
            texts.append(t)
            named = named or _strip_wake(t) is not None
    t = json.loads(rec.FinalResult()).get("text", "")
    texts.append(t)
    named = named or _strip_wake(t) is not None
    return det, named, " ".join(x for x in texts if x), ldet


# ---------------------------------------------------------------- oww gate --
def oww_scores(clips: list[np.ndarray], model_path: Path) -> list[float]:
    """Highest windowed score per clip (batch features — the same numbers the
    streaming FredWakeWord produces, within float noise; tested)."""
    from inmoov.wakeword import Classifier, _features, embed, windows_of
    feats, clf = _features(), Classifier(model_path)
    out = []
    for pcm in clips:
        w = windows_of(embed(feats, np.concatenate([pcm, np.zeros(RATE // 4, np.float32)])))
        out.append(float(clf(w).max()) if len(w) else 0.0)
    return out


# ------------------------------------------------------------------- main --
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vosk", default=str(MODELS / "vosk-model-en-us-0.22-lgraph"))
    ap.add_argument("--oww", default=str(MODELS / "wakeword" / "fred.npz"))
    ap.add_argument("--neg-hours", type=float, default=1.0)
    ap.add_argument("--workers", type=int, default=6, help="processes for the Vosk replay")
    ap.add_argument("--skip-vosk", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="replay Vosk even if cached")
    ap.add_argument("--real", default="", help="a directory of real 'Fred ...' wavs")
    ap.add_argument("--tmp", default=str(TMP))
    ap.add_argument("--json", default="", help="also write the results here")
    args = ap.parse_args()
    tmp = Path(args.tmp)
    sets = build_sets(tmp, args.neg_hours, random.Random(7), args.real)
    hours = sum(len(p) for _, p in sets["libri"]) / RATE / 3600
    for k, v in sets.items():
        print(f"  {k:13} {len(v):5d} clips  {sum(len(p) for _, p in v) / RATE / 60:6.1f} min")
    print()

    results: dict[str, dict[str, list[bool]]] = {}
    examples: dict[str, list[str]] = {}
    cache = Path(args.tmp) / f"vosk-{Path(args.vosk).name}-{args.neg_hours:g}h.json"
    if not args.skip_vosk and cache.exists() and not args.fresh:
        # The Vosk replay is the slow half (~15 min) and does not change while
        # the openWakeWord model is retrained; same sets, same seed, reuse it.
        results.update(json.loads(cache.read_text()))
        print(f"vosk results from {cache} (--fresh to replay)")
    elif not args.skip_vosk:
        t0 = time.time()
        with Pool(args.workers, initializer=_vosk_init, initargs=(args.vosk,)) as pool:
            for name, clips in sets.items():
                r = pool.map(vosk_gate, [p for _, p in clips], chunksize=4)
                results.setdefault("vosk detector", {})[name] = [d for d, _, _, _ in r]
                results.setdefault("vosk sentence", {})[name] = [n for _, n, _, _ in r]
                results.setdefault("vosk both (live)", {})[name] = [d or n for d, n, _, _ in r]
                results.setdefault("vosk last-word+sentence", {})[name] = [
                    l or n for _, n, _, l in r]
                if name not in POSITIVE:
                    examples[name] = [f"{t!r} -> heard {s!r} ({'detector' if d else 'sentence'})"
                                      for (t, _), (d, n, s, _) in zip(clips, r) if d or n][:8]
        print(f"vosk replay {time.time() - t0:.0f} s")
        cache.write_text(json.dumps({k: v for k, v in results.items() if k.startswith("vosk")}))
    oww_path = Path(args.oww)
    if oww_path.exists():
        from inmoov.wakeword import Classifier
        thr = Classifier(oww_path).threshold
        t0 = time.time()
        scores = {name: oww_scores([p for _, p in clips], oww_path) for name, clips in sets.items()}
        audio = sum(len(p) for c in sets.values() for _, p in c) / RATE
        print(f"oww scoring {time.time() - t0:.0f} s for {audio / 60:.0f} min of audio "
              f"({audio / (time.time() - t0):.0f}x real time, one core)")
        # The trained threshold, then looser ones: the score saturates near 1,
        # so the useful knob is how many nines.
        ladder = [thr] + [t for t in (0.9999, 0.999, 0.99, 0.5) if t < thr]
        for th in ladder:
            label = f"oww @{th:.5g}" + (" (trained)" if th == thr else "")
            results[label] = {n: [s >= th for s in v] for n, v in scores.items()}
            if "vosk sentence" in results:
                # what wiring it into the listener in place of the detector gives:
                # oww opens the gate, the sentence naming him still does too
                results[f"oww @{th:.5g} + sentence"] = {
                    n: [a or b for a, b in zip(results[label][n], results["vosk sentence"][n])]
                    for n in scores}
        for name in sets:
            if name not in POSITIVE:
                examples[f"oww {name}"] = [f"{t!r} score {s:.2f}" for (t, _), s in
                                           sorted(zip(sets[name], scores[name]), key=lambda x: -x[1])
                                           if s >= thr][:8]

    cols = [c for c in sets]
    print(f"\n{'detector':30}" + "".join(f"{c:>14}" for c in cols[:-1]) + f"{'libri FA/h':>12}")
    print(f"{'':30}" + "".join(f"{('miss' if c in POSITIVE else 'false wake'):>14}" for c in cols[:-1]))
    table = {}
    for det, per in results.items():
        cells, row = [], {}
        for c in cols[:-1]:
            v = per[c]
            rate = (1 - np.mean(v)) if c in POSITIVE else np.mean(v)
            row[c] = float(rate)
            cells.append(f"{rate:13.1%} ")
        fa = sum(per["libri"]) / max(hours, 1e-9)
        row["libri FA/h"] = fa
        row["libri fires"] = int(sum(per["libri"]))
        table[det] = row
        print(f"{det:30}" + "".join(cells) + f"{fa:10.1f}  ({sum(per['libri'])}/{len(per['libri'])})")
    print(f"\nlibri: {hours:.2f} h of read speech, none of it naming him.")
    for k, ex in examples.items():
        if ex:
            print(f"\n{k} — false wakes, first few:")
            for e in ex:
                print("   ", e)
    if args.json:
        Path(args.json).write_text(json.dumps({"table": table, "examples": examples,
                                               "libri_hours": hours}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
