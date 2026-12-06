#!/usr/bin/env python3
"""Check the 360 camera's maths and plumbing without the camera.

What matters here: a rotated frame from the X5 comes back whole; the
panorama is turned so his front is in the middle; "behind" really is behind
(a synthetic panorama with a colour per direction); and the look tool asks
the 360 camera for the right facing, and says so plainly when it can't.

    venv/bin/python tools/test_around_camera.py
"""
from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cv2                                              # noqa: E402
import numpy as np                                      # noqa: E402

from inmoov import around_camera as ac                  # noqa: E402
from inmoov import commands                             # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = ""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(label)


# Colours by direction from his front (BGR): front red, right green,
# behind blue, left yellow.
COLOURS = {"front": (0, 0, 255), "right": (0, 255, 0),
           "behind": (255, 0, 0), "left": (0, 255, 255)}


def compass(w=720, h=360, front_at_deg=0.0):
    """A panorama whose quarter centred on each direction is that direction's
    colour, with his front `front_at_deg` right of the picture's centre."""
    img = np.zeros((h, w, 3), np.uint8)
    for x in range(w):
        lon = (x / w - 0.5) * 360.0 - front_at_deg      # degrees from his front
        lon = (lon + 180.0) % 360.0 - 180.0
        name = ("front" if abs(lon) <= 45 else "right" if 45 < lon <= 135
                else "left" if -135 <= lon < -45 else "behind")
        img[:, x] = COLOURS[name]
    return img


def dominant(img) -> str:
    mean = img.reshape(-1, 3).mean(axis=0)
    return min(COLOURS, key=lambda k: np.abs(mean - np.array(COLOURS[k])).sum())


def main() -> int:
    print("a rotated X5 frame comes back whole")
    ok, buf = cv2.imencode(".jpg", np.full((40, 80, 3), 128, np.uint8))
    jpeg = buf.tobytes()
    cut = len(jpeg) * 2 // 3
    rotated = jpeg[cut:] + jpeg[:cut]
    check("a whole frame is left alone", ac._whole(jpeg) is jpeg)
    check("a rotated frame is put back", ac._whole(rotated) == jpeg)
    check("...and decodes", cv2.imdecode(np.frombuffer(ac._whole(rotated), np.uint8), 1)
          is not None)
    check("no start marker at all is dropped", ac._whole(b"\x00\x01" * 50) is None)

    print("ffmpeg's mpjpeg stream splits into exact frames")
    stream = b"".join(b"--ffmpeg\r\nContent-type: image/jpeg\r\nContent-length: %d\r\n\r\n"
                      % len(j) + j + b"\r\n" for j in (jpeg, rotated))
    s = io.BytesIO(stream)
    check("first frame", ac._read_part(s) == jpeg)
    check("second frame", ac._read_part(s) == rotated)
    check("end of stream is None", ac._read_part(s) is None)
    check("a truncated frame is None",
          ac._read_part(io.BytesIO(stream[:len(stream) // 3])) is None)

    print("his front ends up in the middle")
    cam = ac.AroundCamera()
    turned = cam._turn(compass())
    h, w = turned.shape[:2]
    check("front in the middle already", dominant(turned[:, w // 2 - 20:w // 2 + 20]) == "front")
    cam.forward_deg = 90.0
    turned = cam._turn(compass(front_at_deg=90.0))
    check("front 90 deg right in the camera: turned back to the middle",
          dominant(turned[:, w // 2 - 20:w // 2 + 20]) == "front")
    check("...right at three quarters", dominant(turned[:, 3 * w // 4 - 20:3 * w // 4 + 20])
          == "right")
    check("...behind at the edges", dominant(turned[:, :20]) == "behind"
          and dominant(turned[:, -20:]) == "behind")
    cam.forward_deg, cam.mirror = 0.0, True
    turned = cam._turn(compass())
    check("mirror swaps right and left",
          dominant(turned[:, 3 * w // 4 - 20:3 * w // 4 + 20]) == "left")
    cam.mirror = False

    print("a facing view looks that way")
    pano = compass()
    for facing, yaw in ac.FACINGS.items():
        view = cam.perspective(pano, yaw, out_w=160, out_h=120, pitch_deg=0.0)
        check(f"{facing} sees {facing}", dominant(view) == facing, dominant(view))
    labelled = cam._labelled(pano)
    check("labels drawn without changing the size", labelled.shape == pano.shape)

    print("the look tool and the 360 camera")
    asked = []

    class FakeAround:
        def __init__(self, present=True, frame=b"JPEG"):
            self._present, self._frame = present, frame

        def present(self):
            return self._present

        def view(self, facing=None, **kw):
            asked.append(facing)
            return self._frame

    ctx = SimpleNamespace(around=FakeAround())
    jpeg_out, why = commands.capture_view(ctx, source="around", facing="behind")
    check("asks the camera for the facing", asked == ["behind"] and jpeg_out == b"JPEG")
    commands.capture_view(ctx, source="around")
    check("no facing means the whole circle", asked[-1] is None)
    _, why = commands.capture_view(SimpleNamespace(around=FakeAround(present=False)),
                                   source="around")
    check("unplugged: says so", "isn't plugged in" in why, why)
    _, why = commands.capture_view(SimpleNamespace(around=None), source="around")
    check("no 360 camera at all: says so", "all the way around" in why, why)
    _, why = commands.capture_view(SimpleNamespace(around=FakeAround(frame=None)),
                                   source="around")
    check("no picture: says so", "didn't give me a picture" in why, why)
    tool = next(t for t in commands.CLAUDE_TOOLS if t["name"] == commands.VISION_TOOL)
    props = tool["input_schema"]["properties"]
    check("the tool offers 'around' and the four facings",
          "around" in props["camera"]["enum"]
          and set(props["facing"]["enum"]) == set(ac.FACINGS))

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
