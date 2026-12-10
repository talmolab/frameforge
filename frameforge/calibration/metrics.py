"""Calibration metrics: focus score, illumination percentiles, and ChArUco zoom/framing."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np


@dataclass
class CalibrationTargets:
    """Configurable pass/fail thresholds for lens calibration."""

    focus_min: float = 100.0
    p5_min: float = 5.0
    p50_min: float = 90.0
    p50_max: float = 160.0
    p95_max: float = 250.0
    charuco_cols: int = 6
    charuco_rows: int = 12
    charuco_square_mm: float = 24.0
    charuco_marker_mm: float = 18.75
    charuco_target_corners: int = 55
    # Objective zoom target: expected ChArUco board width as fraction of frame width
    target_width_frac: float = 0.42
    target_width_tol_frac: float = 0.04

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoardMeasurement:
    """Detected ChArUco board geometry and objective zoom/framing status."""

    detected: bool = False
    corners: int = 0
    corners_ok: bool = False
    bbox: list[float] | None = None  # [x, y, w, h] in pixels
    width_px: float | None = None
    height_px: float | None = None
    width_frac: float | None = None
    center_dx_px: float | None = None
    center_dy_px: float | None = None
    zoom_status: str = "not_found"  # "ok" | "zoom_in" | "zoom_out" | "not_found"
    corner_points: list[list[float]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class FrameMetrics:
    """Per-frame calibration telemetry pushed to the web UI."""

    ts: float
    frame_width: int
    frame_height: int
    focus: float
    focus_ok: bool
    p5: float
    p50: float
    p95: float
    exposure_ok: bool
    exposure_flags: list[str]
    board: BoardMeasurement
    fps: float = 0.0

    def to_dict(self) -> dict:
        data = asdict(self)
        data["board"] = self.board.to_dict()
        return data


def build_charuco_detector(targets: CalibrationTargets) -> cv2.aruco.CharucoDetector:
    """Build the OpenCV ChArUco detector matching the standard lab board."""
    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
    board = cv2.aruco.CharucoBoard(
        [targets.charuco_cols, targets.charuco_rows],
        targets.charuco_square_mm,
        targets.charuco_marker_mm,
        aruco_dict,
    )
    params = cv2.aruco.DetectorParameters()
    params.adaptiveThreshWinSizeMin = 5
    params.adaptiveThreshWinSizeMax = 23
    params.adaptiveThreshWinSizeStep = 10
    params.adaptiveThreshConstant = 7
    params.minMarkerPerimeterRate = 0.03
    params.maxMarkerPerimeterRate = 4.0
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    params.minOtsuStdDev = 5.0
    return cv2.aruco.CharucoDetector(board, detectorParams=params)


def measure_charuco(
    detector: cv2.aruco.CharucoDetector,
    gray: np.ndarray,
    targets: CalibrationTargets,
) -> BoardMeasurement:
    """Detect the ChArUco board and evaluate apparent size against zoom targets."""
    height, width = gray.shape[:2]
    charuco_corners, _, _, _ = detector.detectBoard(gray)
    if charuco_corners is None or len(charuco_corners) == 0:
        return BoardMeasurement(detected=False, corners=0, zoom_status="not_found")

    pts = charuco_corners.reshape(-1, 2)
    num_corners = int(len(pts))
    min_xy = pts.min(axis=0)
    max_xy = pts.max(axis=0)
    bx, by = float(min_xy[0]), float(min_xy[1])
    bw = float(max_xy[0] - min_xy[0])
    bh = float(max_xy[1] - min_xy[1])

    # Use the longer axis so rotated boards (landscape vs portrait) still compare cleanly
    major_px = max(bw, bh)
    width_frac = major_px / float(width) if width > 0 else 0.0

    cx = bx + bw / 2.0
    cy = by + bh / 2.0
    dx = cx - (width / 2.0)
    dy = cy - (height / 2.0)

    low = targets.target_width_frac - targets.target_width_tol_frac
    high = targets.target_width_frac + targets.target_width_tol_frac
    if width_frac < low:
        zoom_status = "zoom_in"
    elif width_frac > high:
        zoom_status = "zoom_out"
    else:
        zoom_status = "ok"

    return BoardMeasurement(
        detected=True,
        corners=num_corners,
        corners_ok=num_corners >= targets.charuco_target_corners,
        bbox=[round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
        width_px=round(major_px, 1),
        height_px=round(min(bw, bh), 1),
        width_frac=round(width_frac, 4),
        center_dx_px=round(dx, 1),
        center_dy_px=round(dy, 1),
        zoom_status=zoom_status,
        corner_points=[[round(float(p[0]), 1), round(float(p[1]), 1)] for p in pts],
    )


class CalibrationAnalyzer:
    """Stateful per-camera analyzer computing focus, exposure, and ChArUco metrics."""

    def __init__(self, targets: CalibrationTargets | None = None) -> None:
        self.targets = targets or CalibrationTargets()
        self._detector = build_charuco_detector(self.targets)
        self._last_board = BoardMeasurement()
        self._last_ts: float | None = None
        self._fps_ema: float = 0.0

    def update_targets(self, **kwargs) -> CalibrationTargets:
        rebuild = False
        for key, value in kwargs.items():
            if hasattr(self.targets, key):
                if key in ("charuco_cols", "charuco_rows", "charuco_square_mm", "charuco_marker_mm"):
                    rebuild = True
                setattr(self.targets, key, value)
        if rebuild:
            self._detector = build_charuco_detector(self.targets)
        return self.targets

    def analyze(self, frame: np.ndarray, *, detect_board: bool = True) -> FrameMetrics:
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        height, width = gray.shape[:2]

        now = time.time()
        if self._last_ts is not None and now > self._last_ts:
            inst_fps = 1.0 / (now - self._last_ts)
            self._fps_ema = inst_fps if self._fps_ema == 0.0 else 0.8 * self._fps_ema + 0.2 * inst_fps
        self._last_ts = now

        focus = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        prc5, prc50, prc95 = [float(x) for x in np.percentile(gray, [5, 50, 95])]

        exp_flags: list[str] = []
        if prc5 < self.targets.p5_min:
            exp_flags.append("dark")
        if prc95 > self.targets.p95_max:
            exp_flags.append("clip")
        if not (self.targets.p50_min <= prc50 <= self.targets.p50_max):
            exp_flags.append("mid")

        if detect_board:
            self._last_board = measure_charuco(self._detector, gray, self.targets)

        return FrameMetrics(
            ts=round(now, 3),
            frame_width=width,
            frame_height=height,
            focus=round(focus, 2),
            focus_ok=focus >= self.targets.focus_min,
            p5=round(prc5, 1),
            p50=round(prc50, 1),
            p95=round(prc95, 1),
            exposure_ok=len(exp_flags) == 0,
            exposure_flags=exp_flags,
            board=self._last_board,
            fps=round(self._fps_ema, 1),
        )


def encode_jpeg(frame: np.ndarray, *, quality: int = 75, max_width: int | None = None) -> bytes:
    """Fast JPEG encoding for low-latency MJPEG streaming."""
    img = frame
    if max_width is not None and img.shape[1] > max_width:
        scale = max_width / float(img.shape[1])
        new_h = max(1, int(img.shape[0] * scale))
        img = cv2.resize(img, (max_width, new_h), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("failed to encode JPEG frame")
    return buf.tobytes()
