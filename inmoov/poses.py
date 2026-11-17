"""Poses: named, saved positions for FRED's joints, and gliding into them.

A pose is "arms crossed", "wave up", "cup ready" — a snapshot of some or all
of his joints, captured from wherever they are now (set them up with the admin
sliders, then Save). It can cover the whole body or one part of it, so a
"fist" pose can be laid over any arm position.

Stored relative to calibration, not as raw degrees. Each joint is kept as how
far along its calibrated range it was:

    f = (angle - min) / (max - min)        when saved
    angle = min + f * (max - min)          when played

so recalibrating a joint carries every pose with it. An elbow saved at 130 in
a 70-140 range is 6/7 of the way up; recalibrated to 60-130, the same pose
lands at 120. That assumes a recalibration means "the same motion, measured
again" (a re-seated horn) — widen one end because the joint turned out to go
further, and every pose of that joint shifts in proportion. Each joint also
keeps the angle and range it was saved with, so the page can say which poses
were saved against an older calibration.

Fractions are of the logical angle — the one the sliders show, before a
joint's ``invert`` flag is applied — so inverted joints need nothing special.

Playing a pose never switches an arm joint on. A joint that is off is in an
unknown place, and the first pulse it gets sends it there at full speed; so
arm joints that are off are skipped and reported, and you switch them on from
the arm panel first. A Kill, Relax or Stop on the arms part-way ends the glide.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

POSES_PATH = Path(__file__).resolve().parent.parent / "config" / "poses.json"

# The parts a pose can cover. Head = every head servo; an arm is the joints
# that place the hand, the hand is the fingers. Arm joint names are
# "<side>_<joint>" (servo_boards._name).
ARM_JOINTS = ("shoulder", "shoulder_rotate", "bicep_rotate", "elbow", "wrist")
HAND_JOINTS = ("thumb", "index", "middle", "ring", "pinky")
PARTS = ("head", "left_arm", "left_hand", "right_arm", "right_hand")
PART_LABELS = {"head": "Head", "left_arm": "Left arm", "left_hand": "Left hand",
               "right_arm": "Right arm", "right_hand": "Right hand"}

STEP_HZ = 25.0              # glide updates per second
MAX_ARM_DPS = 90.0          # no arm joint is asked to glide faster than this
MAX_HEAD_DPS = 180.0
MIN_SECONDS, MAX_SECONDS = 0.3, 10.0
NAME_MAX = 40


class PoseError(Exception):
    """A pose that cannot be saved, found or played."""


def part_of(name: str, head_names) -> str | None:
    """Which part a joint belongs to, or None if it is no part we know."""
    if name in head_names:
        return "head"
    side, _, joint = name.partition("_")
    if side in ("left", "right"):
        if joint in ARM_JOINTS:
            return f"{side}_arm"
        if joint in HAND_JOINTS:
            return f"{side}_hand"
    return None


def to_fraction(angle: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 0.0
    return max(0.0, min(1.0, (float(angle) - lo) / (hi - lo)))


def from_fraction(f: float, lo: float, hi: float) -> float:
    return round(lo + max(0.0, min(1.0, float(f))) * (hi - lo), 1)


def _ease(t: float) -> float:
    """Slow out, slow in — joints that start and stop gently."""
    return t * t * (3.0 - 2.0 * t)


class Poses:
    """The pose file, and moving FRED into a pose.

    `ctrl` is the head's servo controller, `boards` the arm boards; both are
    the objects app.py already holds. Callers serialise hardware access (the
    app's _lock) around save() and go().
    """

    def __init__(self, ctrl, boards, path: str | Path = POSES_PATH):
        self.ctrl, self.boards = ctrl, boards
        self.path = Path(path)
        self._file_lock = threading.Lock()

    # ---- the file ---------------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        return data.get("poses") or {}

    def _write(self, poses: dict) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump({"poses": poses}, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.path)

    # ---- joints as they are now ----------------------------------------------
    def _limits(self) -> dict[str, dict]:
        """name -> current servo config (min/max/rest), head and arms alike."""
        out = {n: s for n, s in (self.ctrl.servos if self.ctrl else {}).items()}
        out.update(self.boards.servos if self.boards else {})
        return out

    def _head_names(self) -> set:
        return set(self.ctrl.servos) if self.ctrl else set()

    def _current(self, name: str) -> float | None:
        if self.ctrl and name in self.ctrl.servos:
            return self.ctrl.get_angle(name)
        return self.boards.get_angle(name) if self.boards else None

    # ---- reading ----------------------------------------------------------
    def describe(self) -> dict:
        """Every pose, with each joint's saved angle and the angle it would
        play at today — which differ only if the joint was recalibrated."""
        limits, heads = self._limits(), self._head_names()
        out = []
        for name, p in sorted(self._load().items(), key=lambda kv: kv[0].lower()):
            joints, drifted = [], False
            for j, v in sorted(p.get("joints", {}).items()):
                s = limits.get(j)
                row = {"name": j, "part": part_of(j, heads),
                       "pct": round(100 * v["f"]),
                       "saved_deg": v.get("deg"),
                       "saved_min": v.get("min"), "saved_max": v.get("max"),
                       "known": s is not None}
                if s is not None:
                    row.update(now_deg=from_fraction(v["f"], s["min_angle"], s["max_angle"]),
                               now_min=s["min_angle"], now_max=s["max_angle"])
                    row["drifted"] = (v.get("min"), v.get("max")) != (s["min_angle"],
                                                                    s["max_angle"])
                    drifted = drifted or row["drifted"]
                joints.append(row)
            out.append({"name": name, "saved_at": p.get("saved_at"),
                        "parts": p.get("parts", []), "joints": joints,
                        "drifted": drifted})
        return {"poses": out, "parts": [{"id": k, "label": PART_LABELS[k]} for k in PARTS]}

    def targets(self, name: str) -> dict[str, float]:
        """The angles pose `name` stands for under today's calibration.
        Joints that no longer exist (a board unassigned) are left out."""
        pose = self._load().get(name)
        if pose is None:
            raise PoseError(f"no pose called {name!r}")
        limits = self._limits()
        return {j: from_fraction(v["f"], limits[j]["min_angle"], limits[j]["max_angle"])
                for j, v in pose.get("joints", {}).items() if j in limits}

    # ---- writing ----------------------------------------------------------
    def save(self, name: str, parts, overwrite: bool = False) -> dict:
        """Capture where the joints of `parts` are now, as pose `name`.

        A joint nobody has moved since startup has no known position, so it is
        left out rather than guessed; the reply says which. Raises PoseError if
        that leaves nothing to save."""
        name = " ".join(str(name or "").split())
        if not name:
            raise PoseError("give the pose a name")
        if len(name) > NAME_MAX:
            raise PoseError(f"keep the name under {NAME_MAX} characters")
        parts = [p for p in PARTS if p in set(parts or ())]
        if not parts:
            raise PoseError("pick at least one part of FRED to save")
        heads = self._head_names()
        joints, unknown = {}, []
        for j, s in sorted(self._limits().items()):
            if part_of(j, heads) not in parts:
                continue
            cur = self._current(j)
            if cur is None:
                unknown.append(j)
                continue
            lo, hi = s["min_angle"], s["max_angle"]
            joints[j] = {"f": round(to_fraction(cur, lo, hi), 4),
                         "deg": round(float(cur), 1), "min": lo, "max": hi}
        if not joints:
            raise PoseError("none of those joints has a known position yet — "
                            "move them (or switch the arm joints on) first")
        with self._file_lock:
            poses = self._load()
            if name in poses and not overwrite:
                raise PoseError(f"there is already a pose called {name!r}")
            poses[name] = {"saved_at": datetime.now().isoformat(timespec="seconds"),
                           "parts": parts, "joints": joints}
            self._write(poses)
        return {"saved": name, "joints": sorted(joints), "unknown": unknown}

    def delete(self, name: str) -> None:
        with self._file_lock:
            poses = self._load()
            if poses.pop(name, None) is None:
                raise PoseError(f"no pose called {name!r}")
            self._write(poses)

    # ---- playing ----------------------------------------------------------
    def go(self, name: str, seconds: float = 2.0, sleep=time.sleep) -> dict:
        """Glide into pose `name` over about `seconds`, every joint arriving
        together. Slower than asked when a joint has far to go (MAX_*_DPS).

        Returns what moved, what was skipped and why, and whether a kill or
        stop on the arms cut it short."""
        want = self.targets(name)
        heads = self._head_names()
        skipped: dict[str, str] = {}
        if self.boards and any(j not in heads for j in want):
            live = self.boards.live_names()
            stopped = self.boards.describe().get("stopped")
        else:
            live, stopped = set(), False
        start: dict[str, float] = {}
        for j in want:
            cur = self._current(j)
            if j in heads:
                start[j] = cur if cur is not None else self.ctrl.servos[j]["rest_angle"]
            elif stopped:
                skipped[j] = "arms are stopped"
            elif j not in live or cur is None:
                skipped[j] = "off — switch it on first"
            else:
                start[j] = cur
        if not start:
            return {"pose": name, "moved": [], "skipped": skipped,
                    "seconds": 0.0, "interrupted": False}

        far = max([abs(want[j] - start[j]) / (MAX_HEAD_DPS if j in heads else MAX_ARM_DPS)
                   for j in start] + [0.0])
        seconds = max(MIN_SECONDS, min(MAX_SECONDS, float(seconds)), far)
        steps = max(1, round(seconds * STEP_HZ))
        epoch = self.boards.epoch if self.boards else 0
        interrupted = False
        for i in range(1, steps + 1):
            k = _ease(i / steps)
            at = {j: start[j] + (want[j] - start[j]) * k for j in start}
            head = {j: a for j, a in at.items() if j in heads}
            arms = {j: a for j, a in at.items() if j not in heads}
            if arms:
                if self.boards.epoch != epoch:
                    interrupted = True
                    break
                self.boards.set_angles(arms)
                if self.boards.epoch != epoch:
                    # A kill landed while that step was on the wire, and the
                    # step put a pulse back. Cut it again, the way tune() does.
                    live = self.boards.live_names()
                    for j in arms:
                        if j not in live:
                            self.boards.relax(j)
                    interrupted = True
                    break
            if head:
                self.ctrl.set_angles(head)
            sleep(seconds / steps)
        return {"pose": name, "moved": sorted(start), "skipped": skipped,
                "seconds": round(seconds, 2), "interrupted": interrupted}
