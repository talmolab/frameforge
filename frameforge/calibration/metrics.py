"""Calibration metrics: focus score, illumination percentiles, and ChArUco zoom/framing."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np


@dataclass
class CalibrationTargets:
    """Configurable pass/fail thresholds for lens calibration."""

    focus_min: float = 50.0
    focus_metric: str = "tenengrad"  # "tenengrad" | "esf" | "laplacian"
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
    focus_metric: str = "tenengrad"
    edge_width_px: float | None = None
    focus_roi: str = "center"
    p5: float = 0.0
    p50: float = 0.0
    p95: float = 0.0
    exposure_ok: bool = False
    exposure_flags: list[str] = field(default_factory=list)
    board: BoardMeasurement = field(default_factory=BoardMeasurement)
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


def compute_esf_edge_width(
    gray: np.ndarray,
    corners: np.ndarray | None,
    ids: np.ndarray | None,
    cols: int,
) -> float | None:
    """Measure median 10%-90% edge-spread rise width (px) across ChArUco square edges."""
    if corners is None or ids is None or len(corners) < 4:
        return None
    inner_cols = cols - 1
    pts_by_id = {int(i): p.reshape(2) for i, p in zip(ids.ravel(), corners)}
    mids: list[np.ndarray] = []
    normals: list[np.ndarray] = []
    for cid, p0 in pts_by_id.items():
        _, c = divmod(cid, inner_cols)
        for nid in (cid + 1 if c + 1 < inner_cols else -1, cid + inner_cols):
            if nid in pts_by_id:
                p1 = pts_by_id[nid]
                d = p1 - p0
                length = float(np.hypot(d[0], d[1]))
                if length < 10.0:
                    continue
                mids.append(0.5 * (p0 + p1))
                normals.append(np.array([-d[1] / length, d[0] / length], dtype=np.float32))
    if not mids:
        return None

    mids_arr = np.asarray(mids, dtype=np.float32)
    normals_arr = np.asarray(normals, dtype=np.float32)
    step = 0.25
    t_vals = np.linspace(-8.0, 8.0, 65, dtype=np.float32)
    coords = mids_arr[:, None, :] + normals_arr[:, None, :] * t_vals[None, :, None]
    samples = cv2.remap(
        gray.astype(np.float32),
        coords[:, :, 0],
        coords[:, :, 1],
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )

    widths: list[float] = []
    for prof in samples:
        left = float(np.mean(prof[:6]))
        right = float(np.mean(prof[-6:]))
        diff = right - left
        if abs(diff) < 15.0:
            continue
        if diff < 0:
            prof = prof[::-1]
            left, right = right, left
            diff = -diff
        u = (prof - left) / diff
        i10 = np.where(u >= 0.10)[0]
        i90 = np.where(u >= 0.90)[0]
        if len(i10) == 0 or len(i90) == 0:
            continue
        idx10, idx90 = int(i10[0]), int(i90[0])
        if idx10 == 0 or idx90 == 0 or idx90 < idx10:
            continue
        t10 = t_vals[idx10 - 1] + (0.10 - u[idx10 - 1]) / max(1e-6, u[idx10] - u[idx10 - 1]) * step
        t90 = t_vals[idx90 - 1] + (0.90 - u[idx90 - 1]) / max(1e-6, u[idx90] - u[idx90 - 1]) * step
        w = float(t90 - t10)
        if 0.15 <= w <= 15.0:
            widths.append(w)
    if len(widths) < 3:
        return None
    return round(float(np.median(widths)), 2)


def compute_norm_tenengrad(gray: np.ndarray, bbox: list[float] | None) -> tuple[float, str]:
    """Contrast-normalized Sobel gradient sharpness (0-100) on board ROI or center crop.

    Dividing Sobel gradient magnitude by the local dynamic range (p95 - p5) makes focus
    invariant to iris/brightness changes, and taking the 98.5th percentile avoids
    dilution as the board changes size with zoom.
    """
    h, w = gray.shape[:2]
    if bbox is not None:
        x, y, bw, bh = bbox
        x0 = max(0, int(x) - 8)
        y0 = max(0, int(y) - 8)
        x1 = min(w, int(x + bw) + 8)
        y1 = min(h, int(y + bh) + 8)
        roi = gray[y0:y1, x0:x1]
        source = "board"
    else:
        roi = gray[h // 5: 4 * h // 5, w // 5: 4 * w // 5]
        source = "center"
    if roi.size < 64:
        roi = gray
        source = "center"
    p5, p95 = np.percentile(roi, [5, 95])
    contrast = max(float(p95 - p5), 20.0)
    gx = cv2.Sobel(roi, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(roi, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.hypot(gx, gy) / (4.0 * contrast)
    return float(np.percentile(mag, 98.5) * 100.0), source


def _measure_charuco_raw(
    detector: cv2.aruco.CharucoDetector,
    gray: np.ndarray,
    targets: CalibrationTargets,
) -> tuple[BoardMeasurement, np.ndarray | None, np.ndarray | None]:
    """Detect the ChArUco board and return measurement plus raw corners/ids."""
    height, width = gray.shape[:2]
    charuco_corners, charuco_ids, _, _ = detector.detectBoard(gray)
    if charuco_corners is None or len(charuco_corners) == 0:
        return BoardMeasurement(detected=False, corners=0, zoom_status="not_found"), None, None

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

    board = BoardMeasurement(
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
    return board, charuco_corners, charuco_ids


def measure_charuco(
    detector: cv2.aruco.CharucoDetector,
    gray: np.ndarray,
    targets: CalibrationTargets,
) -> BoardMeasurement:
    """Detect the ChArUco board and evaluate apparent size against zoom targets."""
    board, _, _ = _measure_charuco_raw(detector, gray, targets)
    return board


class CalibrationAnalyzer:
    """Stateful per-camera analyzer computing focus, exposure, and ChArUco metrics."""

    def __init__(self, targets: CalibrationTargets | None = None) -> None:
        self.targets = targets or CalibrationTargets()
        self._detector = build_charuco_detector(self.targets)
        self._last_board = BoardMeasurement()
        self._last_edge_width_px: float | None = None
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

        if detect_board:
            board, corners, ids = _measure_charuco_raw(self._detector, gray, self.targets)
            self._last_board = board
            self._last_edge_width_px = compute_esf_edge_width(
                gray, corners, ids, self.targets.charuco_cols
            )

        board_bbox = self._last_board.bbox if self._last_board.detected else None
        metric_mode = self.targets.focus_metric
        if metric_mode == "laplacian":
            focus = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            focus_roi = "full"
        elif metric_mode == "esf":
            # Higher = sharper: 100 / edge_width_px (2.0 px -> 50, 2.5 px -> 40, 1.0 px -> 100)
            if self._last_edge_width_px is not None and self._last_edge_width_px > 0:
                focus = 100.0 / max(self._last_edge_width_px, 0.5)
                focus_roi = "board"
            else:
                focus = 0.0
                focus_roi = "no board"
        else:
            focus, focus_roi = compute_norm_tenengrad(gray, board_bbox)
            metric_mode = "tenengrad"

        prc5, prc50, prc95 = [float(x) for x in np.percentile(gray, [5, 50, 95])]

        exp_flags: list[str] = []
        if prc5 < self.targets.p5_min:
            exp_flags.append("dark")
        if prc95 > self.targets.p95_max:
            exp_flags.append("clip")
        if not (self.targets.p50_min <= prc50 <= self.targets.p50_max):
            exp_flags.append("mid")

        return FrameMetrics(
            ts=round(now, 3),
            frame_width=width,
            frame_height=height,
            focus=round(focus, 2),
            focus_ok=focus >= self.targets.focus_min,
            focus_metric=metric_mode,
            edge_width_px=self._last_edge_width_px,
            focus_roi=focus_roi,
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
