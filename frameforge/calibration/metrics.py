"""Calibration metrics: focus score, illumination percentiles, and ChArUco zoom/framing."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np

QR_PREFIX = "FF|"

_CODE128_PATTERNS = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312",
    "132212", "221213", "221312", "231212", "112232", "122132", "122231", "113222",
    "123122", "123221", "223211", "221132", "221231", "213212", "223112", "312131",
    "311222", "321122", "321221", "312212", "322112", "322211", "212123", "212321",
    "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121",
    "313121", "211331", "231131", "213113", "231311", "213131", "311123", "311321",
    "331121", "312113", "312311", "332111", "314111", "221411", "431111", "111224",
    "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112",
    "421211", "212141", "214121", "412121", "111143", "111341", "131141", "114113",
    "114311", "411113", "411311", "113141", "114131", "311141", "411131", "211412",
    "211214", "211232", "2331112",
)


def _build_code128_templates(samples_per_mod: int = 4) -> tuple[np.ndarray, np.ndarray]:
    """Precompute zero-mean unit-norm 1D templates for symbols 0..105 and Stop (106)."""
    def to_vec(pat: str) -> np.ndarray:
        vals: list[float] = []
        for idx, ch in enumerate(pat):
            val = -1.0 if idx % 2 == 0 else 1.0  # black bar = -1, white space = +1
            vals.extend([val] * (int(ch) * samples_per_mod))
        arr = np.asarray(vals, dtype=np.float32)
        arr -= arr.mean()
        norm = float(np.linalg.norm(arr))
        return arr / norm if norm > 0 else arr

    syms = np.stack([to_vec(p) for p in _CODE128_PATTERNS[:106]], axis=0)
    stop = to_vec(_CODE128_PATTERNS[106])
    return syms, stop


_CODE128_SYMS, _CODE128_STOP = _build_code128_templates(4)


def _decode_code128_profile(profile: np.ndarray) -> str | None:
    """Decode a 1D luminance profile (left-to-right) as a Code 128B string via correlation."""
    p = profile.astype(np.float32)
    lo, hi = float(np.percentile(p, 5)), float(np.percentile(p, 95))
    if hi - lo < 25.0:
        return None
    # 1D unsharp mask to recover blurred bar edges
    smooth = cv2.GaussianBlur(p.reshape(1, -1), (0, 0), 2.0).ravel()
    sharp = np.clip(1.9 * p - 0.9 * smooth, 0.0, 255.0)
    thresh = (lo + hi) * 0.5
    dark = np.flatnonzero(sharp < thresh)
    if dark.size < 40:
        return None
    x0, x1 = int(dark[0]), int(dark[-1]) + 1
    span = x1 - x0
    if span < 60:
        return None
    seg = sharp[x0:x1]

    # Candidate payload lengths (e.g. FF|rig|cam is typically 7..36 chars)
    spm = 4
    sym_len = 11 * spm
    stop_len = 13 * spm
    for n_chars in range(5, 38):
        total_mod = 11 * (n_chars + 2) + 13
        if span < total_mod * 0.9:
            continue
        resampled = cv2.resize(
            seg.reshape(1, -1), (total_mod * spm, 1), interpolation=cv2.INTER_LINEAR
        ).ravel()

        # Quick check on Start B (104) and Stop (106)
        start_chunk = resampled[:sym_len]
        start_chunk = start_chunk - start_chunk.mean()
        sn = float(np.linalg.norm(start_chunk))
        if sn == 0.0 or float(np.dot(start_chunk / sn, _CODE128_SYMS[104])) < 0.65:
            continue

        stop_chunk = resampled[-stop_len:]
        stop_chunk = stop_chunk - stop_chunk.mean()
        en = float(np.linalg.norm(stop_chunk))
        if en == 0.0 or float(np.dot(stop_chunk / en, _CODE128_STOP)) < 0.65:
            continue

        # Decode all data symbols + checksum
        codes: list[int] = []
        for idx in range(1, n_chars + 2):
            chunk = resampled[idx * sym_len:(idx + 1) * sym_len]
            chunk = chunk - chunk.mean()
            cn = float(np.linalg.norm(chunk))
            if cn == 0.0:
                codes = []
                break
            scores = _CODE128_SYMS @ (chunk / cn)
            codes.append(int(np.argmax(scores)))
        if len(codes) != n_chars + 1:
            continue

        data_codes, expected_chk = codes[:-1], codes[-1]
        if any(c >= 95 for c in data_codes):
            continue
        chk = (104 + sum((i + 1) * c for i, c in enumerate(data_codes))) % 103
        if chk == expected_chk:
            return "".join(chr(c + 32) for c in data_codes)
    return None


def decode_board_code128(gray: np.ndarray) -> dict[str, str] | None:
    """Scan horizontal bands (normal & 180-deg rotated) for a blur-tolerant Code 128B board ID."""
    h, _ = gray.shape[:2]
    band_h = max(12, h // 24)
    # Prioritize bottom & top bands where the barcode lives on the calibration sheet
    y_starts = [
        int(h * 0.80), int(h * 0.85), int(h * 0.75),
        int(h * 0.10), int(h * 0.15), int(h * 0.50),
    ]
    for y0 in y_starts:
        y1 = min(h, y0 + band_h)
        if y1 - y0 < 6:
            continue
        profile = gray[y0:y1, :].mean(axis=0)
        for cand in (profile, profile[::-1]):
            text = _decode_code128_profile(cand)
            if text:
                parsed = parse_qr_payload(text)
                if parsed is not None:
                    return parsed
    return None


def parse_qr_payload(text: str) -> dict[str, str] | None:
    """Parse ``FF|<rig>|<cam>`` payload into ``{rig, cam_id, raw}``."""
    raw = (text or "").strip()
    if not raw.startswith(QR_PREFIX):
        return None
    parts = raw[len(QR_PREFIX):].split("|")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return {"rig": parts[0], "cam_id": parts[1], "raw": raw}


@dataclass
class CalibrationTargets:
    """Configurable pass/fail thresholds for lens calibration."""

    focus_min: float = 50.0
    focus_metric: str = "tenengrad"  # "tenengrad" | "esf" | "laplacian"
    p5_min: float = 5.0
    p50_min: float = 90.0
    p50_max: float = 160.0
    p95_max: float = 250.0
    charuco_cols: int = 7
    charuco_rows: int = 9
    charuco_square_mm: float = 18.0
    charuco_marker_mm: float = 13.5
    charuco_target_corners: int = 48
    id_mode: str = "auto"  # "auto" | "code128" | "aruco" | "qr" | "both"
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
    qr: dict[str, str] | None = None
    id_detected_mode: str = "none"  # "none" | "code128" | "aruco" | "qr" | "both"
    aruco_markers: int = 0
    per_decoder: dict[str, dict[str, str] | None] = field(default_factory=dict)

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


def _gf32_mul(a: int, b: int) -> int:
    """GF(2^5) multiplication with primitive polynomial x^5 + x^2 + 1 (0x25)."""
    res = 0
    for _ in range(5):
        if b & 1:
            res ^= a
        a <<= 1
        if a & 32:
            a ^= 0x25
        b >>= 1
    return res


def _gf32_inv(a: int) -> int:
    """Multiplicative inverse in GF(32) via Fermat's Little Theorem (a^30)."""
    if a == 0:
        raise ValueError("zero has no inverse in GF(32)")
    res = 1
    base = a
    exp = 30
    while exp:
        if exp & 1:
            res = _gf32_mul(res, base)
        base = _gf32_mul(base, base)
        exp >>= 1
    return res


