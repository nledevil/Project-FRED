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

Routes keep the arms out of each other's way. A straight glide moves every
joint at once, which is how an arm folded over the other one gets driven
into it. A pose may carry a route:

    "route": {"via": "clear",
              "leave": [["right_arm"], ["left_arm"]],
              "enter": [["left_arm"], ["right_arm"]]}

`via` is a pose to pass through on the way in or out; `leave` and `enter`
are stages, run one after another, each naming parts or joints
("r_shoulder"). Joints no stage names move last, together. Leaving a routed
pose needs to know FRED is in it, so where() compares every joint with the
pose (AT_POSE_DEG). Routes go one pose deep: a via cannot have a via. Fred's
storage pose (forearms folded on his chest, right over left) is the reason.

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
AT_POSE_DEG = 4.0           # every joint this close counts as being in a pose


class PoseError(Exception):
    """A pose that cannot be saved, found or played."""


def part_of(name: str, head_names) -> str | None:
    """Which part a joint belongs to, or None if it is no part we know."""
    if name in head_names:
        return "head"
    side, _, joint = name.partition("_")
    # The arm boards name joints "l_elbow" / "r_wrist" (servo_boards.SIDES);
    # the long spelling is accepted too.
    side = {"l": "left", "r": "right"}.get(side, side)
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
                        "drifted": drifted, "route": p.get("route")})
        return {"poses": out, "where": self.where(),
                "parts": [{"id": k, "label": PART_LABELS[k]} for k in PARTS]}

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
            kept = (poses.get(name) or {}).get("route")   # Update keeps the route
            poses[name] = {"saved_at": datetime.now().isoformat(timespec="seconds"),
                           "parts": parts, "joints": joints}
            if kept:
                poses[name]["route"] = kept
            self._write(poses)
        return {"saved": name, "joints": sorted(joints), "unknown": unknown}

    def delete(self, name: str) -> None:
        with self._file_lock:
            poses = self._load()
            if poses.pop(name, None) is None:
                raise PoseError(f"no pose called {name!r}")
            self._write(poses)

    # ---- routes -----------------------------------------------------------
    def routes(self) -> dict[str, dict]:
        """name -> route, for the poses that have one."""
        return {n: p["route"] for n, p in self._load().items() if p.get("route")}

    def set_route(self, name: str, via=None, enter=None, leave=None) -> dict:
        """Give pose `name` a route (see the module notes). Empty everything
        clears it. Stages are lists of parts or joint names; a stage may also
        be given as one comma-separated string."""
        with self._file_lock:
            poses = self._load()
            if name not in poses:
                raise PoseError(f"no pose called {name!r}")
            via = " ".join(str(via or "").split()) or None
            if via is not None:
                if via == name:
                    raise PoseError("a pose cannot pass through itself")
                if via not in poses:
                    raise PoseError(f"no pose called {via!r} to pass through")
                if poses[via].get("route", {}).get("via"):
                    raise PoseError(f"{via!r} has a via of its own — routes go one "
                                    "pose deep, so pick a pose without one")
                users = sorted(n for n, p in poses.items()
                               if (p.get("route") or {}).get("via") == name)
                if users:
                    raise PoseError(f"{users[0]!r} passes through {name!r}, so it "
                                    "cannot have a via of its own — routes go one "
                                    "pose deep")
            route = {"via": via, "enter": self._clean_stages(enter),
                     "leave": self._clean_stages(leave)}
            if not any(route.values()):
                poses[name].pop("route", None)
            else:
                poses[name]["route"] = route
            self._write(poses)
        return self.describe()

    def _clean_stages(self, stages) -> list[list[str]]:
        known = set(self._limits())
        out = []
        for stage in stages or []:
            if isinstance(stage, str):
                stage = stage.split(",")
            toks = [t.strip() for t in stage if str(t).strip()]
            for t in toks:
                if t not in PARTS and t not in known:
                    raise PoseError(f"{t!r} is neither a part ({', '.join(PARTS)}) "
                                    "nor a joint FRED has")
            if toks:
                out.append(toks)
        return out

    def where(self, tol: float = AT_POSE_DEG) -> str | None:
        """The routed pose FRED is in now, if any: every joint of it known and
        within `tol` degrees. Only routed poses count — they are the ones
        whose way out matters. Most joints wins a tie."""
        best, best_n = None, 0
        for name, route in self.routes().items():
            try:
                want = self.targets(name)
            except PoseError:
                continue
            if not want:
                continue
            ok = True
            for j, a in want.items():
                cur = self._current(j)
                if cur is None or abs(cur - a) > tol:
                    ok = False
                    break
            if ok and len(want) > best_n:
                best, best_n = name, len(want)
        return best

    def plan(self, name: str) -> list[dict]:
        """The legs a move to pose `name` takes from here: each leg is a pose
        to reach and the stages to reach it in (lists of joint names, in
        order; joints no stage names come last, together).

        Out of a routed pose: its `leave` stages, to its `via` if it has one.
        Into a routed pose: to its `via` first if not already there, then its
        `enter` stages. Routes go one pose deep: a via's own route is not
        followed."""
        poses = self._load()
        if name not in poses:
            raise PoseError(f"no pose called {name!r}")
        heads = self._head_names()
        here = self.where()
        legs: list[tuple[str, list]] = []
        if here and here != name:
            r = poses[here].get("route") or {}
            if r.get("via") and r["via"] != name:
                legs.append((r["via"], r.get("leave") or []))
                here = r["via"]
            else:
                legs.append((name, r.get("leave") or []))
        r = poses[name].get("route") or {}
        if r.get("via") and here != r["via"] and r["via"] in poses:
            if legs and legs[-1][0] == name:
                legs[-1] = (r["via"], legs[-1][1])
            elif not legs or legs[-1][0] != r["via"]:
                legs.append((r["via"], []))
        if legs and legs[-1][0] == name:
            legs[-1] = (name, legs[-1][1] + (r.get("enter") or []))
        else:
            legs.append((name, r.get("enter") or []))

        out = []
        for target, stages in legs:
            joints = set(self.targets(target))
            groups, done = [], set()
            for stage in stages:
                g = sorted(j for j in joints - done
                           if j in stage or part_of(j, heads) in stage)
                if g:
                    groups.append(g)
                    done.update(g)
            if joints - done:
                groups.append(sorted(joints - done))
            out.append({"pose": target, "stages": groups})
        return out

    # ---- playing ----------------------------------------------------------
    def go(self, name: str, seconds: float = 2.0, sleep=time.sleep) -> dict:
        """Move into pose `name`, along its route if it or the pose FRED is in
        has one (plan()). Each stage glides over about `seconds`, every joint
        in it arriving together; slower when a joint has far to go (MAX_*_DPS).

        A plain move skips arm joints that are off. A staged move refuses
        instead: the order is what keeps the arms apart, and leaving a joint
        out breaks it.

        Returns what moved, what was skipped and why, the legs taken, and
        whether a kill or stop on the arms cut it short."""
        legs = self.plan(name)
        staged = len(legs) > 1 or any(len(l["stages"]) > 1 for l in legs)
        heads = self._head_names()
        every = sorted({j for l in legs for s in l["stages"] for j in s})
        skipped = self._skips(every)
        if staged and skipped:
            off = sorted(skipped)
            raise PoseError(
                f"{name!r} is a staged move and {len(off)} of its joints can't move "
                f"({off[0]}: {skipped[off[0]]}) — doing it without them could "
                "knock the arms together")
        epoch = self.boards.epoch if self.boards else 0
        moved, total, interrupted = set(), 0.0, False
        for leg in legs:
            want = self.targets(leg["pose"])
            for stage in leg["stages"]:
                group = {j: want[j] for j in stage if j in want and j not in skipped}
                if not group:
                    continue
                took, interrupted = self._glide(group, seconds, epoch, heads, sleep)
                moved.update(group)
                total += took
                if interrupted:
                    break
            if interrupted:
                break
        out = {"pose": name, "moved": sorted(moved), "skipped": skipped,
               "seconds": round(total, 2), "interrupted": interrupted}
        if staged:
            out["legs"] = legs
        return out

    def _skips(self, joints) -> dict[str, str]:
        """Arm joints among `joints` that cannot be moved now, and why."""
        heads = self._head_names()
        arms = [j for j in joints if j not in heads]
        if not arms or not self.boards:
            return {}
        live = self.boards.live_names()
        stopped = self.boards.describe().get("stopped")
        out = {}
        for j in arms:
            if stopped:
                out[j] = "arms are stopped"
            elif j not in live or self._current(j) is None:
                out[j] = "off — switch it on first"
        return out

    def _glide(self, want: dict[str, float], seconds: float, epoch: int, heads,
               sleep) -> tuple[float, bool]:
        """Glide the joints of `want` there together. Returns (seconds taken,
        interrupted by a kill/relax/stop on the arms)."""
        start = {}
        for j in want:
            cur = self._current(j)
            start[j] = cur if cur is not None else self.ctrl.servos[j]["rest_angle"]
        far = max([abs(want[j] - start[j]) / (MAX_HEAD_DPS if j in heads else MAX_ARM_DPS)
                   for j in start] + [0.0])
        seconds = max(MIN_SECONDS, min(MAX_SECONDS, float(seconds)), far)
        steps = max(1, round(seconds * STEP_HZ))
        for i in range(1, steps + 1):
            k = _ease(i / steps)
            at = {j: start[j] + (want[j] - start[j]) * k for j in start}
            head = {j: a for j, a in at.items() if j in heads}
            arms = {j: a for j, a in at.items() if j not in heads}
            if arms:
                if self.boards.epoch != epoch:
                    return seconds * (i - 1) / steps, True
                self.boards.set_angles(arms)
                if self.boards.epoch != epoch:
                    # A kill landed while that step was on the wire, and the
                    # step put a pulse back. Cut it again, the way tune() does.
                    live = self.boards.live_names()
                    for j in arms:
                        if j not in live:
                            self.boards.relax(j)
                    return seconds * i / steps, True
            if head:
                self.ctrl.set_angles(head)
            sleep(seconds / steps)
        return seconds, False
