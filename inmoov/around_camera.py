"""The 360 camera: an Insta360 X5 on a pole behind and above FRED.

FRED has three cameras, and each answers a different question:

* the head camera — what he is looking at (it moves with the head);
* the PanaCast on the chest — the ~180 degrees in front of him (fixed);
* this one — everything around him, behind included.

The X5 does its own stitching. In USB webcam mode it offers two MJPG modes:
1920x1080, which is the two lenses' views stacked one above the other, and
2880x1440, which is a finished equirectangular panorama — 360 degrees across,
180 degrees top to bottom, stitched in the camera. This uses the panorama, so
the NUC never has to stitch anything. Decoding a frame costs ~7 ms.

**Where "front" is.** The panorama's centre is wherever the camera's own front
lens points, which depends on how it sits on the pole. ``forward_deg`` is the
correction: the angle in the panorama (0 = its centre, positive = to the right)
that is FRED's front. Every view this class hands out is turned so FRED's front
is in the middle. ``mirror`` flips left and right if the camera turns out to be
mounted so that right in the picture is FRED's left. Both are settings
(``around.forward_deg``, ``around.mirror``) and both need checking once it is on
its pole: stand in front of him, then at his right, and look.

**Runs only while it is wanted.** Unlike the PanaCast, nothing reads this camera
continuously yet, and the X5 is a battery camera that warms up while it streams,
on the USB hub it shares with the reSpeaker, the WiFi dongle and the arm boards.
So it opens when somebody watches or FRED looks, and closes ``idle_stop_s``
after the last use. ``keep_running`` is there for the day something (obstacle
watching) needs it all the time.

**Views for FRED's eyes.** A whole panorama is hard to read directionally, so
``view()`` can also cut a normal-looking perspective picture out of it facing
front, right, behind or left. That is what "is anyone behind me?" should get.
The whole panorama comes labelled FRONT / RIGHT / BEHIND / LEFT along its top.

**Recording.** Because a V4L2 node streams to one opener, nothing else can
record the X5 while this class holds it — so this class records too (for the
STEM events). Frames come off the camera as the JPEGs it already made (an
ffmpeg reader copying them out — see _open), so recording never decodes them in Python: they are
piped as-is to ffmpeg, which decodes and encodes H.265 on the Arc iGPU (VAAPI)
and takes the X5's own stereo mic as the sound track. Measured: ~13% of one
core at 30 fps. Files are 10-minute segments of fragmented MP4 in
``logs/recordings/``, so a crash or a pulled lead costs seconds, not the
event; recording stops by itself when the disk gets low.

A V4L2 node streams to one opener: with the panel running, this class owns the
X5, and anything else (a test script) has to go through the panel.
"""
from __future__ import annotations

import math
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    import cv2
    import numpy as np
    _CV2_ERR = None
except Exception as exc:                # noqa: BLE001 - no OpenCV just means no 360 camera
    cv2 = np = None
    _CV2_ERR = exc

from inmoov.wide_spotter import _resolve_device, _video_nodes

PANORAMA = (2880, 1440)
# Facing -> degrees from FRED's front, positive to his right.
FACINGS = {"front": 0.0, "right": 90.0, "behind": 180.0, "left": -90.0}
VIEW_FOV = 100.0           # horizontal field of a facing view, degrees
VIEW_PITCH = -15.0         # tipped down a little: the camera is above him
WARMUP_FRAMES = 5          # frames to let pass after opening before trusting one
LOST_AFTER = 3.0           # seconds of failed grabs before reopening
RECORD_DIR = Path(__file__).resolve().parent.parent / "logs" / "recordings"
MIN_FREE_GB = 5.0          # stop recording below this much free disk


