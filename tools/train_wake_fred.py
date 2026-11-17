#!/usr/bin/env python3
"""Train an openWakeWord-style detector for "Fred" from synthetic speech.

openWakeWord's own recipe (github.com/dscripka/openWakeWord, notebooks/
automatic_model_training) wants torch, piper-sample-generator, room impulse
responses, and ~17 GB of precomputed negative features. None of that is on
this box and the WiFi is the slow kind, so this is the same idea at the size
the NUC can afford, from what is already here:

  positives  "Fred.", "Hey Fred.", "Fred, <command>", "Hey Fred, <command>"
             spoken by 800 of the 904 speakers in piper's libritts_r voice
             (ids 0-799; 800-819 pick the threshold, 820-903 are the bench's
             unseen speakers), at four speaking rates. The four voices FRED
             himself speaks with are *not* used — the bench tests on them.
  negatives  the 17 even-numbered speakers of LibriSpeech test-other (the odd
             ones are the bench's), sentences full of words that sound like
             him ("my friends are coming", "I'm afraid so", "fresh bread") by
             the same synthetic speakers, and the window *before* the name in
             every positive (so "hey" alone is not enough).
  augment    every clip again under babble (other LibriSpeech talkers) at
             0-20 dB, and with someone else's sentence running into it.

Features are openWakeWord's frozen front end (melspectrogram + Google's
speech embedding, ONNX); the classifier is sklearn's MLP on 16 frames x 96,
saved as plain arrays for inmoov/wakeword.py. The threshold is the lowest
score that keeps the validation false-wake rate on held-out read speech at
or under --max-fa-per-hour, chosen on speakers the bench never sees.

Piper writes files only — nothing is played.

    venv/bin/python tools/train_wake_fred.py            # ~10-15 min on the cores
    venv/bin/python tools/bench_wake.py                 # then measure it
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bench_wake import (MULTI_VOICE, RATE, TMP, libri_items, mix, read_flac,   # noqa: E402
                        read_wav, synth)

TRAIN_CMDS = [
    "turn around", "what's the weather", "sing a song", "how are you", "wave hello",
    "who am i", "say something funny", "lift your arm", "be quiet", "count to ten",
    "what's two plus two", "open your hand", "where are we", "are you a robot",
    "look up", "say goodbye", "what's for dinner", "show me your eyes",
    "do a trick", "what did i say", "come here", "blink", "tell me a story",
    "how tall are you",
]
CONFUSE_TRAIN = [
    "my friends are coming over later", "a friend in need", "i'm afraid so",
    "fresh bread from the bakery", "she fled the room", "the red car is mine",
    "bread and butter", "free refills on soda", "french toast for breakfast",
    "refresh the page", "infrared light", "they befriended a dog", "i'm fed up",
    "shred the paper", "the bed is made", "fried eggs and toast", "fret not",
    "frayed edges on the rug", "spread the word", "friday night", "fred's not here",
    "frank and fran", "brad and ted", "afraid of heights", "is that a frog",
    "the friendly giant", "it's freezing outside", "a red letter day",
    "every friend counts", "freddie mercury sang", "read the sign", "frenzy",
]
CONFUSE_TRAIN = [c for c in CONFUSE_TRAIN if "fred" not in c.split()]
SYN_NEG = 3                  # ordinary synthetic sentences per speaker
SCALES = (0.8, 0.95, 1.1, 1.3)
LEAD = 2.0                   # seconds of context in front of every clip (a full window is 1.96 s)
END_OFF = 12160              # samples from embedding frame j's start to its window end (76 mel x 160)
SENT_EARLY = 4800            # ...and up to 300 ms before the estimated end, inside a sentence
POS_AFTER = 2600             # windows ending up to ~160 ms past the name count as positive


def frame_end(j: int) -> int:
    return 1280 * j + END_OFF


def name_end(pcm: np.ndarray) -> int:
    loud = np.nonzero(np.abs(pcm) > 0.01)[0]
    return int(loud[-1]) if loud.size else len(pcm)


def lead_trim(pcm: np.ndarray) -> np.ndarray:
    loud = np.nonzero(np.abs(pcm) > 0.01)[0]
    return pcm[max(0, loud[0] - RATE // 20):] if loud.size else pcm


_F = None
_BABBLE: list = []


def _init(babble):
    global _BABBLE
    _BABBLE = babble


def _embed_job(args):
    """(clip, context, snr, gain, seed) -> (frames, 96) embedding."""
    global _F
    from inmoov.wakeword import _features
    from inmoov.wakeword import STEP
    if _F is None:
        _F = _features()
    pcm, ctx, snr, gain, seed = args
    babble = _BABBLE
    rng = random.Random(seed)
    x = np.concatenate([ctx, pcm, np.zeros(RATE // 4, np.float32)])
    if snr is not None:
        x = mix(x, babble, snr, rng)
    x = x + np.float32(1e-3) * np.random.default_rng(seed).standard_normal(len(x)).astype(np.float32)
    x = np.pad(x, (0, -len(x) % STEP))          # embed_clips trips on ragged lengths
    x = (np.clip(x * gain, -1, 1) * 32767).astype(np.int16)
    return _F.embed_clips(x[None, :], batch_size=1)[0].astype(np.float16)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "models" / "wakeword" / "fred.npz"))
    ap.add_argument("--tmp", default=str(TMP))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--max-fa-per-hour", type=float, default=2.0)
    ap.add_argument("--seed", type=int, default=3)
    args = ap.parse_args()
    tmp = Path(args.tmp) / "train"
    rng = random.Random(args.seed)
    t0 = time.time()

    # ---- speech --------------------------------------------------------
    # Synthetic speech that is not his name, so "sounds like piper" is not
    # what the model learns: LibriSpeech sentences (even speakers' text), cut short.
    from bench_wake import has_name
    texts = [" ".join(t.split()[:14]) for _, _, t in libri_items("even") if not has_name(t)]
    random.Random(5).shuffle(texts)
    by_scale: dict[float, list] = {s: [] for s in SCALES}
    meta = []          # (kind, speaker, path, iso_path or None, split)
    for spk in range(0, 820):
        split = "train" if spk < 800 else "val"
        s = SCALES[spk % len(SCALES)]
        d = tmp / f"s{spk}"
        iso_f, iso_h = d / "fred.wav", d / "heyfred.wav"
        cmd1, cmd2 = TRAIN_CMDS[spk % len(TRAIN_CMDS)], TRAIN_CMDS[(spk * 7 + 3) % len(TRAIN_CMDS)]
        jobs = [("Fred.", spk, iso_f), ("Hey Fred.", spk, iso_h),
                (f"Fred, {cmd1}.", spk, d / "fred_cmd.wav"),
                (f"Hey Fred, {cmd2}.", spk, d / "hey_cmd.wav"),
                # and run together, no comma — how "fred what time is it" is said
                (f"fred {cmd2}", spk, d / "fred_run.wav"),
                (f"hey fred {cmd1}", spk, d / "hey_run.wav")]
        for k in range(2):
            c = CONFUSE_TRAIN[(spk * 2 + k) % len(CONFUSE_TRAIN)]
            jobs.append((c, spk, d / f"conf{k}.wav"))
        for k in range(SYN_NEG):
            jobs.append((texts[(spk * SYN_NEG + k) % len(texts)], spk, d / f"talk{k}.wav"))
            meta.append(("neg", spk, d / f"talk{k}.wav", None, split))
        by_scale[s] += jobs
        meta += [("pos", spk, iso_f, None, split), ("pos", spk, iso_h, None, split),
                 ("pos", spk, d / "fred_cmd.wav", iso_f, split),
                 ("pos", spk, d / "hey_cmd.wav", iso_h, split),
                 ("pos", spk, d / "fred_run.wav", iso_f, split),
                 ("pos", spk, d / "hey_run.wav", iso_h, split),
                 ("neg", spk, d / "conf0.wav", None, split), ("neg", spk, d / "conf1.wav", None, split)]
    for s, jobs in by_scale.items():
        synth(jobs, MULTI_VOICE, length_scale=s, noise_scale=0.667 + 0.1 * rng.random())
    print(f"synthesised {len(meta)} clips ({time.time() - t0:.0f} s)")

    libri = libri_items("even")
    spk_ids = sorted({s for s, _, _ in libri})
    val_spk = set(spk_ids[:3])
    libri_train = [read_flac(p) for s, p, _ in libri if s not in val_spk]
    libri_val = [read_flac(p) for s, p, _ in libri if s in val_spk]
    babble = libri_train[::3]
    print(f"libri even speakers: {len(libri_train)} train, {len(libri_val)} val utterances")

    # ---- jobs ------------------------------------------------------------
    jobs, labels = [], []      # labels: (kind, split, name_end_in_x or None)
    silence = np.zeros(int(LEAD * RATE), np.float32)

    def context(seed):
        r = random.Random(seed)
        if r.random() < 0.5:
            return silence
        o = r.choice(libri_train)
        n = int(LEAD * RATE)
        st = r.randrange(0, max(1, len(o) - n))
        return np.pad(o[st:st + n], (0, max(0, n - len(o[st:st + n]))))

    for i, (kind, spk, path, iso, split) in enumerate(meta):
        pcm = lead_trim(read_wav(path))
        end = name_end(lead_trim(read_wav(iso))) if iso is not None else name_end(pcm)
        reps = 3 if kind == "pos" else 2
        for r in range(reps):
            seed = args.seed * 100000 + i * 10 + r
            snr = None if r == 0 else rng.uniform(0, 20)
            ctx = silence if r == 0 else context(seed)
            jobs.append((pcm, ctx, snr, rng.uniform(0.25, 1.0), seed))
            labels.append((kind, split, int(LEAD * RATE) + end if kind == "pos" else None,
                           iso is not None))
    for j, pcm in enumerate(libri_train + libri_val):
        split = "train" if j < len(libri_train) else "val"
        jobs.append((pcm, silence, None, rng.uniform(0.3, 1.0), 7 * j))
        labels.append(("libri", split, None, False))
    for j in range(300):                                  # babble alone, no speaker of interest
        n = RATE * 3
        jobs.append((np.zeros(n, np.float32) + 1e-4, silence, -10.0, rng.uniform(0.2, 1.0),
                     900000 + j))
        labels.append(("neg", "train", None, False))

    print(f"embedding {len(jobs)} clips on {args.workers} processes...")
    with ProcessPoolExecutor(args.workers, initializer=_init, initargs=(babble,)) as ex:
        embs = list(ex.map(_embed_job, jobs, chunksize=16))
    print(f"embedded ({time.time() - t0:.0f} s)")

    # ---- windows ---------------------------------------------------------
    from inmoov.wakeword import WINDOW, windows_of
    Xtr, ytr = [], []
    val = {"pos": [], "libri": [], "neg": []}
    for emb, (kind, split, end, inside) in zip(embs, labels):
        w = windows_of(emb.astype(np.float32))
        if not len(w):
            continue
        ends = np.array([frame_end(j + WINDOW - 1) for j in range(len(w))])
        if kind == "pos":
            # In a sentence the name's end is only estimated (from the same
            # speaker saying it alone), and runs shorter without a pause:
            # a wider band either side.
            lo, hi = (end - SENT_EARLY, end + POS_AFTER) if inside else (end, end + POS_AFTER)
            pos = (ends >= lo) & (ends <= hi)
            before = ends < end - int(0.35 * RATE)
            if split == "val":
                val["pos"].append(w[(ends >= end - SENT_EARLY) & (ends <= end + 6000)])
                continue
            Xtr += [w[pos], w[before][::2]]
            ytr += [np.ones(pos.sum()), np.zeros(len(w[before][::2]))]
        else:
            if split == "val":
                val["libri" if kind == "libri" else "neg"].append((w, len(emb) * 0.08))
                continue
            step = 1
            Xtr.append(w[::step])
            ytr.append(np.zeros(len(w[::step])))
    X = np.concatenate(Xtr).reshape(-1, WINDOW * 96).astype(np.float32)
    y = np.concatenate(ytr)
    npos = int(y.sum())
    print(f"training windows: {npos} positive, {len(y) - npos} negative")
    # Balance by repeating positives to a third of the set.
    rep = max(1, int((len(y) - npos) / 8 / max(1, npos)))
    Xp = np.repeat(X[y == 1], rep, axis=0)
    X = np.concatenate([X[y == 0], Xp])
    y = np.concatenate([np.zeros(len(y) - npos), np.ones(len(Xp))])
    mean, scale = X.mean(0), X.std(0) + 1e-3
    X = (X - mean) / scale

    from sklearn.neural_network import MLPClassifier
    clf = MLPClassifier(hidden_layer_sizes=(128, 64), alpha=1e-3, batch_size=512,
                        learning_rate_init=1e-3, max_iter=40, early_stopping=True,
                        validation_fraction=0.08, n_iter_no_change=5, random_state=args.seed,
                        verbose=False)
    clf.fit(X, y)
    print(f"trained {clf.n_iter_} epochs ({time.time() - t0:.0f} s)")

    def score(w):
        z = (w.reshape(len(w), -1).astype(np.float32) - mean) / scale
        return clf.predict_proba(z)[:, 1]

    # ---- threshold on the validation speakers ------------------------------
    pos_max = np.array([score(w).max() if len(w) else 0.0 for w in val["pos"]])
    lib_max = [(score(w).max(), h) for w, h in val["libri"]]
    neg_max = np.array([score(w).max() for w, _ in val["neg"]])
    hours = sum(h for _, h in lib_max) / 3600
    grid = np.concatenate([np.linspace(0.05, 0.99, 95), 1 - np.logspace(-2.2, -5, 15)])
    best = float(grid[-1])
    for th in grid:
        fa = sum(s >= th for s, _ in lib_max) / hours
        if th in grid[::8] or fa <= args.max_fa_per_hour:
            print(f"  th {th:.5f}: val miss {np.mean(pos_max < th):5.1%}  libri FA {fa:5.2f}/h  "
                  f"confusables {np.mean(neg_max >= th):5.1%}")
        if fa <= args.max_fa_per_hour:
            best = float(th)
            break
    miss = float(np.mean(pos_max < best))
    print(f"threshold {best:.3f}: val miss {miss:.1%} on {len(pos_max)} clips, "
          f"libri FA {sum(s >= best for s, _ in lib_max) / hours:.2f}/h over {hours:.2f} h, "
          f"confusables {np.mean(neg_max >= best):.1%}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    arrays = {"mean": mean, "scale": scale, "threshold": np.float32(best)}
    for i, (w, b) in enumerate(zip(clf.coefs_, clf.intercepts_)):
        arrays[f"W{i}"], arrays[f"b{i}"] = w.astype(np.float32), b.astype(np.float32)
    np.savez(out, **arrays)
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
