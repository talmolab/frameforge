"""Tests for the standalone tools/charuco_generator.html and QR payload decoding."""

from __future__ import annotations

import re
from pathlib import Path

import cv2
import numpy as np

from frameforge.calibration.metrics import (
    _CODE128_PATTERNS,
    decode_board_code128,
    decode_embedded_aruco_id,
    decode_gf32_aruco_ids,
    encode_gf32_aruco_ids,
    parse_qr_payload,
)

GENERATOR_HTML = Path(__file__).resolve().parent.parent / "tools" / "charuco_generator.html"


def test_standalone_html_dict_4x4_1000_matches_opencv():
    html = GENERATOR_HTML.read_text(encoding="utf-8")
    match = re.search(r"const DICT_4X4_1000 = \[(.*?)\];", html, re.S)
    assert match is not None, "DICT_4X4_1000 table not found in charuco_generator.html"
    values = [int(x, 16) for x in re.findall(r"0x[0-9a-fA-F]+", match.group(1))]
    assert len(values) == 992

    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
    for idx, embedded in enumerate(values):
        grid = cv2.aruco.generateImageMarker(aruco_dict, idx, 6, borderBits=1)
        expected = 0
        for r in range(4):
            for c in range(4):
                expected = (expected << 1) | (1 if grid[r + 1, c + 1] > 127 else 0)
        assert embedded == expected, f"Marker {idx} mismatch: {embedded:#x} != {expected:#x}"


def test_standalone_html_has_credit_card_and_cad_dimensions():
    html = GENERATOR_HTML.read_text(encoding="utf-8")
    assert "85.60" in html and "53.98" in html  # ISO/IEC 7810 ID-1 credit card
    assert "7.875" in html and "11.75" in html  # Acrylic tower inner cavity
    assert "@page" in html and "8.5in 11in" in html


def test_qr_payload_parsing():
    assert parse_qr_payload("FF|talmolab-rig01|cam_03") == {
        "rig": "talmolab-rig01",
        "cam_id": "cam_03",
        "raw": "FF|talmolab-rig01|cam_03",
    }
    assert parse_qr_payload("not-frameforge") is None


def test_code128_heavy_blur_decoding():
    """Verify Code 128B decodes cleanly even under heavy Gaussian defocus + IR noise."""
    payload = "FF|rig01|cam_02"
    codes = [104] + [ord(c) - 32 for c in payload]
    chk = (104 + sum((i + 1) * c for i, c in enumerate(codes[1:]))) % 103
    codes.extend([chk, 106])

    # Render barcode into bottom band of a 1280x960 B/W IR frame (mod_px = 4)
    img = np.full((960, 1280), 235, dtype=np.uint8)
    mod_px = 4
    runs = [int(ch) for code in codes for ch in _CODE128_PATTERNS[code]]
    total_w = sum(runs) * mod_px
    x = (1280 - total_w) // 2
    y0, y1 = 760, 860
    for idx, r in enumerate(runs):
        w = r * mod_px
        if idx % 2 == 0:
            img[y0:y1, x:x + w] = 20
        x += w

    # Heavy defocus blur (19x19, sigma=3.5) + IR sensor noise
    rng = np.random.default_rng(7)
    blurred = cv2.GaussianBlur(img, (19, 19), 3.5)
    noisy = np.clip(blurred.astype(np.float32) + rng.normal(0, 4.0, blurred.shape), 0, 255).astype(np.uint8)

    decoded = decode_board_code128(noisy)
    assert decoded == {"rig": "rig01", "cam_id": "cam_02", "raw": payload}


def test_embedded_aruco_id_2_of_31_and_heavy_blur():
    """Verify ANY 2 of 31 GF(32) RS markers decode (rig, cam), even under heavy blur & 93% occlusion."""
    rig_num, cam_num = 42, 6
    ids = encode_gf32_aruco_ids(rig_num, cam_num, num_markers=31)
    assert len(ids) == 31
    assert len(set(ids)) == 31
    assert all(0 <= m < 992 for m in ids)

    # Brute-force verify EVERY single 2-marker pair out of 31 (465 pairs!) recovers exact (rig, cam)
    for i in range(31):
        for j in range(i + 1, 31):
            res = decode_gf32_aruco_ids([ids[i], ids[j]])
            assert res == {"rig": "rig42", "cam_id": "cam_06", "raw": "ARUCO|rig42|cam_06"}

    # Also verify full image detection under heavy defocus (21x21, sigma=4.5) + IR noise
    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
    board = cv2.aruco.CharucoBoard((7, 9), 20.0, 15.0, aruco_dict, np.array(ids, dtype=np.int32))
    img = board.generateImage((700, 900), marginSize=40, borderBits=1)
    # Occlude the top 75% of the board (leaving only bottom rows visible!)
    img[:650, :] = 128

    rng = np.random.default_rng(11)
    blurred = cv2.GaussianBlur(img, (21, 21), 4.5)
    noisy = np.clip(blurred.astype(np.float32) + rng.normal(0, 4.0, blurred.shape), 0, 255).astype(np.uint8)

    decoded = decode_embedded_aruco_id(noisy)
    assert decoded == {"rig": "rig42", "cam_id": "cam_06", "raw": "ARUCO|rig42|cam_06"}


def test_terminal_qr_is_scannable_by_opencv():
    from frameforge.calibration.term_qr import encode_qr_matrix, render_terminal_qr

    url = "http://10.1.37.162:8081/setup"
    mat = encode_qr_matrix(url)
    n = len(mat)
    scale = 10
    pad = 40
    img = np.full((n * scale + 2 * pad, n * scale + 2 * pad), 255, dtype=np.uint8)
    for r, row in enumerate(mat):
        for c, val in enumerate(row):
            if val:
                y0, x0 = pad + r * scale, pad + c * scale
                img[y0:y0 + scale, x0:x0 + scale] = 0

    text, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
    assert text == url

    rendered = render_terminal_qr(url, ansi=True)
    # Default uses pure ASCII spaces + ANSI 40/47 backgrounds (no Unicode glyphs, safe on tty1)
    assert len(rendered.splitlines()) == n + 4
    assert "\033[40m" in rendered and "\033[47m" in rendered
    assert "\u2580" not in rendered and "\u2588" not in rendered

    half = render_terminal_qr(url, ansi=False, half_blocks=True)
    assert len(half.splitlines()) == (n + 4 + 1) // 2



