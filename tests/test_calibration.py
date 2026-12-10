"""Tests for calibration metrics, collision-free IP planning, and the local web UI."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from frameforge.calibration.cameras import CameraSession, MockCameraSource, plan_camera_ips
from frameforge.calibration.metrics import CalibrationAnalyzer, CalibrationTargets
from frameforge.calibration.web import _CalibrationServer


def test_plan_camera_ips_no_collisions():
    serials = ["1001", "1002", "1003", "1004", "1005", "1006"]
    mapping = {"cam_01": "1001", "cam_03": "1003"}
    planned = plan_camera_ips(serials, mapping, subnet="192.168.10")

    assert planned["1001"] == "192.168.10.101"
    assert planned["1003"] == "192.168.10.103"
    # Every camera gets a unique IP (fixes issue #1)
    assert len(set(planned.values())) == 6
    # Unmapped cameras get .201+ temporary IPs
    for s in ("1002", "1004", "1005", "1006"):
        octet = int(planned[s].split(".")[-1])
        assert octet >= 201


def test_calibration_analyzer_focus_zoom_and_exposure():
    targets = CalibrationTargets(target_width_frac=0.42, target_width_tol_frac=0.05)
    analyzer = CalibrationAnalyzer(targets)
    src = MockCameraSource("24750381", cage_index=0)
    src.open()

    # Sharp, nominal zoom (1.0 -> ~42% width), nominal exposure
    src.set_lens(focus_blur=0.0, zoom_scale=1.0, exposure_gain=1.0)
    sharp = analyzer.analyze(src.grab().array, detect_board=True)
    assert sharp.focus_ok is True
    assert sharp.board.detected is True
    assert sharp.board.corners >= 40
    assert sharp.board.zoom_status == "ok"

    # Blurry lens drops focus score significantly
    src.set_lens(focus_blur=6.0)
    blurry = analyzer.analyze(src.grab().array, detect_board=False)
    assert blurry.focus < sharp.focus * 0.25

    # Zoomed out -> board too small -> zoom_in guidance
    src.set_lens(focus_blur=0.0, zoom_scale=0.68)
    too_small = analyzer.analyze(src.grab().array, detect_board=True)
    assert too_small.board.detected is True
    assert too_small.board.zoom_status == "zoom_in"

    # Zoomed in -> board too large -> zoom_out guidance
    src.set_lens(focus_blur=0.0, zoom_scale=1.35)
    too_large = analyzer.analyze(src.grab().array, detect_board=True)
    assert too_large.board.detected is True
    assert too_large.board.zoom_status == "zoom_out"

    src.close()


def test_web_server_setup_and_calibrate_endpoints(tmp_path: Path):
    cameras_file = tmp_path / "cameras.yaml"
    session = CameraSession(mock=True)
    session.discover()

    server = _CalibrationServer(
        ("127.0.0.1", 0),
        session,
        initial_path="/setup",
        cameras_path=str(cameras_file),
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # Static pages & stylesheet
        for route in ("/setup", "/calibrate", "/static/style.css"):
            with urllib.request.urlopen(f"{base}{route}", timeout=3) as resp:
                assert resp.status == 200
                assert len(resp.read()) > 100

        # Discover + match mode
        with urllib.request.urlopen(f"{base}/api/cameras?mode=match", timeout=3) as resp:
            data = json.loads(resp.read())
            assert data["mock"] is True
            assert len(data["cameras"]) == 6

        # Assign cam_01 and cam_02 -> writes cameras.yaml
        assign_req = urllib.request.Request(
            f"{base}/api/cameras/assign",
            data=json.dumps({"mapping": {"cam_01": "24750381", "cam_02": "24750382"}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(assign_req, timeout=3) as resp:
            saved = json.loads(resp.read())
            assert saved["ok"] is True

        written = yaml.safe_load(cameras_file.read_text())
        assert written == {
            "cameras": [
                {"id": "cam_01", "serial": "24750381"},
                {"id": "cam_02", "serial": "24750382"},
            ]
        }

        # Select camera for calibration
        sel_req = urllib.request.Request(
            f"{base}/api/calibrate/select",
            data=json.dumps({"serial": "24750381"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(sel_req, timeout=3) as resp:
            sel = json.loads(resp.read())
            assert sel["camera"]["cam_id"] == "cam_01"
            assert sel["mock_lens"] is not None

        # Read one SSE telemetry event
        with urllib.request.urlopen(f"{base}/api/calibrate/metrics?serial=24750381", timeout=5) as resp:
            line = resp.readline().decode()
            assert line.startswith("data: ")
            metrics = json.loads(line[len("data: "):])
            assert metrics["frame_width"] == 960
            assert "focus" in metrics
            assert "board" in metrics
    finally:
        server.shutdown()
        server.server_close()
        session.close()
        thread.join(timeout=2)
