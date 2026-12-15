"""Standalone local web server for real-life field testing all 4 ChArUco ID options.

Run:
    .venv/bin/python tools/board_tester.py [--port 8083]

Supports live browser webcam frames (converted to B/W) or uploaded IR camera photos,
and reports which configuration decoded, payload (rig/cam), focus score, marker count,
and ChArUco corners.
"""

from __future__ import annotations

import argparse
import base64
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import cv2
import numpy as np

from frameforge.calibration.metrics import (
    decode_board_code128,
    decode_gf32_aruco_ids,
    encode_gf32_aruco_ids,
    parse_qr_payload,
)

TOOLS_DIR = Path(__file__).resolve().parent
HTML_PATH = TOOLS_DIR / "board_tester.html"
TEST_PACK_PDF = Path(
    "/Users/than/.gemini/antigravity/brain/275d9f6c-6a11-4ebf-af46-7539e87e326b/scratch/charuco_4_options_test_pack.pdf"
)

_ARUCO_DICT = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
_ARUCO_PARAMS = cv2.aruco.DetectorParameters()
_ARUCO_PARAMS.adaptiveThreshWinSizeMin = 5
_ARUCO_PARAMS.adaptiveThreshWinSizeMax = 35
_ARUCO_PARAMS.adaptiveThreshWinSizeStep = 10
_ARUCO_DETECTOR = cv2.aruco.ArucoDetector(_ARUCO_DICT, _ARUCO_PARAMS)

_STD_BOARD = cv2.aruco.CharucoBoard((7, 9), 18.0, 13.5, _ARUCO_DICT)
_STD_CHARUCO = cv2.aruco.CharucoDetector(_STD_BOARD, detectorParams=_ARUCO_PARAMS)
_QR_DETECTOR = cv2.QRCodeDetector()


def _decode_qr_only(gray: np.ndarray) -> dict[str, str] | None:
    blurred = cv2.GaussianBlur(gray, (0, 0), 2.5)
    sharp = cv2.addWeighted(gray, 1.9, blurred, -0.9, 0)
    _, otsu = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for img in (gray, sharp, otsu):
        try:
            text, _, _ = _QR_DETECTOR.detectAndDecode(img)
        except cv2.error:
            continue
        if text:
            parsed = parse_qr_payload(text)
            if parsed is not None:
                return parsed
    return None


def _decode_code128_any_orientation(gray: np.ndarray) -> dict[str, str] | None:
    res = decode_board_code128(gray)
    if res is not None:
        return res
    rot = cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE)
    return decode_board_code128(rot)


def analyze_frame(gray: np.ndarray, mode: str = "auto") -> dict:
    t0 = time.perf_counter()
    focus = float(cv2.Laplacian(gray, cv2.CV_64F).var())

    # Always detect ArUco markers once (fast, shared for GF(32) RS + marker count)
    blurred = cv2.GaussianBlur(gray, (0, 0), 3.0)
    sharp = cv2.addWeighted(gray, 2.2, blurred, -1.2, 0)
    found_ids: set[int] = set()
    for img in (gray, sharp):
        _, ids, _ = _ARUCO_DETECTOR.detectMarkers(img)
        if ids is not None and len(ids) > 0:
            found_ids.update(int(i) for i in ids.flatten())
            if len(found_ids) >= 6:
                break

    run_aruco = mode in ("auto", "aruco")
    run_c128 = mode in ("auto", "code128", "both")
    run_qr = mode in ("auto", "qr", "both")

    res_aruco = decode_gf32_aruco_ids(found_ids) if run_aruco else None
    res_c128 = _decode_code128_any_orientation(gray) if run_c128 else None
    res_qr = _decode_qr_only(gray) if run_qr else None

    # Determine ChArUco corners using either the decoded GF(32) board or the standard 0..30 board
    charuco_corners = 0
    if res_aruco is not None:
        rig_num = int(res_aruco["rig"].replace("rig", ""))
        cam_num = int(res_aruco["cam_id"].replace("cam_", ""))
        rs_ids = np.array(encode_gf32_aruco_ids(rig_num, cam_num, 31), dtype=np.int32)
        rs_board = cv2.aruco.CharucoBoard((7, 9), 20.0, 15.0, _ARUCO_DICT, rs_ids)
        rs_det = cv2.aruco.CharucoDetector(rs_board, detectorParams=_ARUCO_PARAMS)
        corners, _, _, _ = rs_det.detectBoard(gray)
        if corners is not None:
            charuco_corners = int(len(corners))
    else:
        corners, _, _, _ = _STD_CHARUCO.detectBoard(gray)
        if corners is not None:
            charuco_corners = int(len(corners))

    # Pick active detected mode & payload
    detected_mode = "none"
    payload = None
    if mode == "both":
        if res_c128 and res_qr:
            detected_mode = "both"
            payload = res_c128
        elif res_c128:
            detected_mode = "code128"
            payload = res_c128
        elif res_qr:
            detected_mode = "qr"
            payload = res_qr
    elif mode == "aruco" and res_aruco:
        detected_mode = "aruco"
        payload = res_aruco
    elif mode == "code128" and res_c128:
        detected_mode = "code128"
        payload = res_c128
    elif mode == "qr" and res_qr:
        detected_mode = "qr"
        payload = res_qr
    elif mode == "auto":
        if res_c128 and res_qr:
            detected_mode = "both"
            payload = res_c128
        elif res_aruco:
            detected_mode = "aruco"
            payload = res_aruco
        elif res_c128:
            detected_mode = "code128"
            payload = res_c128
        elif res_qr:
            detected_mode = "qr"
            payload = res_qr

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "requested_mode": mode,
        "detected_mode": detected_mode,
        "payload": payload,
        "focus": round(focus, 1),
        "aruco_markers": len(found_ids),
        "charuco_corners": charuco_corners,
        "per_decoder": {
            "code128": res_c128,
            "aruco": res_aruco,
            "qr": res_qr,
        },
        "latency_ms": round(elapsed_ms, 1),
        "width": int(gray.shape[1]),
        "height": int(gray.shape[0]),
    }


class TesterHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            data = HTML_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/download/test-pack.pdf" and TEST_PACK_PDF.is_file():
            data = TEST_PACK_PDF.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="charuco_4_options_test_pack.pdf"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/detect":
            return self._json(404, {"error": "not found"})

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw)
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})

        img_b64 = str(body.get("image", ""))
        if "," in img_b64:
            img_b64 = img_b64.split(",", 1)[1]
        if not img_b64:
            return self._json(400, {"error": "missing image"})

        buf = np.frombuffer(base64.b64decode(img_b64), dtype=np.uint8)
        gray = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            return self._json(400, {"error": "failed to decode image"})

        extra_blur = float(body.get("extra_blur", 0.0) or 0.0)
        if extra_blur > 0.2:
            k = int(extra_blur * 2) * 2 + 1
            gray = cv2.GaussianBlur(gray, (k, k), extra_blur)

        mode = str(body.get("mode", "auto"))
        if mode not in ("auto", "code128", "aruco", "qr", "both"):
            mode = "auto"

        return self._json(200, analyze_frame(gray, mode=mode))

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Real-life field tester for all 4 ChArUco ID options")
    parser.add_argument("--port", type=int, default=8083)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.bind, args.port), TesterHandler)
    server.daemon_threads = True
    print(f"ChArUco 4-option field tester listening — open http://{args.bind}:{args.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