class Recorder:
    """ffmpeg fed with the X5's own JPEG frames, encoding H.265 on the iGPU.

    ``feed()`` never blocks the camera loop: frames go through a short queue
    to a writer thread, and if ffmpeg falls behind the newest frame is dropped
    (and counted) rather than the camera stalling for everyone else.
    """

    def __init__(self, out_dir: Path, *, fps: float = 30.0, bitrate: str = "20M",
                 segment_s: int = 600, audio: str | None = "plughw:CARD=X5,DEV=0",
                 render: str = "/dev/dri/renderD128", log=None):
        self.out_dir = Path(out_dir)
        self.fps, self.bitrate, self.segment_s = float(fps), bitrate, int(segment_s)
        self.audio, self.render, self._log = audio, render, log
        self.started_at: float | None = None
        self.stopped_at: float | None = None
        self.frames = 0
        self.dropped = 0
        self.error: str | None = None
        self.stamp = ""
        self._q: queue.Queue = queue.Queue(maxsize=30)
        self._proc: subprocess.Popen | None = None
        self._writer: threading.Thread | None = None
        self._next = 0.0
        self._stopping = False

    def command(self) -> list[str]:
        pattern = str(self.out_dir / f"fred360-{self.stamp}-%03d.mp4")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               "-hwaccel", "vaapi", "-hwaccel_device", self.render,
               "-hwaccel_output_format", "vaapi",
               "-use_wallclock_as_timestamps", "1", "-thread_queue_size", "256",
               "-f", "mjpeg", "-i", "pipe:0"]
        if self.audio:
            cmd += ["-thread_queue_size", "1024", "-f", "alsa", "-i", self.audio]
        cmd += ["-map", "0:v"] + (["-map", "1:a"] if self.audio else [])
        cmd += ["-c:v", "hevc_vaapi", "-b:v", self.bitrate,
                "-g", str(int(self.fps * 2)), "-fps_mode", "passthrough",
                "-tag:v", "hvc1"]
        if self.audio:
            # -shortest: the mic never runs out, so without it the file goes
            # on as sound only after the last frame until ffmpeg is killed.
            # Its buffer defaults to 10 s, which held every write back that
            # long (a hard kill at 25 s kept 9.7 s); at 1 s, fragments reach
            # the disk every keyframe (2 s) and a crash costs about that.
            cmd += ["-c:a", "aac", "-b:a", "160k", "-shortest",
                    "-shortest_buf_duration", "1"]
        cmd += ["-f", "segment", "-segment_time", str(self.segment_s),
                "-reset_timestamps", "1", "-segment_format", "mp4",
                "-segment_format_options",
                "movflags=+frag_keyframe+empty_moov+default_base_moof",
                pattern]
        return cmd

    def start(self) -> bool:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            self._proc = subprocess.Popen(self.command(), stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
        except OSError as exc:
            self.error = f"could not start ffmpeg: {exc}"
            return False
        self.started_at, self.stopped_at = time.time(), None
        self._writer = threading.Thread(target=self._write, name="around-rec",
                                        daemon=True)
        self._writer.start()
        if self._log:
            self._log(f"[around] recording to {self.out_dir}/fred360-{self.stamp}-*.mp4")
        return True

    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def feed(self, jpeg: bytes, now: float) -> None:
        """Offer one camera frame; paced to `fps` here, so ffmpeg only ever
        decodes what it keeps."""
        if self._stopping or now < self._next:
            return
        self._next = max(now, self._next + 1.0 / self.fps)
        try:
            self._q.put_nowait(jpeg)
        except queue.Full:
            self.dropped += 1

    def _write(self) -> None:
        proc = self._proc
        while True:
            item = self._q.get()
            if item is None:
                break
            try:
                proc.stdin.write(item)
                self.frames += 1
            except (BrokenPipeError, ValueError, OSError):
                err = b""
                try:
                    err = proc.stderr.read() or b""
                except Exception:       # noqa: BLE001
                    pass
                self.error = ("ffmpeg stopped: " + err.decode("utf-8", "replace")
                              .strip().splitlines()[-1:][0]
                              if err.strip() else "ffmpeg stopped")
                break
        try:
            proc.stdin.close()
        except Exception:               # noqa: BLE001
            pass

    def stop(self) -> None:
        if self._proc is None:
            return
        self._stopping = True                   # no more frames from the camera
        try:
            self._q.put(None, timeout=1.0)
        except queue.Full:
            pass
        if self._writer is not None:
            self._writer.join(timeout=5.0)      # closes ffmpeg's stdin
        try:
            self._proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            # Still going (the mic input can hold it open): SIGINT is ffmpeg's
            # own "finish up" — it closes the last segment properly.
            self._proc.send_signal(signal.SIGINT)
            try:
                self._proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3.0)
        if self._proc.returncode not in (0, None) and not self.error:
            err = (self._proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self.error = f"ffmpeg exited {self._proc.returncode}" + (f": {err.splitlines()[-1]}"
                                                                    if err else "")
        self._proc = None
        self.stopped_at = time.time()
        if self._log:
            self._log(f"[around] recording stopped — {self.frames} frames, "
                      f"{self.dropped} dropped")

    def files(self) -> list[Path]:
        return sorted(self.out_dir.glob(f"fred360-{self.stamp}-*.mp4")) if self.stamp else []

    def status(self) -> dict:
        files = self.files()
        end = self.stopped_at or time.time()
        return {"recording": self.running(),
                "started_at": self.started_at,
                "seconds": round(end - self.started_at, 1) if self.started_at else 0,
                "frames": self.frames, "dropped": self.dropped,
                "files": [f.name for f in files],
                "bytes": sum(f.stat().st_size for f in files if f.exists()),
                "error": self.error}


def _read_part(stream) -> bytes | None:
    """One JPEG from ffmpeg's mpjpeg output (a boundary line, headers with a
    Content-length, a blank line, then exactly that many bytes). None at the
    end of the stream."""
    length = None
    while True:
        try:
            line = stream.readline()
        except (ValueError, OSError):   # closed under us by _end(): that is a stop
            return None
        if not line:
            return None
        line = line.strip()
        if line.lower().startswith(b"content-length:"):
            try:
                length = int(line.split(b":", 1)[1])
            except ValueError:
                length = None
        elif not line and length is not None:
            break
    try:
        data = stream.read(length)
    except (ValueError, OSError):
        return None
    return data if data and len(data) == length else None


def _whole(jpeg: bytes | None) -> bytes | None:
    """Undo the X5's rotated frames.

    Some sessions (from the first frame to the last, or just the first few)
    the camera hands over each JPEG rotated within its buffer: the start
    marker part way in, the end of the same image just before it. Seen with
    OpenCV and with ffmpeg alike, so it is the camera or its driver. Moving the
    head back to the front repaired every such frame tried on 2026-12-05
    (37 of 37); a frame that is fine already is returned as it is.
    """
    if not jpeg or jpeg[:2] == b"\xff\xd8":
        return jpeg
    soi = jpeg.find(b"\xff\xd8\xff")
    if soi <= 0:
        return None
    return jpeg[soi:] + jpeg[:soi]


def _end(proc: subprocess.Popen) -> None:
    """Stop an ffmpeg reader and reap it. Closing its stdout first matters: a
    reader blocked writing a frame nobody reads ignores SIGTERM (measured: 3 s
    to the kill every time); with the pipe gone its write fails and it exits."""
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:                   # noqa: BLE001
        pass
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3.0)
    except Exception:                   # noqa: BLE001 - already gone
        pass