def encode_gf32_aruco_ids(rig_num: int, cam_num: int, num_markers: int = 31) -> list[int]:
    """Generate 31 unique DICT_4X4_1000 IDs (0..991) using a 2-of-31 GF(32) RS line.

    Supports 64 rigs (0..63) x 16 cameras (1..16) = 1,024 unique boards.
    Any 2 detected markers out of 31 uniquely recover (rig_num, cam_num).
    """
    board_id = (rig_num % 64) * 16 + (max(1, min(16, cam_num)) - 1)
    a = (board_id >> 5) & 31
    b = board_id & 31
    return [s * 32 + (_gf32_mul(a, s) ^ b) for s in range(num_markers)]


def decode_gf32_aruco_ids(marker_ids: list[int] | set[int]) -> dict[str, str] | None:
    """Recover (rig, cam) from ANY 2+ detected DICT_4X4_1000 marker IDs via GF(32) voting."""
    pts = [(m // 32, m % 32) for m in set(marker_ids) if 0 <= m < 992]
    if len(pts) < 2:
        return None

    votes: dict[int, int] = {}
    for i in range(len(pts)):
        s1, y1 = pts[i]
        for j in range(i + 1, len(pts)):
            s2, y2 = pts[j]
            if s1 == s2:
                continue
            a = _gf32_mul(y1 ^ y2, _gf32_inv(s1 ^ s2))
            b = y1 ^ _gf32_mul(a, s1)
            board_id = (a << 5) | b
            votes[board_id] = votes.get(board_id, 0) + 1

    if not votes:
        return None
    best_id, best_count = max(votes.items(), key=lambda kv: kv[1])
    # If 3+ markers were found, require at least 2 agreeing pairs (3+ collinear markers)
    if len(pts) >= 3 and best_count < 2:
        return None

    rig_num = best_id // 16
    cam_num = (best_id % 16) + 1
    rig_str = f"rig{rig_num:02d}"
    cam_str = f"cam_{cam_num:02d}"
    return {"rig": rig_str, "cam_id": cam_str, "raw": f"ARUCO|{rig_str}|{cam_str}"}


def decode_embedded_aruco_id(gray: np.ndarray) -> dict[str, str] | None:
    """Decode rig/cam from 2-of-31 GF(32) Reed-Solomon ArUco markers on a ChArUco board."""
    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
    params = cv2.aruco.DetectorParameters()
    params.adaptiveThreshWinSizeMin = 5
    params.adaptiveThreshWinSizeMax = 35
    params.adaptiveThreshWinSizeStep = 10
    detector = cv2.aruco.ArucoDetector(aruco_dict, params)

    found: set[int] = set()
    blurred = cv2.GaussianBlur(gray, (0, 0), 3.0)
    sharp = cv2.addWeighted(gray, 2.2, blurred, -1.2, 0)
    for img in (gray, sharp):
        _, ids, _ = detector.detectMarkers(img)
        if ids is not None and len(ids) > 0:
            found.update(int(i) for i in ids.flatten())
            decoded = decode_gf32_aruco_ids(found)
            if decoded is not None:
                return decoded
    return None


def _decode_qr_only(
    gray: np.ndarray,
    qr_detector: cv2.QRCodeDetector | None = None,
) -> dict[str, str] | None:
    detector = qr_detector or cv2.QRCodeDetector()
    blurred = cv2.GaussianBlur(gray, (0, 0), 2.5)
    sharp = cv2.addWeighted(gray, 1.9, blurred, -0.9, 0)
    _, otsu = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for img in (gray, sharp, otsu):
        try:
            text, _, _ = detector.detectAndDecode(img)
        except cv2.error:
            continue
        if text:
            parsed = parse_qr_payload(text)
            if parsed is not None:
                return parsed
    return None


def _decode_code128_any(gray: np.ndarray) -> dict[str, str] | None:
    res = decode_board_code128(gray)
    if res is not None:
        return res
    return decode_board_code128(cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE))


def decode_board_qr(
    gray: np.ndarray,
    qr_detector: cv2.QRCodeDetector | None = None,
) -> dict[str, str] | None:
    """Decode the board's rig/cam ID from Embedded ArUco IDs, Code 128B, or QR code."""
    aruco_id = decode_embedded_aruco_id(gray)
    if aruco_id is not None:
        return aruco_id

    c128 = _decode_code128_any(gray)
    if c128 is not None:
        return c128

    return _decode_qr_only(gray, qr_detector)


def _measure_charuco_raw(
    detector: cv2.aruco.CharucoDetector,
    gray: np.ndarray,
    targets: CalibrationTargets,
    qr_detector: cv2.QRCodeDetector | None = None,
) -> tuple[BoardMeasurement, np.ndarray | None, np.ndarray | None]:
    """Detect the ChArUco board, active ID mode(s), and return measurement plus raw corners/ids."""
    height, width = gray.shape[:2]
    mode = targets.id_mode

    # Detect DICT_4X4_1000 markers once (shared for GF(32) RS decoding & marker count)
    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
    aruco_params = cv2.aruco.DetectorParameters()
    aruco_params.adaptiveThreshWinSizeMin = 5
    aruco_params.adaptiveThreshWinSizeMax = 35
    aruco_params.adaptiveThreshWinSizeStep = 10
    aruco_det = cv2.aruco.ArucoDetector(aruco_dict, aruco_params)
    found_ids: set[int] = set()
    blurred = cv2.GaussianBlur(gray, (0, 0), 3.0)
    sharp = cv2.addWeighted(gray, 2.2, blurred, -1.2, 0)
    for img in (gray, sharp):
        _, ids, _ = aruco_det.detectMarkers(img)
        if ids is not None and len(ids) > 0:
            found_ids.update(int(i) for i in ids.flatten())
            if len(found_ids) >= 6:
                break

    res_aruco = decode_gf32_aruco_ids(found_ids) if mode in ("auto", "aruco") else None
    res_c128 = _decode_code128_any(gray) if mode in ("auto", "code128", "both") else None
    res_qr = _decode_qr_only(gray, qr_detector) if mode in ("auto", "qr", "both") else None

    detected_mode = "none"
    qr_info = None
    if mode == "both":
        if res_c128 and res_qr:
            detected_mode, qr_info = "both", res_c128
        elif res_c128:
            detected_mode, qr_info = "code128", res_c128
        elif res_qr:
            detected_mode, qr_info = "qr", res_qr
    elif mode == "aruco" and res_aruco:
        detected_mode, qr_info = "aruco", res_aruco
    elif mode == "code128" and res_c128:
        detected_mode, qr_info = "code128", res_c128
    elif mode == "qr" and res_qr:
        detected_mode, qr_info = "qr", res_qr
    elif mode == "auto":
        if res_c128 and res_qr:
            detected_mode, qr_info = "both", res_c128
        elif res_aruco:
            detected_mode, qr_info = "aruco", res_aruco
        elif res_c128:
            detected_mode, qr_info = "code128", res_c128
        elif res_qr:
            detected_mode, qr_info = "qr", res_qr

    per_decoder = {"code128": res_c128, "aruco": res_aruco, "qr": res_qr}

    # If a 2-of-31 GF(32) RS board was decoded, match its custom marker IDs for all 48 corners
    active_detector = detector
    if res_aruco is not None:
        rig_num = int(res_aruco["rig"].replace("rig", ""))
        cam_num = int(res_aruco["cam_id"].replace("cam_", ""))
        num_markers = (targets.charuco_cols * targets.charuco_rows) // 2
        rs_ids = np.array(encode_gf32_aruco_ids(rig_num, cam_num, num_markers), dtype=np.int32)
        rs_board = cv2.aruco.CharucoBoard(
            [targets.charuco_cols, targets.charuco_rows],
            20.0,
            15.0,
            aruco_dict,
            rs_ids,
        )
        active_detector = cv2.aruco.CharucoDetector(rs_board, detectorParams=aruco_params)

    charuco_corners, charuco_ids, _, _ = active_detector.detectBoard(gray)
    if charuco_corners is None or len(charuco_corners) == 0:
        return (
            BoardMeasurement(
                detected=False,
                corners=0,
                zoom_status="not_found",
                qr=qr_info,
                id_detected_mode=detected_mode,
                aruco_markers=len(found_ids),
                per_decoder=per_decoder,
            ),
            None,
            None,
        )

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
        qr=qr_info,
        id_detected_mode=detected_mode,
        aruco_markers=len(found_ids),
        per_decoder=per_decoder,
    )
    return board, charuco_corners, charuco_ids


def measure_charuco(
    detector: cv2.aruco.CharucoDetector,
    gray: np.ndarray,
    targets: CalibrationTargets,
    qr_detector: cv2.QRCodeDetector | None = None,
) -> BoardMeasurement:
    """Detect the ChArUco board and evaluate apparent size against zoom targets."""
    board, _, _ = _measure_charuco_raw(detector, gray, targets, qr_detector)
    return board


class CalibrationAnalyzer:
    """Stateful per-camera analyzer computing focus, exposure, and ChArUco metrics."""

    def __init__(self, targets: CalibrationTargets | None = None) -> None:
        self.targets = targets or CalibrationTargets()
        self._detector = build_charuco_detector(self.targets)
        self._qr_detector = cv2.QRCodeDetector()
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
            board, corners, ids = _measure_charuco_raw(
                self._detector, gray, self.targets, self._qr_detector
            )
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
