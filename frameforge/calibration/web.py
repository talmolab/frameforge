"""Local HTTP web server for rack camera matching (/setup) and live calibration (/calibrate).

Uses Python stdlib ThreadingHTTPServer (consistent with entrypoint/server.py):
- Direct MJPEG streaming (/api/stream/<serial>.mjpeg) for low-latency live video
- Server-Sent Events (/api/calibrate/metrics) for real-time focus/exposure/ChArUco telemetry
- Static HTML/CSS served from frameforge/calibration/static/
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import select
import socket
import sys
import termios
import threading
import time
import tty
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ..core.paths import CAMERAS_FILE
from ..entrypoint.handlers import uplink_ip
from ..entrypoint.setup import write_yaml
from .cameras import CameraSession

logger = logging.getLogger("frameforge.calibration.web")

DEFAULT_CALIB_PORT = 8081
_STATIC_DIR = Path(__file__).parent / "static"
_ID_PATTERN = re.compile(r"^cam_\d{2,}$")


class _CalibrationServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        session: CameraSession,
        *,
        initial_path: str = "/setup",
        cameras_path: str = CAMERAS_FILE,
    ) -> None:
        self.session = session
        self.initial_path = initial_path
        self.cameras_path = cameras_path
        self.saved_mapping: dict[str, str] | None = None
        super().__init__(server_address, CalibrationHandler)


class CalibrationHandler(BaseHTTPRequestHandler):
    server: _CalibrationServer

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        query = {k: v[0] for k, v in parse_qs(url.query).items()}

        if path == "/":
            self.send_response(302)
            self.send_header("Location", self.server.initial_path)
            self.end_headers()
            return

        if path == "/setup":
            return self._serve_static("setup.html", "text/html; charset=utf-8")
        if path == "/calibrate":
            return self._serve_static("calibrate.html", "text/html; charset=utf-8")
        if path == "/static/style.css":
            return self._serve_static("style.css", "text/css; charset=utf-8")

        if path == "/api/cameras":
            mode = query.get("mode", "")
            if mode == "match":
                self.server.session.start_match_mode()
            payload = {
                "hostname": socket.gethostname(),
                "mock": self.server.session.mock,
                "cameras": [c.to_dict() for c in self.server.session.list_cameras()],
                "targets": self.server.session.targets.to_dict(),
                "active_serial": self.server.session.active_calib_serial(),
            }
            return self._json(200, payload)

        if path == "/api/match/stream":
            return self._stream_match_grid()

        if path.startswith("/api/stream/") and path.endswith(".mjpeg"):
            serial = unquote(path[len("/api/stream/"):-len(".mjpeg")])
            return self._stream_mjpeg(serial)

        if path == "/api/calibrate/metrics":
            serial = query.get("serial") or self.server.session.active_calib_serial() or ""
            return self._stream_metrics(serial)

        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        body = self._read_json()
        if body is None:
            return

        if path == "/api/cameras/assign":
            return self._handle_assign(body)

        if path == "/api/calibrate/select":
            serial = str(body.get("serial", ""))
            try:
                rec = self.server.session.start_calibrate_camera(serial)
            except KeyError as err:
                return self._json(404, {"error": str(err)})
            except Exception as err:
                return self._json(500, {"error": str(err)})
            return self._json(200, {
                "camera": rec.to_dict(),
                "mock_lens": self.server.session.get_mock_lens(serial),
            })

        if path == "/api/calibrate/mark":
            serial = str(body.get("serial", ""))
            calibrated = bool(body.get("calibrated", True))
            self.server.session.mark_calibrated(serial, calibrated)
            return self._json(200, {"ok": True})

        if path == "/api/calibrate/targets":
            allowed = {
                "focus_min", "focus_metric", "id_mode", "p5_min", "p50_min", "p50_max", "p95_max",
                "target_width_frac", "target_width_tol_frac", "charuco_target_corners",
            }
            updates: dict[str, object] = {}
            for k, v in body.items():
                if k not in allowed:
                    continue
                if k == "charuco_target_corners":
                    updates[k] = int(v)
                elif k == "focus_metric":
                    mode = str(v)
                    if mode in ("tenengrad", "esf", "laplacian"):
                        updates[k] = mode
                elif k == "id_mode":
                    imode = str(v)
                    if imode in ("auto", "code128", "aruco", "qr", "both"):
                        updates[k] = imode
                else:
                    updates[k] = float(v)
            return self._json(200, {"targets": self.server.session.update_targets(**updates)})

        if path == "/api/mock/lens":
            if not self.server.session.mock:
                return self._json(403, {"error": "only available in --mock mode"})
            serial = str(body.get("serial", ""))
            try:
                lens = self.server.session.set_mock_lens(
                    serial,
                    focus_ring=body.get("focus_ring"),
                    zoom_mm=body.get("zoom_mm"),
                    iris_fstop=body.get("iris_fstop"),
                    focus_blur=body.get("focus_blur"),
                    zoom_scale=body.get("zoom_scale"),
                    exposure_gain=body.get("exposure_gain"),
                )
            except KeyError as err:
                return self._json(404, {"error": str(err)})
            return self._json(200, {"lens": lens})

        if path == "/api/shutdown":
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._json(404, {"error": "not found"})

    def _handle_assign(self, body: dict) -> None:
        raw_mapping = body.get("mapping")
        if not isinstance(raw_mapping, dict) or not raw_mapping:
            return self._json(400, {"error": "mapping must be a non-empty object"})

        mapping: dict[str, str] = {}
        known_serials = {c.serial for c in self.server.session.list_cameras()}
        for cam_id, serial in raw_mapping.items():
            cid = str(cam_id).strip()
            ser = str(serial).strip()
            if not _ID_PATTERN.match(cid):
                return self._json(400, {"error": f"invalid camera id {cid!r}; expected cam_XX"})
            if ser not in known_serials:
                return self._json(400, {"error": f"unknown serial {ser!r}"})
            if ser in mapping.values():
                return self._json(400, {"error": f"duplicate serial {ser!r}"})
            mapping[cid] = ser

        self.server.session.update_mapping(mapping)
        self.server.saved_mapping = mapping
        write_yaml(self.server.cameras_path, {
            "cameras": [{"id": cid, "serial": ser} for cid, ser in sorted(mapping.items())]
        })
        return self._json(200, {
            "ok": True,
            "path": self.server.cameras_path,
            "mapping": mapping,
        })

    def _stream_match_grid(self) -> None:
        """Multiplex all match-grid camera feeds over a single SSE connection.

        Avoids saturating the browser's 6-connection-per-origin HTTP/1.1 limit
        when displaying 6+ live camera tiles on /setup.
        """
        self.server.session.start_match_mode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            while True:
                frames: dict[str, str] = {}
                for cam in self.server.session.list_cameras():
                    stream = self.server.session.get_stream(cam.serial)
                    if stream is not None and stream.latest_jpeg is not None:
                        frames[cam.serial] = base64.b64encode(stream.latest_jpeg).decode("ascii")
                if frames:
                    payload = json.dumps({"frames": frames})
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
                time.sleep(0.15)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _stream_mjpeg(self, serial: str) -> None:
        stream = self.server.session.get_stream(serial)
        if stream is None:
            return self._json(404, {"error": f"no active stream for {serial}"})

        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()

        seq = 0
        try:
            while True:
                seq, jpeg = stream.wait_frame(seq, timeout=2.0)
                if jpeg is None:
                    if stream.error:
                        break
                    continue
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
                )
                self.wfile.write(header)
                self.wfile.write(jpeg)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _stream_metrics(self, serial: str) -> None:
        stream = self.server.session.get_stream(serial)
        if stream is None:
            return self._json(404, {"error": f"no active calibration stream for {serial}"})

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        seq = 0
        try:
            while True:
                seq, metrics = stream.wait_metrics(seq, timeout=2.0)
                if metrics is None:
                    continue
                payload = json.dumps(metrics.to_dict())
                self.wfile.write(f"data: {payload}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _serve_static(self, filename: str, content_type: str) -> None:
        file_path = _STATIC_DIR / filename
        if not file_path.is_file():
            return self._json(404, {"error": f"missing asset {filename}"})
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            parsed = json.loads(raw or b"{}")
        except ValueError:
            self._json(400, {"error": "invalid JSON"})
            return None
        if not isinstance(parsed, dict):
            self._json(400, {"error": "JSON body must be an object"})
            return None
        return parsed

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        if not self.path.startswith("/api/stream/") and not self.path.startswith("/api/calibrate/metrics"):
            logger.debug("%s %s", self.address_string(), format % args)


CLI_FALLBACK = "__CLI_FALLBACK__"


def run_web_ui(
    *,
    initial_path: str = "/setup",
    port: int = DEFAULT_CALIB_PORT,
    bind: str = "0.0.0.0",
    mock: bool = False,
    cameras_path: str | None = None,
    allow_cli_fallback: bool = False,
) -> dict[str, str] | str | None:
    """Start the local matching/calibration web UI and block until shutdown, 'x', or Ctrl-C."""
    session = CameraSession(mock=mock)
    conflict = session.check_service_conflict()
    if conflict:
        raise RuntimeError(conflict)

    cameras = session.discover()
    if not cameras:
        raise RuntimeError("no cameras found on the switch")

    target_cameras_path = cameras_path or (
        os.path.join(os.environ.get("TMPDIR", "/tmp"), "frameforge_mock_cameras.yaml")
        if mock else CAMERAS_FILE
    )

    server = _CalibrationServer(
        (bind, port),
        session,
        initial_path=initial_path,
        cameras_path=target_cameras_path,
    )
    host = "127.0.0.1" if mock else (uplink_ip() or socket.gethostname())
    url = f"http://{host}:{port}{initial_path}"
    print(f"FrameForge setup UI listening — open {url}")
    try:
        from .term_qr import render_terminal_qr

        print(render_terminal_qr(url))
    except Exception:
        pass

    fallback_triggered = threading.Event()
    stop_key_watch = threading.Event()
    old_tty_attrs = None
    key_thread: threading.Thread | None = None

    if allow_cli_fallback and sys.stdin.isatty():
        print("Press 'x' for traditional CLI mode, or Ctrl-C (or Finish Setup in browser) to stop.")
        fd = sys.stdin.fileno()
        try:
            old_tty_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)

            def _watch_keys() -> None:
                while not stop_key_watch.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    ch = os.read(fd, 1).decode(errors="ignore").lower()
                    if ch in ("x", "c"):
                        fallback_triggered.set()
                        server.shutdown()
                        return

            key_thread = threading.Thread(target=_watch_keys, daemon=True)
            key_thread.start()
        except Exception:
            old_tty_attrs = None
    else:
        print("Press Ctrl-C (or click Finish Setup in the browser) to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        stop_key_watch.set()
        if key_thread is not None:
            key_thread.join(timeout=1.0)
        if old_tty_attrs is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_tty_attrs)
            except Exception:
                pass
        server.server_close()
        session.close()

    if fallback_triggered.is_set():
        print("\nSwitching to traditional CLI setup...")
        return CLI_FALLBACK
    return server.saved_mapping
