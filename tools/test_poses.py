#!/usr/bin/env python3
"""Check saved poses against a fake head and fake arms, without the robot.

Two promises worth holding. A pose follows recalibration: it is kept as a
place in each joint's range, so changing min/max moves the pose with it
(Ryan's example — elbow 130 in 70-140, recalibrated to 60-130, plays at 120).
And playing a pose never switches an arm joint on, because a joint that is
off is somewhere unknown and its first pulse sends it there at full speed.

    python3 tools/test_poses.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import poses as pm                          # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


def joint(lo, hi, rest):
    return {"min_angle": lo, "max_angle": hi, "rest_angle": rest}


class Head:
    def __init__(self):
        self.servos = {"neck": joint(27, 138, 85), "jaw": joint(25, 96, 25)}
        self.at = {"neck": 85.0}                    # the jaw has never moved
        self.sent: list[dict] = []

    def get_angle(self, n):
        return self.at.get(n)

    def set_angles(self, angles):
        self.sent.append(dict(angles))
        self.at.update(angles)
        return angles


class Arms:
    def __init__(self, live=("left_elbow",)):
        self.servos = {"left_elbow": joint(70, 140, 90), "left_index": joint(10, 170, 90),
                       "right_elbow": joint(45, 135, 90)}
        self.at = {"left_elbow": 130.0, "left_index": 40.0, "right_elbow": 90.0}
        self.live = set(live)
        self.stopped = False
        self.epoch = 0
        self.sent: list[dict] = []
        self.relaxed: list[str] = []
        self.kill_after = None                      # bump epoch on the Nth send

    def get_angle(self, n):
        return self.at.get(n)

    def live_names(self):
        return set(self.live)

    def describe(self):
        return {"stopped": self.stopped}

    def set_angles(self, angles):
        self.sent.append(dict(angles))
        self.at.update(angles)
        if self.kill_after is not None and len(self.sent) == self.kill_after:
            self.epoch += 1
            self.live.clear()
        return angles

    def relax(self, name=None):
        self.relaxed.append(name)


def fresh(**arms_kw):
    d = tempfile.mkdtemp()
    head, arms = Head(), Arms(**arms_kw)
    return pm.Poses(head, arms, path=Path(d) / "poses.json"), head, arms


def main() -> int:
    print("a pose follows its joints' calibration")
    p, head, arms = fresh()
    p.save("reach", ["left_arm"])
    check("saved as 6/7 of the range", abs(p._load()["reach"]["joints"]["left_elbow"]["f"]
                                          - 60 / 70) < 1e-3)
    check("plays at 130 under the same calibration", p.targets("reach")["left_elbow"] == 130.0)
    arms.servos["left_elbow"].update(min_angle=60, max_angle=130)
    check("Ryan's example: recalibrated to 60-130, it plays at 120",
          p.targets("reach")["left_elbow"] == 120.0, str(p.targets("reach")))
    arms.servos["left_elbow"].update(min_angle=50, max_angle=190)
    check("a wider range scales it too (50 + 6/7 of 140 = 170)",
          p.targets("reach")["left_elbow"] == 170.0, str(p.targets("reach")))
    d = p.describe()["poses"][0]
    row = d["joints"][0]
    check("the page is told it was recalibrated, with both angles",
          d["drifted"] and row["saved_deg"] == 130.0 and row["now_deg"] == 170.0, str(row))

    print("saving")
    p, head, arms = fresh()
    r = p.save("look", ["head"])
    check("only the parts asked for", r["joints"] == ["neck"], str(r))
    check("a joint that never moved is left out, and said so", r["unknown"] == ["jaw"])
    r = p.save("hand", ["left_hand"])
    check("fingers are the hand, not the arm", r["joints"] == ["left_index"], str(r))
    # The real boards name joints "l_elbow" (servo_boards.SIDES). Until
    # 2026-12-05 part_of knew only "left_elbow", so no arm or hand on the robot
    # could be saved at all, and this fake (long names) hid it.
    check("the boards' short names belong to their parts",
          [pm.part_of(n, set()) for n in ("l_elbow", "r_wrist", "l_pinky", "r_thumb")]
          == ["left_arm", "right_arm", "left_hand", "right_hand"])
    for label, args in (("a duplicate name is refused", ("look", ["head"])),
                        ("an empty name is refused", ("  ", ["head"])),
                        ("no parts is refused", ("x", []))):
        try:
            p.save(*args)
            check(label, False)
        except pm.PoseError:
            check(label, True)
    head.at["neck"] = 100.0
    p.save("look", ["head"], overwrite=True)
    check("...unless it is an overwrite", p.targets("look")["neck"] == 100.0)
    p.delete("look")
    check("delete", "look" not in p._load())

    print("playing never switches an arm joint on")
    p, head, arms = fresh(live=("left_elbow",))
    p.save("both", ["head", "left_arm", "left_hand", "right_arm"])
    head.at["neck"] = 40.0
    arms.at["left_elbow"] = 100.0
    out = p.go("both", seconds=0.5, sleep=lambda s: None)
    sent_to = {j for step in arms.sent for j in step}
    check("joints that are off are skipped", set(out["skipped"]) == {"left_index",
                                                                       "right_elbow"},
          str(out["skipped"]))
    check("...and nothing is sent to them", sent_to == {"left_elbow"}, str(sent_to))
    check("the live joint arrives exactly", arms.at["left_elbow"] == 130.0)
    path = [s["left_elbow"] for s in arms.sent]
    check("...gliding, not jumping", len(path) > 5 and all(a <= b for a, b in zip(path, path[1:]))
          and path[0] - 100.0 < 3, f"{len(path)} steps, first {path[0]:.1f}")
    check("the head arrives too", head.at["neck"] == 85.0)

    p, head, arms = fresh(live=("left_elbow",))
    p.save("arm", ["left_arm"])
    arms.at["left_elbow"] = 70.0
    out = p.go("arm", seconds=0.3, sleep=lambda s: None)
    check("a long way is slowed to the arm speed limit (60 deg at 90/s)",
          abs(out["seconds"] - 60 / pm.MAX_ARM_DPS) < 0.01, str(out["seconds"]))

    arms.stopped = True
    out = p.go("arm", sleep=lambda s: None)
    check("with the arms stopped, nothing moves", out["moved"] == []
          and "stopped" in out["skipped"]["left_elbow"])

    print("a kill ends the glide")
    p, head, arms = fresh(live=("left_elbow",))
    p.save("arm", ["left_arm"])
    arms.at["left_elbow"] = 80.0
    arms.kill_after = 3
    out = p.go("arm", seconds=2, sleep=lambda s: None)
    check("stops at the step the kill landed on", out["interrupted"] and len(arms.sent) == 3,
          f"{len(arms.sent)} steps")
    check("...and cuts the pulse that step put back", arms.relaxed == ["left_elbow"],
          str(arms.relaxed))

    print("routes keep the arms apart")
    p, head, arms = fresh(live=("left_elbow", "left_index", "right_elbow"))
    nap = lambda s: None
    arms.at.update(left_elbow=140.0, left_index=170.0, right_elbow=135.0)
    p.save("storage", ["left_arm", "left_hand", "right_arm"])
    arms.at.update(left_elbow=70.0, left_index=90.0, right_elbow=45.0)
    p.save("clear", ["left_arm", "left_hand", "right_arm"])
    arms.at.update(left_elbow=100.0, right_elbow=90.0)
    p.save("wave", ["left_arm", "right_arm"])
    p.set_route("storage", via="clear", leave=[["right_arm"], ["left_arm"]],
                enter=["left_arm, left_hand", "right_elbow"])
    check("a route is kept and shown", p.describe()["poses"][1]["route"]["via"] == "clear")

    arms.at.update(left_elbow=140.0, left_index=170.0, right_elbow=135.0)
    check("knows he is in storage", p.where() == "storage")
    arms.at["right_elbow"] = 132.0
    check("...within a few degrees", p.where() == "storage")
    arms.at["right_elbow"] = 120.0
    check("...and not when a joint is well off", p.where() is None)
    arms.at["right_elbow"] = 135.0

    legs = p.plan("wave")
    check("out of storage: through clear, right arm first",
          [l["pose"] for l in legs] == ["clear", "wave"]
          and legs[0]["stages"][:2] == [["right_elbow"], ["left_elbow"]], str(legs))
    arms.sent.clear()
    out = p.go("wave", seconds=0.5, sleep=nap)
    first_left = next(i for i, s in enumerate(arms.sent) if "left_elbow" in s)
    check("...the right arm has finished before the left one starts",
          all("left_elbow" not in s for s in arms.sent[:first_left])
          and arms.sent[first_left - 1]["right_elbow"] == 45.0, f"at step {first_left}")
    check("...and he arrives", arms.at["left_elbow"] == 100.0 and arms.at["right_elbow"] == 90.0
          and not out["interrupted"] and len(out["legs"]) == 2, str(out))
    last_index = max(i for i, s in enumerate(arms.sent) if "left_index" in s)
    check("leaving storage, no step moves both arms (wave itself is one stage)",
          not any("left_elbow" in s and "right_elbow" in s
                  for s in arms.sent[:last_index + 1]))

    legs = p.plan("storage")
    check("into storage: to clear first, then left arm and hand, then right",
          [l["pose"] for l in legs] == ["clear", "storage"]
          and legs[1]["stages"] == [["left_elbow", "left_index"], ["right_elbow"]], str(legs))
    p.go("storage", seconds=0.5, sleep=nap)
    check("...and he is in storage", p.where() == "storage")
    p.go("clear", seconds=0.5, sleep=nap)
    check("storage straight to its via: one leg, leave order kept",
          arms.at["right_elbow"] == 45.0 and p.where() is None)

    arms.at.update(left_elbow=140.0, left_index=170.0, right_elbow=135.0)
    p.save("storage", ["left_arm", "left_hand", "right_arm"], overwrite=True)
    check("Update keeps the route", p._load()["storage"].get("route", {}).get("via") == "clear")
    p.set_route("storage")
    check("an empty route clears it", "route" not in p._load()["storage"])
    p.set_route("storage", via="clear", leave=[["right_arm"]])

    for label, kw in (("a via that is not a pose is refused", {"via": "nowhere"}),
                      ("a pose cannot be its own via", {"via": "storage"}),
                      ("a stage naming nothing FRED has is refused", {"enter": [["tail"]]})):
        try:
            p.set_route("storage", **kw)
            check(label, False)
        except pm.PoseError:
            check(label, True)
    try:
        p.set_route("clear", via="wave")
        check("a pose another passes through cannot get a via", False)
    except pm.PoseError:
        check("a pose another passes through cannot get a via", True)
    p.set_route("wave", via="clear")
    try:
        p.set_route("storage", via="wave")
        check("a via with a via of its own is refused", False)
    except pm.PoseError:
        check("a via with a via of its own is refused", True)
    p.set_route("wave")

    arms.at.update(left_elbow=140.0, left_index=170.0, right_elbow=135.0)
    arms.live.discard("left_index")
    sent = len(arms.sent)
    try:
        p.go("wave", sleep=nap)
        check("a staged move with a joint off is refused", False)
    except pm.PoseError as e:
        check("a staged move with a joint off is refused", "left_index" in str(e), str(e))
    check("...before anything moves", len(arms.sent) == sent)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
