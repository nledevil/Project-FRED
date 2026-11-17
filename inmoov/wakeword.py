"""A trained detector for his name — openWakeWord features, a small model of "Fred".

FRED's wake gate today is Vosk: a grammar recogniser that may only say his
name or "[unk]" (the *detector*), and the full recogniser's sentence, which
must contain one of listener.WAKE_WORDS. Both are a general speech model
being asked a yes/no question it was not trained for, and the detector's
known failure is the one in the TODO: "my friend told me" holds "fred" in
its partials for seven chunks, comfortably past NAME_MIN_PARTIALS, and he
answers a room that was not talking to him.

openWakeWord (github.com/dscripka/openWakeWord) is the other way to do it:
a frozen, general audio front end (a melspectrogram graph and a speech
embedding model from Google, 1.3 MB each, ONNX, ~1% of a core) turns every
80 ms of audio into a 96-number embedding, and a *small* classifier looks at
the last 16 of them (1.28 s) and says how sure it is that the window ends in
the wake word. The classifier is the only part that is about "Fred", and it
is trained from synthetic speech — piper, many speakers — against a lot of
speech that is not his name. tools/train_wake_fred.py builds one;
tools/bench_wake.py measures it against the Vosk gate on the same clips.

The classifier here is a plain MLP held as numpy arrays (an .npz: W0,b0,
W1,b1,..., plus ``threshold``), not an ONNX graph — sklearn trains it, there
is no torch on this box, and three matrix multiplies do not need a runtime.

Off unless ``voice.wake_engine`` is ``"oww"``; Vosk stays the default.
Needs ``venv/bin/pip install --no-deps openwakeword`` and its two feature
models (``openwakeword.utils.download_models()`` fetches them).
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

RATE = 16000
STEP = 1280                    # one embedding frame: 80 ms of 16 kHz audio
WINDOW = 16                    # frames the classifier sees (1.28 s)
MODELS_DIR = Path(__file__).resolve().parent.parent / "models"
DEFAULT_MODEL = MODELS_DIR / "wakeword" / "fred.npz"


def _features(ncpu: int = 1):
    from openwakeword.utils import AudioFeatures
    return AudioFeatures(inference_framework="onnx", ncpu=ncpu)


class Classifier:
    """The trained MLP: (n, 16, 96) embeddings -> probability the window ends in "Fred"."""

    def __init__(self, path: str | Path = DEFAULT_MODEL):
        z = np.load(Path(path))
        n = sum(1 for k in z.files if k.startswith("W"))
        self.layers = [(z[f"W{i}"].astype(np.float32), z[f"b{i}"].astype(np.float32))
                       for i in range(n)]
        self.threshold = float(z["threshold"]) if "threshold" in z.files else 0.5
        self.mean = z["mean"].astype(np.float32) if "mean" in z.files else None
        self.scale = z["scale"].astype(np.float32) if "scale" in z.files else None

    def __call__(self, windows: np.ndarray) -> np.ndarray:
        x = windows.reshape(len(windows), -1).astype(np.float32)
        if self.mean is not None:
            x = (x - self.mean) / self.scale
        for i, (w, b) in enumerate(self.layers):
            x = x @ w + b
            if i < len(self.layers) - 1:
                np.maximum(x, 0, out=x)
        return (1.0 / (1.0 + np.exp(-np.clip(x[:, 0], -60, 60)))).astype(np.float32)


def windows_of(emb: np.ndarray) -> np.ndarray:
    """Every 16-frame window of an (frames, 96) embedding, ending at each frame."""
    if len(emb) < WINDOW:
        return np.zeros((0, WINDOW, emb.shape[1]), np.float32)
    idx = np.arange(WINDOW)[None, :] + np.arange(len(emb) - WINDOW + 1)[:, None]
    return emb[idx]


def embed(feats, pcm: np.ndarray, lead: float = 2.0) -> np.ndarray:
    """(frames, 96) embeddings of a float clip, after ``lead`` s of near-silence
    so a name at the very start still has a full window behind it."""
    x = np.concatenate([np.zeros(int(lead * RATE), np.float32), np.asarray(pcm, np.float32)])
    x = np.pad(x, (0, -len(x) % STEP))      # embed_clips trips on ragged lengths
    x = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    return feats.embed_clips(x[None, :], batch_size=1)[0]


class FredWakeWord:
    """Streaming detector: feed 16 kHz int16 audio, get a score per 80 ms.

    ``feed(pcm16)`` returns the highest score among the frames that chunk
    completed (0.0 if none); ``fired(score)`` applies the trained threshold.
    The listener feeds it 125 ms chunks; the remainder carries over.
    """

    def __init__(self, path: str | Path = DEFAULT_MODEL, threshold: float | None = None):
        self.model = Classifier(path)
        self.threshold = self.model.threshold if threshold is None else float(threshold)
        self._feats = _features()
        self._pending = np.zeros(0, np.int16)
        self.reset()

    def reset(self) -> None:
        self._feats.reset()
        self._pending = np.zeros(0, np.int16)
        # Prime with two seconds of silence: a full window reaches back 1.96 s.
        for _ in range(2 * RATE // STEP + 1):
            self._feats(np.zeros(STEP, np.int16))

    def feed(self, pcm16: bytes | np.ndarray) -> float:
        x = np.frombuffer(pcm16, np.int16) if isinstance(pcm16, (bytes, bytearray)) else pcm16
        buf = np.concatenate([self._pending, x.astype(np.int16)])
        best = 0.0
        n = len(buf) // STEP
        for i in range(n):
            self._feats(buf[i * STEP:(i + 1) * STEP])
            win = self._feats.get_features(WINDOW)
            if win.shape[1] == WINDOW:
                best = max(best, float(self.model(win)[0]))
        self._pending = buf[n * STEP:]
        return best

    def fired(self, score: float) -> bool:
        return score >= self.threshold
