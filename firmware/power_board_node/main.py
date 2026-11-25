# FRED arm power node — Waveshare RP2040-Zero (MicroPython)
#
# Switches the servo supply (V+) of each arm through a MOSFET module, one GPIO
# per arm. It exists because the arms' servos are digital: they hold their
# last position with no signal at all, so "relax" on the servo board stops
# commanding but leaves the arm stiff and drawing current. Only cutting V+
# lets an arm go limp, and only cutting V+ is a real stop.
#
# Like the servo boards it is deliberately dumb. It does not know which arm is
# on which pin — config/servo_boards.json says so on the NUC — it reports the
# RP2040's unique id and switches pins it is told to switch.
#
# SAFETY, in order of how much it matters:
#   * Every output is driven OFF before anything else at boot.
#   * If the host says nothing for HOST_TIMEOUT_MS every output goes OFF: a
#     crashed brain cannot leave an arm powered. The arm drops under its own
#     weight when this happens.
#   * Only the pins in OUT_PINS can be switched, whatever the host asks.
#
# OFF only holds while this board runs. Unplugged or in reset the pins float,
# and what the arm does then is up to the MOSFET module's own gate pull-down.
#
# WIRING: MOSFET module trigger/signal -> GP28 and GP29 (one module each),
#         module GND -> GND here. Servo supply through the modules' load side.
#
# PROTOCOL: one JSON object per line each way over USB serial. Every command is
# answered with one status line.
#   {"op":"ping"}
#   {"op":"power","on":{"28":true,"29":false}}    switch outputs (others untouched)
#   {"op":"off"}                                   every output off
#   -> {"node":"power_board","uid":"e66...","ok":true,
#       "on":{"28":false,"29":false},"uptime_ms":1234}
#       (+ "error", "tripped" when set)
#
# SETUP: flash MicroPython (WAVESHARE_RP2040_ZERO UF2), then from the repo:
#   python3 firmware/pico_sensor_node/push.py --port <tty> firmware/power_board_node/main.py

import json
import select
import sys
import time

from machine import Pin, unique_id

# ---- CONFIG (edit these) --------------------------------------------------
NODE_ID = "power_board"
OUT_PINS = (28, 29)
ACTIVE_HIGH = True         # trigger high = MOSFET on = arm powered
HOST_TIMEOUT_MS = 3000     # silence from the host before everything goes off
MAX_LINE = 512
# ---------------------------------------------------------------------------

_pins = {}
_on = {}


def _drive(n, on):
    _pins[n].value(1 if (on == ACTIVE_HIGH) else 0)
    _on[n] = bool(on)


def setup():
    for n in OUT_PINS:
        _pins[n] = Pin(n, Pin.OUT, value=0 if ACTIVE_HIGH else 1)
        _on[n] = False


def all_off():
    for n in OUT_PINS:
        _drive(n, False)


UID = "".join("%02x" % b for b in unique_id())
tripped = None


def reply(uptime_ms, error=None):
    msg = {"node": NODE_ID, "uid": UID, "ok": error is None,
           "on": {str(n): _on[n] for n in OUT_PINS}, "uptime_ms": uptime_ms}
    if error:
        msg["error"] = error
    if tripped:
        msg["tripped"] = tripped
    try:
        print(json.dumps(msg))
    except Exception:
        pass


def handle(line):
    global tripped
    try:
        cmd = json.loads(line)
    except ValueError:
        return "not JSON"
    if not isinstance(cmd, dict):
        return "not an object"
    op = cmd.get("op")
    if op == "ping":
        return None
    if op == "off":
        all_off()
        return None
    if op == "power":
        want = cmd.get("on")
        if not isinstance(want, dict):
            return "power needs an 'on' object"
        for k in want:
            try:
                if int(k) not in _pins:
                    return "no such output: %s" % k
            except ValueError:
                return "no such output: %s" % k
        for k, v in want.items():
            _drive(int(k), bool(v))
        if any(want.values()):
            tripped = None
        return None
    return "unknown op: %s" % op


def main():
    global tripped
    setup()
    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)
    buf = ""
    overflow = False
    start = last_heard = time.ticks_ms()
    while True:
        ready = poll.poll(10)
        now = time.ticks_ms()
        while ready:
            c = sys.stdin.read(1)
            if c in ("\n", "\r"):
                line, buf = buf.strip(), ""
                if overflow:
                    overflow = False
                    reply(time.ticks_diff(now, start), "line too long")
                elif line:
                    last_heard = now
                    reply(time.ticks_diff(now, start), handle(line))
            elif len(buf) < MAX_LINE:
                buf += c
            else:
                overflow = True
            ready = poll.poll(0)
        if (HOST_TIMEOUT_MS and any(_on.values())
                and time.ticks_diff(now, last_heard) > HOST_TIMEOUT_MS):
            all_off()
            tripped = "host_silent"
            reply(time.ticks_diff(now, start))


if __name__ == "__main__":
    # Ctrl-C (push.py replacing this file) or a crash must not leave an arm
    # powered: everything goes off on the way out, whatever the reason.
    try:
        main()
    finally:
        try:
            all_off()
        except Exception:
            pass
