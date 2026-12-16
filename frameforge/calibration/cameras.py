"""Camera session management for visual matching (2x3 grid) and live calibration.

Handles both real Basler GigE cameras (via PylonSource, with collision-free IP
assignment) and synthetic mock cameras (--mock) for local development and UI testing.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np

from ..config import AcqCfg, CameraCfg, load_config
from ..entrypoint.setup import read_cameras
from ..entrypoint.system import SystemAdapter
from ..sources import Frame, make_source
from .metrics import CalibrationAnalyzer, CalibrationTargets, FrameMetrics, encode_jpeg

logger = logging.getLogger("frameforge.calibration")

_CAM_NUM_RE = re.compile(r"(\d+)$")
_TEMP_IP_START = 201
_RECORDING_IP_OFFSET = 100
_MATCH_FPS = 8.0
_MATCH_MAX_WIDTH = 640
_CALIB_FPS = 15.0
_CALIB_MAX_WIDTH = 1280
_CHARUCO_EVERY = 3


@dataclass
class CameraRecord:
    serial: str
    model: str
    ip: str
    cam_id: str | None = None
    assigned_ip: str = ""
    calibrated: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def plan_camera_ips(
    serials: list[str],
    mapping: dict[str, str],
    subnet: str = "192.168.10",
) -> dict[str, str]:
    """Assign collision-free IPs to every camera.

    Mapped cameras get their recording IP (``{subnet}.{100 + N}``). Unmapped
    cameras get distinct temporary IPs starting at ``.201`` so all cameras can
    stream simultaneously without ARP/IP collisions (fixes issue #1).
    """
    serial_to_id = {serial: cam_id for cam_id, serial in mapping.items()}
    result: dict[str, str] = {}
    used_octets: set[int] = set()

    for serial in serials:
        cam_id = serial_to_id.get(serial)
        if cam_id:
            match = _CAM_NUM_RE.search(cam_id)
            if match:
                octet = _RECORDING_IP_OFFSET + int(match.group(1))
                if 1 <= octet <= 254 and octet not in used_octets:
                    used_octets.add(octet)
                    result[serial] = f"{subnet}.{octet}"

    next_temp = _TEMP_IP_START
    for serial in serials:
        if serial in result:
            continue
        while next_temp in used_octets and next_temp < 254:
            next_temp += 1
        used_octets.add(next_temp)
        result[serial] = f"{subnet}.{next_temp}"
        next_temp += 1

    return result


class MockCameraSource:
    """Synthetic overhead cage camera with a real ChArUco board and tunable lens."""

    def __init__(
        self,
        serial: str,
        cage_index: int,
        width: int = 960,
        height: int = 720,
    ) -> None:
        self.serial = serial
        self.cage_index = cage_index
        self.width = width
        self.height = height
        self._lock = threading.Lock()
        # Realistic C-mount varifocal lens rings:
        # - focus_ring: 0.0 (Near) .. 1.0 (Far); sharpness peaks at true_focus (bell curve!)
        # - zoom_mm: 4.0mm (Wide) .. 12.0mm (Tele); ~7.5mm matches target ChArUco width
        # - iris_fstop: 1.4 (Open/Bright) .. 16.0 (Closed/Dark); f/4.0 is nominal
        self._true_focus: float = [0.50, 0.44, 0.58, 0.47, 0.55, 0.42][cage_index % 6]
        self.focus_ring: float = [0.50, 0.24, 0.80, 0.39, 0.78, 0.35][cage_index % 6]
        self.zoom_mm: float = [7.5, 6.2, 8.9, 7.2, 7.9, 5.9][cage_index % 6]
        self.iris_fstop: float = [4.0, 4.8, 3.2, 4.0, 5.6, 2.8][cage_index % 6]
        self._blur_override: float | None = None
        self._zoom_override: float | None = None
        self._gain_override: float | None = None
        self._board_img = self._render_charuco_board()
        self._base_image = self._load_mock_image(cage_index)
        if self._base_image is not None:
            self.height, self.width = self._base_image.shape[:2]
        self._frame_id = 0
        self._open = False

    @staticmethod
    def _load_mock_image(cage_index: int) -> np.ndarray | None:
        mock_dir = os.environ.get("FF_MOCK_IMAGES_DIR", "").strip()
        if not mock_dir:
            return None
        path = Path(mock_dir)
        if path.is_file():
            img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            return img
        if not path.is_dir():
            return None
        files = sorted(
            p for p in path.iterdir()
            if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
        )
        if not files:
            return None
        return cv2.imread(str(files[cage_index % len(files)]), cv2.IMREAD_GRAYSCALE)

    def _render_charuco_board(self) -> np.ndarray:
        aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
        board = cv2.aruco.CharucoBoard([7, 9], 18.0, 13.5, aruco_dict)
        # Render landscape (9 cols wide x 7 rows tall) by rotating 90 deg
        img = board.generateImage((420, 540), marginSize=12, borderBits=1)
        rotated = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
        # Map 0..255 to realistic printed-paper reflectance (24..228) so nominal f/4 doesn't clip
        return np.clip(24 + (rotated.astype(np.float32) / 255.0) * 204.0, 0, 255).astype(np.uint8)

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def _effective_optics(self) -> tuple[float, float, float]:
        """Compute (blur_sigma, zoom_scale, exposure_gain) from physical lens rings."""
        # Slight varifocal shift: zooming nudges the focal plane slightly
        focal_shift = (self.zoom_mm - 7.5) * 0.015
        effective_plane = self._true_focus + focal_shift
        # Wider iris (lower f-stop) = shallower depth of field = steeper defocus away from peak
        dof_gain = 14.0 + max(0.0, (5.6 - self.iris_fstop) * 1.6)
        ring_blur = abs(self.focus_ring - effective_plane) * dof_gain

        blur = self._blur_override if self._blur_override is not None else ring_blur
        zoom = self._zoom_override if self._zoom_override is not None else (self.zoom_mm / 7.5)
        # f/4.0 -> 1.0x gain; wider f-stop brightens, smaller f-stop darkens
        ring_gain = (4.0 / max(1.2, self.iris_fstop)) ** 0.85
        gain = self._gain_override if self._gain_override is not None else ring_gain
        return blur, zoom, gain

    def set_lens(
        self,
        *,
        focus_ring: float | None = None,
        zoom_mm: float | None = None,
        iris_fstop: float | None = None,
        focus_blur: float | None = None,
        zoom_scale: float | None = None,
        exposure_gain: float | None = None,
    ) -> dict:
        with self._lock:
            if focus_ring is not None:
                self.focus_ring = max(0.0, min(1.0, float(focus_ring)))
                self._blur_override = None
            if zoom_mm is not None:
                self.zoom_mm = max(4.0, min(12.0, float(zoom_mm)))
                self._zoom_override = None
            if iris_fstop is not None:
                self.iris_fstop = max(1.4, min(16.0, float(iris_fstop)))
                self._gain_override = None
            if focus_blur is not None:
                self._blur_override = max(0.0, min(14.0, float(focus_blur)))
            if zoom_scale is not None:
                self._zoom_override = max(0.55, min(1.55, float(zoom_scale)))
            if exposure_gain is not None:
                self._gain_override = max(0.35, min(1.85, float(exposure_gain)))
            return self.get_lens()

    def get_lens(self) -> dict:
        blur, zoom, gain = self._effective_optics()
        return {
            "focus_ring": round(self.focus_ring, 3),
            "zoom_mm": round(self.zoom_mm, 2),
            "iris_fstop": round(self.iris_fstop, 2),
            "focus_blur": round(blur, 2),
            "zoom_scale": round(zoom, 2),
            "exposure_gain": round(gain, 2),
        }

    def grab(self) -> Frame | None:
        if not self._open:
            return None
        with self._lock:
            blur, zoom, gain = self._effective_optics()

        self._frame_id += 1
        if self._base_image is not None:
            h, w = self._base_image.shape[:2]
            if abs(zoom - 1.0) > 1e-3:
                cx, cy = w / 2.0, h / 2.0
                mat = np.array(
                    [[zoom, 0.0, cx * (1.0 - zoom)], [0.0, zoom, cy * (1.0 - zoom)]],
                    dtype=np.float32,
                )
                canvas = cv2.warpAffine(
                    self._base_image,
                    mat,
                    (w, h),
                    flags=cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_CONSTANT,
                    borderValue=18,
                )
            else:
                canvas = self._base_image.copy()
        else:
            canvas = np.full((self.height, self.width), 38, dtype=np.uint8)

            # Draw overhead cage floor rectangle scaled by zoom
            cage_w = int(self.width * 0.72 * zoom)
            cage_h = int(self.height * 0.72 * zoom)
            x0 = (self.width - cage_w) // 2
            y0 = (self.height - cage_h) // 2
            x1 = min(self.width - 1, x0 + cage_w)
            y1 = min(self.height - 1, y0 + cage_h)
            cv2.rectangle(canvas, (max(0, x0), max(0, y0)), (x1, y1), 124, -1)
            cv2.rectangle(canvas, (max(0, x0), max(0, y0)), (x1, y1), 165, 3)

            # Subtle cage number label on floor so operator can visually match 1..6
            cv2.putText(
                canvas,
                f"CAGE {self.cage_index + 1}",
                (max(12, x0 + 18), max(36, y0 + 36)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.9,
                68,
                2,
                cv2.LINE_AA,
            )

            # Paste ChArUco board centered on cage floor, scaled by zoom.
            # Inner ChArUco corners span (10/12) of the outer board width plus margin,
            # so an outer board at ~52% of frame width yields ~42% inner-corner span at zoom=1.0.
            board_w = max(80, int(self.width * 0.52 * zoom))
            board_h = max(40, int(board_w * (self._board_img.shape[0] / self._board_img.shape[1])))
            resized = cv2.resize(self._board_img, (board_w, board_h), interpolation=cv2.INTER_AREA)

            bx0 = (self.width - board_w) // 2 + (self.cage_index - 2) * 4
            by0 = (self.height - board_h) // 2 + (self.cage_index % 2) * 6
            sx0 = max(0, -bx0)
            sy0 = max(0, -by0)
            dx0 = max(0, bx0)
            dy0 = max(0, by0)
            copy_w = min(board_w - sx0, self.width - dx0)
            copy_h = min(board_h - sy0, self.height - dy0)
            if copy_w > 0 and copy_h > 0:
                canvas[dy0:dy0 + copy_h, dx0:dx0 + copy_w] = resized[sy0:sy0 + copy_h, sx0:sx0 + copy_w]

            # Subtle live pulse dot in corner of cage so feed is visibly alive
            phase = (math.sin(time.monotonic() * 3.0 + self.cage_index) + 1.0) * 0.5
            dot_x = min(self.width - 20, max(20, x1 - 24))
            dot_y = min(self.height - 20, max(20, y0 + 24))
            cv2.circle(canvas, (dot_x, dot_y), 6, int(150 + 80 * phase), -1)

        # Apply simulated focus blur
        if blur > 0.15:
            ksize = int(blur * 2) * 2 + 1
            canvas = cv2.GaussianBlur(canvas, (ksize, ksize), blur)

        # Apply exposure gain + slight sensor noise
        noise = np.random.normal(0.0, 1.8, canvas.shape)
        out = np.clip(canvas.astype(np.float32) * gain + noise, 0, 255).astype(np.uint8)
        return Frame(out, time.time_ns(), self._frame_id)


class CameraStream:
    """Background grabber for a single camera publishing MJPEG frames & metrics."""

    def __init__(
        self,
        source,
        *,
        target_fps: float,
        max_width: int | None,
        jpeg_quality: int = 75,
        analyzer: CalibrationAnalyzer | None = None,
    ) -> None:
        self.source = source
        self.target_fps = target_fps
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self.analyzer = analyzer

        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._latest_jpeg: bytes | None = None
        self._latest_metrics: FrameMetrics | None = None
        self._seq = 0
        self._error: str | None = None

    def start(self) -> None:
        self.source.open()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        try:
            self.source.close()
        except Exception:
            pass
        with self._cond:
            self._cond.notify_all()

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def latest_jpeg(self) -> bytes | None:
        with self._cond:
            return self._latest_jpeg

    def wait_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        with self._cond:
            self._cond.wait_for(
                lambda: self._seq != last_seq or self._stop.is_set(),
                timeout=timeout,
            )
            return self._seq, self._latest_jpeg

    def wait_metrics(self, last_seq: int, timeout: float = 2.0) -> tuple[int, FrameMetrics | None]:
        with self._cond:
            self._cond.wait_for(
                lambda: self._seq != last_seq or self._stop.is_set(),
                timeout=timeout,
            )
            return self._seq, self._latest_metrics

    def _loop(self) -> None:
        interval = 1.0 / max(1.0, self.target_fps)
        frame_idx = 0
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                frame = self.source.grab()
            except Exception as err:
                self._error = str(err)
                logger.warning("camera grab error: %s", err)
                time.sleep(0.5)
                continue

            if frame is None:
                time.sleep(0.05)
                continue

            metrics = None
            if self.analyzer is not None:
                detect_board = (frame_idx % _CHARUCO_EVERY == 0)
                metrics = self.analyzer.analyze(frame.array, detect_board=detect_board)

            jpeg = encode_jpeg(
                frame.array,
                quality=self.jpeg_quality,
                max_width=self.max_width,
            )
            with self._cond:
                self._latest_jpeg = jpeg
                if metrics is not None:
                    self._latest_metrics = metrics
                self._seq += 1
                self._cond.notify_all()

            frame_idx += 1
            elapsed = time.monotonic() - t0
            remaining = interval - elapsed
            if remaining > 0:
                self._stop.wait(remaining)


def _load_acq_cfg() -> AcqCfg:
    """Load acquisition settings without failing when cameras.yaml is empty (fresh rack setup)."""
    try:
        return load_config().acq
    except Exception:
        return AcqCfg()


class CameraSession:
    """Coordinates discovery, safe IP assignment, matching grid streams, and calibration."""

    def __init__(
        self,
        *,
        mock: bool = False,
        targets: CalibrationTargets | None = None,
        system: SystemAdapter | None = None,
    ) -> None:
        self.mock = mock
        self.targets = targets or CalibrationTargets()
        self.system = system or SystemAdapter()
        self._lock = threading.RLock()
        self._mode: str = "idle"  # "idle" | "match" | "calibrate"
        self._cameras: dict[str, CameraRecord] = {}
        self._streams: dict[str, CameraStream] = {}
        self._mock_sources: dict[str, MockCameraSource] = {}
        self._active_calib_serial: str | None = None
        self._analyzer: CalibrationAnalyzer | None = None

    def check_service_conflict(self) -> str | None:
        if self.mock:
            return None
        if self.system.is_active("frameforge") == "active":
            return (
                "frameforge.service is currently active and holds exclusive access to the cameras. "
                "Stop it first with `ff stop` or `ff kill`, then re-run."
            )
        return None

    def discover(self, current_mapping: dict[str, str] | None = None) -> list[CameraRecord]:
        """Discover cameras (real or mock) and compute collision-free IPs."""
        with self._lock:
            if current_mapping is None:
                current_mapping = (
                    {} if self.mock else {c["id"]: str(c.get("serial", "")) for c in read_cameras()}
                )
            serial_to_id = {s: cid for cid, s in current_mapping.items()}

            if self.mock:
                raw_cams = [
                    (f"2475038{i + 1}", "Basler acA1300-75gm (mock)", "")
                    for i in range(6)
                ]
                subnet = "192.168.10"
            else:
                from pypylon import pylon

                subnet = _load_acq_cfg().gige_subnet
                raw_cams = []
                for dev in pylon.TlFactory.GetInstance().EnumerateDevices():
                    raw_cams.append((
                        dev.GetSerialNumber(),
                        dev.GetModelName(),
                        dev.GetIpAddress() if dev.IsIpAddressAvailable() else "",
                    ))

            serials = [s for s, _, _ in raw_cams]
            planned_ips = plan_camera_ips(serials, current_mapping, subnet=subnet)

            new_records: dict[str, CameraRecord] = {}
            for idx, (serial, model, ip) in enumerate(raw_cams):
                prev = self._cameras.get(serial)
                rec = CameraRecord(
                    serial=serial,
                    model=model,
                    ip=ip or planned_ips[serial],
                    cam_id=serial_to_id.get(serial),
                    assigned_ip=planned_ips[serial],
                    calibrated=prev.calibrated if prev else False,
                )
                new_records[serial] = rec
                if self.mock and serial not in self._mock_sources:
                    self._mock_sources[serial] = MockCameraSource(serial, idx)

            self._cameras = new_records
            return self.list_cameras()

    def list_cameras(self) -> list[CameraRecord]:
        with self._lock:
            return sorted(
                self._cameras.values(),
                key=lambda c: (c.cam_id or "~", c.serial),
            )

    def update_mapping(self, mapping: dict[str, str]) -> list[CameraRecord]:
        """Update in-memory cam_id assignments and recompute recording IPs."""
        with self._lock:
            serial_to_id = {s: cid for cid, s in mapping.items()}
            subnet = "192.168.10" if self.mock else _load_acq_cfg().gige_subnet
            planned_ips = plan_camera_ips(list(self._cameras.keys()), mapping, subnet=subnet)
            for serial, rec in self._cameras.items():
                rec.cam_id = serial_to_id.get(serial)
                rec.assigned_ip = planned_ips[serial]
            return self.list_cameras()

    def mark_calibrated(self, serial: str, calibrated: bool = True) -> None:
        with self._lock:
            if serial in self._cameras:
                self._cameras[serial].calibrated = calibrated

    def start_match_mode(self) -> None:
        """Stream all discovered cameras at grid resolution for 2x3 matching."""
        with self._lock:
            if self._mode == "match" and self._streams:
                return
            self._stop_all_streams()
            self._mode = "match"
            self._active_calib_serial = None
            for serial, rec in self._cameras.items():
                source = self._make_source(rec, fps=_MATCH_FPS)
                stream = CameraStream(
                    source,
                    target_fps=_MATCH_FPS,
                    max_width=_MATCH_MAX_WIDTH,
                    jpeg_quality=70,
                    analyzer=None,
                )
                try:
                    stream.start()
                    self._streams[serial] = stream
                except Exception as err:
                    logger.warning("failed to open camera %s in match mode: %s", serial, err)

    def start_calibrate_camera(self, serial: str) -> CameraRecord:
        """Switch to single-camera high-FPS calibration mode with live metrics."""
        with self._lock:
            if serial not in self._cameras:
                raise KeyError(f"unknown camera serial {serial!r}")
            if self._mode == "calibrate" and self._active_calib_serial == serial and serial in self._streams:
                return self._cameras[serial]

            self._stop_all_streams()
            self._mode = "calibrate"
            self._active_calib_serial = serial
            self._analyzer = CalibrationAnalyzer(self.targets)

            rec = self._cameras[serial]
            source = self._make_source(rec, fps=_CALIB_FPS)
            stream = CameraStream(
                source,
                target_fps=_CALIB_FPS,
                max_width=_CALIB_MAX_WIDTH,
                jpeg_quality=80,
                analyzer=self._analyzer,
            )
            stream.start()
            self._streams[serial] = stream
            return rec

    def get_stream(self, serial: str) -> CameraStream | None:
        with self._lock:
            return self._streams.get(serial)

    def active_calib_serial(self) -> str | None:
        with self._lock:
            return self._active_calib_serial

    def update_targets(self, **kwargs) -> dict:
        with self._lock:
            for key, value in kwargs.items():
                if hasattr(self.targets, key):
                    setattr(self.targets, key, value)
            if self._analyzer is not None:
                self._analyzer.update_targets(**kwargs)
            return self.targets.to_dict()

    def set_mock_lens(self, serial: str, **kwargs) -> dict:
        if not self.mock:
            raise RuntimeError("mock lens controls are only available in --mock mode")
        with self._lock:
            src = self._mock_sources.get(serial)
            if src is None:
                raise KeyError(f"unknown mock camera {serial!r}")
            return src.set_lens(**kwargs)

    def get_mock_lens(self, serial: str) -> dict | None:
        if not self.mock:
            return None
        with self._lock:
            src = self._mock_sources.get(serial)
            return src.get_lens() if src else None

    def close(self) -> None:
        with self._lock:
            self._stop_all_streams()
            self._mode = "idle"

    def _stop_all_streams(self) -> None:
        for stream in list(self._streams.values()):
            stream.stop()
        self._streams.clear()

    def _make_source(self, rec: CameraRecord, *, fps: float):
        if self.mock:
            return self._mock_sources[rec.serial]
        acq: AcqCfg = _load_acq_cfg()
        cam_cfg = CameraCfg(id=rec.cam_id or f"setup_{rec.serial}", options={"serial": rec.serial})
        return make_source(
            cam_cfg,
            acq,
            fps,
            ip_override=rec.assigned_ip,
            latest_only=True,
        )