def free_gb(path: Path) -> float:
    p = Path(path)
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free / 1e9


def _label(img, text: str, x: int, y: int, scale: float) -> None:
    """White text with a dark outline, centred on x."""
    font = cv2.FONT_HERSHEY_SIMPLEX
    th = max(1, int(round(scale * 2)))
    (tw, _), _ = cv2.getTextSize(text, font, scale, th)
    org = (int(x - tw / 2), int(y))
    cv2.putText(img, text, org, font, scale, (0, 0, 0), th + 3, cv2.LINE_AA)
    cv2.putText(img, text, org, font, scale, (255, 255, 255), th, cv2.LINE_AA)


class AroundCamera:
    """The X5's panorama: a viewer-counted MJPEG feed for the panel, and
    stills (whole or facing one way) for FRED's look tool."""

    def __init__(self, device: str = "Insta360", *, size=PANORAMA,
                 forward_deg: float = 0.0, mirror: bool = False,
                 idle_stop_s: float = 60.0, keep_running: bool = False,
                 view_hz: float = 10.0, view_width: int = 2048,
                 view_quality: int = 75, record_dir=RECORD_DIR,
                 record_fps: float = 30.0, record_bitrate: str = "20M",
                 record_audio: bool = True, log=None):
        self.device = device
        self.size = tuple(size)
        self.forward_deg = float(forward_deg)
        self.mirror = bool(mirror)
        self.idle_stop_s = float(idle_stop_s)
        self.keep_running = bool(keep_running)
        self.view_hz = float(view_hz)
        self.view_width = int(view_width)
        self.view_quality = int(view_quality)
        self._log = log
        self.last_error: str | None = None if cv2 is not None else str(_CV2_ERR)
        self.record_dir = Path(record_dir)
        self.record_fps = float(record_fps)
        self.record_bitrate = str(record_bitrate)
        self.record_audio = bool(record_audio)
        self._rec: Recorder | None = None      # the current or last recording
        # A recording session: every Recorder since Record was pressed. If
        # ffmpeg dies mid-event the loop starts a new one (a new file) rather
        # than leaving the day unrecorded with nobody noticing.
        self._session: list[Recorder] = []
        self._want_rec = False
        self._rec_retry_at = 0.0

        self._run_lock = threading.Lock()      # start/stop, one at a time
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._cap = None
        self._frame_wh: tuple[int, int] | None = None
        self._last_use = 0.0
        self._maps: dict[tuple, tuple] = {}    # perspective remap tables, by view

        # Latest frame, on a condition so waiters wake when one lands. Raw is
        # the decoded panorama (turned to FRED's front); jpeg is the panel feed.
        self._view = threading.Condition()
        self._viewers = 0
        self._labelled_viewers = 0     # of _viewers, those wanting labels drawn in
        self._wanted = 0                       # stills being waited for
        self._raw = None
        self._jpeg: bytes | None = None
        self._jpeg_lab: bytes | None = None
        self._seq = 0

    # ---- lifecycle --------------------------------------------------------
    def available(self) -> bool:
        return cv2 is not None

    def present(self) -> bool:
        """Is the camera plugged in? (Not whether it is streaming.)"""
        return self.available() and _resolve_device(self.device) is not None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _open(self, tries: int = 3):
        """_open_once, retried: the X5 sometimes sends nothing on an open that
        follows closely on a close (seen twice on 2026-12-05), and comes good
        a moment later."""
        for attempt in range(tries):
            proc = self._open_once()
            if proc is not None or "no camera matching" in (self.last_error or "") \
                    or "not the 2:1 panorama" in (self.last_error or ""):
                return proc
            if self._log:
                self._log(f"[around] open {attempt + 1}/{tries} failed: {self.last_error}")
            if attempt + 1 < tries:
                time.sleep(2.0)
        return None

    def _open_once(self):
        """Start the ffmpeg reader on the X5 and check its first frame.

        ffmpeg reads the camera rather than OpenCV because OpenCV's undecoded
        frames come out rotated on this camera — the JPEG's start marker part
        way through the buffer, its end just before it (seen 2026-12-05; its
        decoded frames are fine). ffmpeg copies the camera's JPEGs out as they
        are, each with its exact length ("mpjpeg"), so a frame is exactly one
        JPEG and recording never has to decode it here.
        """
        node = _resolve_device(self.device)
        if node is None:
            self.last_error = (f"no camera matching {self.device!r} "
                               f"(have: {', '.join(_video_nodes()) or 'none'})")
            return None
        w, h = self.size
        try:
            proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{w}x{h}",
                 "-i", f"/dev/video{node}", "-c:v", "copy", "-f", "mpjpeg", "pipe:1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=1 << 20)
        except OSError as exc:
            self.last_error = f"cannot start ffmpeg: {exc}"
            return None
        # A camera that opens and then sends nothing would block the first
        # read forever; kill the reader after a while so the read returns.
        timer = threading.Timer(6.0, proc.kill)
        timer.start()
        t0 = time.monotonic()
        frame, bad = None, 0
        try:
            # The first frame or two after an open can be junk (it was with
            # OpenCV too), so read past them rather than calling the camera dead.
            for _ in range(WARMUP_FRAMES * 2):
                raw = _read_part(proc.stdout)
                if raw is None:
                    break
                jpeg = _whole(raw)
                if jpeg is None:
                    bad += 1
                    continue
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    break
                bad += 1
        finally:
            timer.cancel()
        waited = time.monotonic() - t0
        if self._log and bad and frame is not None:
            self._log(f"[around] skipped {bad} undecodable frame(s) after opening")
        if frame is None:
            _end(proc)
            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self.last_error = (f"/dev/video{node} delivered no frame "
                               f"({waited:.1f}s, {bad} undecodable, ffmpeg exit {proc.returncode})"
                               + (f": {err.splitlines()[-1]}" if err else ""))
            return None
        fh, fw = frame.shape[:2]
        self._frame_wh = (fw, fh)
        if abs(fw / max(fh, 1) - 2.0) > 0.05:
            # Not the panorama: directions would be wrong, so refuse rather
            # than hand FRED a picture labelled BEHIND that is nothing of the kind.
            _end(proc)
            self.last_error = (f"got {fw}x{fh}, not the 2:1 panorama — is the X5 "
                               "in 360 webcam mode?")
            return None
        self.last_error = None
        return proc

    def start(self) -> bool:
        with self._run_lock:
            if self.is_running():
                return True
            if not self.available():
                return False
            cap = self._open()
            if cap is None:
                return False
            self._cap = cap
            self._stop.clear()
            self._last_use = time.monotonic()
            with self._view:
                self._raw, self._jpeg, self._seq = None, None, 0
            self._thread = threading.Thread(target=self._run, name="around-cam",
                                            daemon=True)
            self._thread.start()
            if self._log:
                self._log(f"[around] 360 camera on {self._frame_wh}")
            return True

    def stop(self) -> None:
        self.stop_recording()
        with self._run_lock:
            self._stop.set()
            self._release()            # ends the reader, so a blocked read returns
            t = self._thread
            if t is not None and t is not threading.current_thread():
                t.join(timeout=3.0)
            self._thread = None
        with self._view:
            self._raw, self._jpeg = None, None
            self._view.notify_all()

    def _release(self) -> None:
        proc, self._cap = self._cap, None
        if proc is not None:
            _end(proc)

    # ---- the loop ---------------------------------------------------------
    def _run(self) -> None:
        interval = 1.0 / max(self.view_hz, 0.1)
        next_frame = 0.0
        while not self._stop.is_set():
            proc = self._cap
            if proc is None:
                with self._view:
                    busy = self._viewers > 0 or self._wanted > 0
                if not (busy or self.keep_running or self._want_rec):
                    break               # lost while nobody needed it: just close
                self._cap = self._open()
                if self._cap is None:
                    self._stop.wait(5.0)
                continue
            # Every frame the camera sends is read (that is what keeps them
            # fresh); only the ones somebody wants are decoded.
            raw = _read_part(proc.stdout)
            if raw is None:
                if self._stop.is_set():
                    break
                self.last_error = "360 camera stopped delivering frames — reopening"
                if self._log:
                    self._log(f"[around] {self.last_error}")
                self._release()
                continue
            jpeg = _whole(raw)
            if jpeg is None:
                continue
            now = time.monotonic()
            rec = self._rec if self._rec is not None and self._rec.running() else None
            if rec is not None and free_gb(self.record_dir) < MIN_FREE_GB:
                rec.error = f"stopped: under {MIN_FREE_GB:g} GB of disk left"
                self._want_rec = False
                threading.Thread(target=self.stop_recording, daemon=True).start()
                rec = None
            if rec is None and self._want_rec and now >= self._rec_retry_at:
                rec = self._restart_recording(now)
            with self._view:
                busy = self._viewers > 0 or self._wanted > 0
            if busy or rec is not None or self._want_rec:
                self._last_use = now
            elif not self.keep_running and now - self._last_use > self.idle_stop_s:
                break
            if rec is not None:
                rec.feed(jpeg, now)
            if not busy or now < next_frame:
                continue
            frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                continue
            next_frame = now + interval
            frame = self._turn(frame)
            # The panel's 360 viewer wants the panorama plain — text drawn in
            # would be warped round the sphere — and 2048x1024, a size WebGL
            # can wrap and filter. A flat viewer (no WebGL) wants it labelled.
            # Each is encoded only while somebody wants it.
            with self._view:
                n_lab, n_plain = (self._labelled_viewers,
                                  self._viewers - self._labelled_viewers)
            small = self._shrink(frame, self.view_width) if (n_lab or n_plain) else None
            plain = self._encode(small, self.view_quality) if n_plain else None
            lab = self._encode(self._labelled(small), self.view_quality) if n_lab else None
            with self._view:
                self._raw = frame
                self._jpeg = plain
                self._jpeg_lab = lab
                self._seq += 1
                self._view.notify_all()
        # Idle (or stopped): give the device back.
        self._release()
        if self._log and not self._stop.is_set():
            self._log("[around] 360 camera idle — closed")
        with self._view:
            self._raw, self._jpeg = None, None
            self._view.notify_all()

    # ---- image maths -------------------------------------------------------
    def _turn(self, frame):
        """Turn the panorama so FRED's front is in the middle."""
        if self.mirror:
            frame = cv2.flip(frame, 1)
        w = frame.shape[1]
        shift = -int(round(self.forward_deg / 360.0 * w)) % w
        return np.roll(frame, shift, axis=1) if shift else frame

    @staticmethod
    def _shrink(frame, width: int):
        h, w = frame.shape[:2]
        if w <= width:
            return frame
        return cv2.resize(frame, (width, max(1, int(h * width / w))),
                          interpolation=cv2.INTER_AREA)

    @staticmethod
    def _labelled(frame):
        """FRONT in the middle, RIGHT and LEFT at the quarters, BEHIND at both
        ends — so a viewer (or the vision model) never has to guess."""
        out = frame.copy()
        h, w = out.shape[:2]
        scale = max(0.5, w / 1600.0)
        y = int(30 * scale)
        for frac, text in ((0.0, "BEHIND"), (0.25, "LEFT"), (0.5, "FRONT"),
                           (0.75, "RIGHT"), (1.0, "BEHIND")):
            x = min(max(frac * w, 60 * scale), w - 60 * scale)
            _label(out, text, x, y, scale)
        return out

    @staticmethod
    def _encode(frame, quality: int) -> bytes | None:
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        return buf.tobytes() if ok else None

    def perspective(self, pano, yaw_deg: float, *, fov_deg: float = VIEW_FOV,
                    pitch_deg: float = VIEW_PITCH, out_w: int = 1024,
                    out_h: int = 768):
        """A normal-looking picture cut out of a (front-centred) panorama,
        facing `yaw_deg` from the front (positive = right)."""
        ph, pw = pano.shape[:2]
        key = (pw, ph, round(yaw_deg, 1), fov_deg, pitch_deg, out_w, out_h)
        maps = self._maps.get(key)
        if maps is None:
            f = (out_w / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
            u, v = np.meshgrid(np.arange(out_w, dtype=np.float32) - out_w / 2.0,
                               np.arange(out_h, dtype=np.float32) - out_h / 2.0)
            x, y, z = u / f, -v / f, np.ones_like(u)          # y up
            p = math.radians(pitch_deg)
            y, z = y * math.cos(p) + z * math.sin(p), -y * math.sin(p) + z * math.cos(p)
            lon = np.arctan2(x, z) + math.radians(yaw_deg)
            lat = np.arctan2(y, np.hypot(x, z))
            mx = ((lon / (2 * math.pi) + 0.5) % 1.0) * pw
            my = (0.5 - lat / math.pi) * ph
            maps = (mx.astype(np.float32), my.astype(np.float32))
            if len(self._maps) > 16:
                self._maps.clear()
            self._maps[key] = maps
        return cv2.remap(pano, maps[0], maps[1], cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_WRAP)

    # ---- what the panel and the brain consume ------------------------------
    def frames(self, labelled: bool = False):
        """Yield JPEGs of the panorama for the panel, starting the camera if
        it is idle. Plain (for the 360 viewer) unless `labelled`. Mirrors
        Camera.frames()."""
        if not self.start():
            raise RuntimeError(self.last_error or "360 camera unavailable")
        with self._view:
            self._viewers += 1
            self._labelled_viewers += 1 if labelled else 0
            last = self._seq
        try:
            while self.is_running():
                with self._view:
                    if not self._view.wait_for(lambda: self._seq != last, timeout=5.0):
                        continue
                    last = self._seq
                    jpeg = self._jpeg_lab if labelled else self._jpeg
                if jpeg:
                    yield jpeg
        finally:
            with self._view:
                self._viewers = max(0, self._viewers - 1)
                if labelled:
                    self._labelled_viewers = max(0, self._labelled_viewers - 1)

    def still(self, timeout: float = 6.0):
        """One fresh decoded panorama (front-centred), or None. Starts the
        camera if idle and lets it settle for a few frames first."""
        if not self.start():
            return None
        with self._view:
            self._wanted += 1
            first = self._seq
        try:
            with self._view:
                ok = self._view.wait_for(
                    lambda: self._raw is not None and self._seq >= max(first + 1,
                                                                       WARMUP_FRAMES),
                    timeout=timeout)
                return self._raw if ok else None
        finally:
            with self._view:
                self._wanted = max(0, self._wanted - 1)

    def view(self, facing: str | None = None, *, max_edge: int = 1568,
             quality: int = 80) -> bytes | None:
        """A JPEG for the look tool: the whole labelled panorama, or a
        perspective view facing front/right/behind/left."""
        pano = self.still()
        if pano is None:
            return None
        if facing in FACINGS:
            w = min(max_edge, 1024)
            img = self.perspective(pano, FACINGS[facing], out_w=w, out_h=w * 3 // 4)
        else:
            img = self._labelled(self._shrink(pano, max_edge))
        return self._encode(img, quality)

    def snapshot(self) -> bytes | None:
        """The panel's single still: the labelled panorama."""
        pano = self.still()
        if pano is None:
            return None
        return self._encode(self._labelled(self._shrink(pano, self.view_width)),
                            self.view_quality)

    # ---- recording ------------------------------------------------------------
    def recording(self) -> bool:
        """Recording was asked for and not stopped. True through a restart's
        few seconds too: the loop is putting it back."""
        return self._want_rec

    def _new_recorder(self) -> Recorder:
        return Recorder(self.record_dir, fps=self.record_fps, bitrate=self.record_bitrate,
                        audio="plughw:CARD=X5,DEV=0" if self.record_audio else None,
                        log=self._log)

    def start_recording(self) -> dict:
        """Record the panorama (and the X5's mic) until stop_recording()."""
        if self.recording():
            return self.recording_status()
        free = free_gb(self.record_dir)
        if free < MIN_FREE_GB + 1:
            raise RuntimeError(f"only {free:.1f} GB of disk free — clear some "
                               "space before recording")
        if not self.start():
            raise RuntimeError(self.last_error or "360 camera unavailable")
        rec = self._new_recorder()
        if not rec.start():
            raise RuntimeError(rec.error or "could not start recording")
        self._rec, self._session = rec, [rec]
        self._want_rec = True
        return self.recording_status()

    def _restart_recording(self, now: float) -> Recorder | None:
        """ffmpeg died while recording was wanted: carry on in a new file."""
        self._rec_retry_at = now + 5.0
        last = self._rec
        if last is not None and last._proc is not None:
            last.stop()                      # reap it; keeps its error
        rec = self._new_recorder()
        if not rec.start():
            if self._log:
                self._log(f"[around] recording restart failed: {rec.error}")
            return None
        if self._log:
            self._log(f"[around] recording restarted after: "
                      f"{(last.error if last else None) or 'ffmpeg stopped'}")
        self._rec = rec
        self._session.append(rec)
        return rec

    def stop_recording(self) -> dict:
        self._want_rec = False
        rec = self._rec
        if rec is not None and rec.running():
            rec.stop()
            self._last_use = time.monotonic()     # idle clock starts now
        return self.recording_status()

    def recording_status(self) -> dict:
        out = {"recording": False, "dir": str(self.record_dir),
               "free_gb": round(free_gb(self.record_dir), 1),
               "fps": self.record_fps, "bitrate": self.record_bitrate,
               "audio": self.record_audio}
        if self._rec is not None:
            out.update(self._rec.status())
            # The whole session, across restarts: length from the first
            # recorder's start, every file, and how often ffmpeg had to be
            # started again (with the last reason).
            first = self._session[0] if self._session else self._rec
            files = [f for r in self._session for f in r.files()]
            end = self._rec.stopped_at or time.time()
            out.update(
                recording=self._want_rec,
                restarting=self._want_rec and not self._rec.running(),
                seconds=round(end - first.started_at, 1) if first.started_at else 0,
                frames=sum(r.frames for r in self._session),
                dropped=sum(r.dropped for r in self._session),
                files=[f.name for f in files],
                bytes=sum(f.stat().st_size for f in files if f.exists()),
                restarts=max(0, len(self._session) - 1),
                last_restart_reason=next((r.error for r in reversed(self._session[:-1])
                                          if r.error), None))
        return out

    def status(self) -> dict:
        with self._view:
            viewers = self._viewers
        return {"available": self.available(), "present": self.present(),
                "running": self.is_running(),
                "size": list(self._frame_wh) if self._frame_wh else None,
                "forward_deg": self.forward_deg, "mirror": self.mirror,
                "keep_running": self.keep_running, "idle_stop_s": self.idle_stop_s,
                "viewers": viewers, "error": self.last_error,
                "recording": self.recording()}
