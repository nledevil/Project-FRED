#!/usr/bin/env python3
"""The arm power board: never mistaken for an arm servo board, and the arms'
supply follows the rule — off until an arm is used, off on relax / stop.

The power board is a third RP2040-Zero on the same USB, with the same
MicroPython USB name as the two arm servo boards, so the port glob finds all
three. What tells them apart is the node type each firmware answers with.
This pins down that:

  * a scan files the power board apart from the servo boards — it is never an
    arm, never a stranger, never sent a servo command; and a servo board is
    never sent a power command
  * a link that was a servo board and starts answering as a power board (or
    the other way round) is dropped, not believed
  * power is switched by side through power.pins; a duplicate pin is refused
  * moving or tuning a joint powers that arm first, and only that arm
  * relax-all, a whole-board kill, stop and close cut it; a single-joint
    kill does not; switching on is refused while stopped, off never is
  * no power board, or no pin for an arm: moves still go (an arm wired
    straight to its supply must keep working)

Fake boards speaking both firmwares' protocols; no hardware.

    python3 tools/test_arm_power.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inmoov import servo_boards as sb                      # noqa: E402
from inmoov.servo_boards import ServoBoards, ServoBoardError   # noqa: E402

FAILURES: list[str] = []
LOG: list[tuple[str, dict]] = []        # (uid, cmd) across every board, in order


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


def refused(fn) -> bool:
    try:
        fn()
    except ServoBoardError:
        return True
    return False


class Fake:
    def __init__(self, uid):
        self.uid, self.cmds, self._out, self.dead = uid, [], [], False

    def reset_input_buffer(self):
        self._out.clear()

    def readline(self):
        return self._out.pop(0) if self._out else b""

    def close(self):
        pass

    def write(self, data):
        if self.dead:
            raise OSError("unplugged")
        cmd = json.loads(data)
        self.cmds.append(cmd)
        LOG.append((self.uid, cmd))
        self._out.append(json.dumps(self.answer(cmd)).encode() + b"\n")


class FakeServo(Fake):
    def __init__(self, uid):
        super().__init__(uid)
        self.enabled, self.us = False, [0] * 16

    def answer(self, cmd):
        op = cmd["op"]
        r = {"node": "servo_board", "uid": self.uid, "ok": True}
        if op == "enable":
            self.enabled = bool(cmd["on"])
        elif op == "set":
            for ch, us in cmd["us"].items():
                self.us[int(ch)] = us
        elif op == "relax":
            r["prev"] = list(self.us)
            for ch in cmd.get("ch", range(16)):
                self.us[ch] = 0
        elif op != "ping":
            r.update(ok=False, error=f"unknown op: {op}")
        r.update(enabled=self.enabled, pca=True, us=self.us)
        return r


class FakePower(Fake):
    def __init__(self, uid):
        super().__init__(uid)
        self.on = {"28": False, "29": False}

    def answer(self, cmd):
        op = cmd["op"]
        r = {"node": "power_board", "uid": self.uid, "ok": True}
        if op == "off":
            self.on = {k: False for k in self.on}
        elif op == "power":
            bad = [k for k in cmd["on"] if k not in self.on]
            if bad:
                r.update(ok=False, error=f"no such output: {bad[0]}")
            else:
                self.on.update({k: bool(v) for k, v in cmd["on"].items()})
        elif op != "ping":
            r.update(ok=False, error=f"unknown op: {op}")
        r["on"] = dict(self.on)
        return r


sb.time.sleep = lambda s: None

right, left, power = FakeServo("rrrr"), FakeServo("llll"), FakePower("pppp")
ports = {"/dev/A": right, "/dev/B": power, "/dev/C": left}
tmp = Path(tempfile.mkdtemp()) / "servo_boards.json"
cfg = {"boards": {
    "rrrr": {"side": "right", "servos": {"elbow": dict(sb.NEW_SERVO, channel=3)}},
    "llll": {"side": "left", "servos": {"elbow": dict(sb.NEW_SERVO, channel=3),
                                        "index": dict(sb.NEW_SERVO, channel=7)}}}}
boards = ServoBoards(config=cfg, path=tmp, heartbeat=False,
                     opener=lambda p: ports[p], lister=lambda: sorted(ports))
d = boards.describe()

print("the scan tells the power board from the arm servo boards")
check("only the two servo boards are arms", sorted(b["uid"] for b in d["boards"]) == ["llll", "rrrr"],
      str([b["uid"] for b in d["boards"]]))
check("the power board is filed as the power board", d["power"]["online"]
      and d["power"]["uid"] == "pppp" and d["power"]["port"] == "/dev/B", str(d["power"]))
check("...and is not a stranger", d["strangers"] == [], str(d["strangers"]))
check("it was never written into the arms' config", "pppp" not in boards.config["boards"])
check("finding it switched nothing on", power.on == {"28": False, "29": False})

print("no pins set yet: moves still go, nothing is powered")
boards.set_angle("r_elbow", 90)
check("the right elbow got its pulse", right.us[3] > 0)
check("the power board was not asked to switch", not any(c["op"] in ("power", "off")
                                                         for c in power.cmds))
check("power reads unknown per arm", boards.power_state() == {"right": None, "left": None},
      str(boards.power_state()))

print("pins: which output feeds which arm")
boards.set_power_pins({"left": 28, "right": 29})
check("saved", boards.power_pins() == {"right": 29, "left": 28}, str(boards.power_pins()))
check("both arms on one output is refused", refused(lambda: boards.set_power_pins({"left": 29})))
check("a made-up side is refused", refused(lambda: boards.set_power_pins({"middle": 1})))
check("and the refusal changed nothing", boards.power_pins() == {"right": 29, "left": 28})
check("both read off now", boards.power_state() == {"right": False, "left": False})

print("moving an arm powers that arm, first, and only that arm")
LOG.clear()
boards.tune("rrrr", "elbow", 100, enable=True)
check("GP29 (right) on", power.on == {"28": False, "29": True}, str(power.on))
first_power = next(i for i, (u, c) in enumerate(LOG) if u == "pppp" and c["op"] == "power")
first_servo = next(i for i, (u, c) in enumerate(LOG) if u == "rrrr" and c["op"] == "set")
check("supply on before the pulse is sent", first_power < first_servo, str(LOG))
LOG.clear()
boards.set_angles({"l_elbow": 90, "l_index": 90})
check("a pose on the left powers GP28 as well", power.on == {"28": True, "29": True})
check("once — not once per joint",
      sum(1 for u, c in LOG if u == "pppp" and c["op"] == "power") == 1, str(LOG))
LOG.clear()
boards.set_angle("l_elbow", 100)
check("already on: the power board is not bothered again",
      not any(u == "pppp" for u, _ in LOG), str(LOG))

print("never a servo command to the power board, never a power command to a servo board")
check("power board saw only ping / power / off",
      {c["op"] for c in power.cmds} <= {"ping", "power", "off"}, str({c["op"] for c in power.cmds}))
check("servo boards never saw power / off",
      not any(c["op"] in ("power", "off") for b in (right, left) for c in b.cmds))

print("letting go cuts the supply")
boards.kill("llll", "index")
check("a single-joint kill leaves the arm powered", power.on["28"] is True)
boards.kill("llll")
check("a whole-board kill cuts that arm", power.on == {"28": False, "29": True}, str(power.on))
boards.relax()
check("relax all cuts both", power.on == {"28": False, "29": False}, str(power.on))
boards.set_angle("r_elbow", 95)
check("a move after relax powers it again", power.on["29"] is True)
boards.disable()
check("stop cuts both", power.on == {"28": False, "29": False})
check("switching on while stopped is refused", refused(lambda: boards.set_power("left", True))
      and refused(lambda: boards.power_pin(28, True)))
check("switching off while stopped is allowed", not refused(lambda: boards.set_power("left", False)))
boards.set_angle("r_elbow", 90)
check("a move while stopped powers nothing", power.on["29"] is False)
boards.enable()

print("a board that changes its story is dropped")
link = boards._links["rrrr"]
link._ser = FakePower("rrrr")           # a power board turned up on the arm's port
check("a servo link answered by a power board refuses", refused(lambda: link.request({"op": "ping"})))
check("...and reads offline", not link.online)
plink = boards._power["pppp"]
plink._ser = FakeServo("pppp")
check("a power link answered by a servo board refuses", refused(lambda: plink.request({"op": "ping"})))
check("power then reads unknown, not off", boards.power_state() == {"right": None, "left": None})
check("switching by hand says why", refused(lambda: boards.set_power("left", True)))
boards.set_angle("l_elbow", 90)
check("moves still go with no power board", left.us[3] > 0)
power.cmds.clear()
boards.scan()
check("a rescan finds both again", boards._links["rrrr"].online and boards.describe()["power"]["online"])

print("pins and the power section survive a restart")
boards.save()
again = ServoBoards(path=tmp, heartbeat=False, opener=lambda p: ports[p], lister=lambda: sorted(ports))
check("pins read back", again.power_pins() == {"right": 29, "left": 28}, str(again.power_pins()))
check("still only two arms", sorted(b["uid"] for b in again.describe()["boards"]) == ["llll", "rrrr"])
again.set_angle("r_elbow", 90)
again.close()
check("close cuts the supply", power.on == {"28": False, "29": False}, str(power.on))

print("the shipped config loads with a power section")
c = sb.load_config()
check("power.pins present", set(c["power"]["pins"]) == {"left", "right"}, str(c.get("power")))
check("no board in the arms' table answers as a power board",
      all("servos" in b for b in c["boards"].values()))

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
    sys.exit(1)
print("all checks passed")
