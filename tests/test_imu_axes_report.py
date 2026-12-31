"""tools/imu_axes_report.py on a synthetic imu-axes log with a known board orientation, unit, bias and freezes."""

import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import imu_axes_report as rep  # noqa: E402

READ_S = 0.0046  # measured read_imu() time
G = 9.8
RPY = 3.14 / 180  # xgolib's rpy scale
# board = B @ body. This board: its x is body -y, its y is body x, its z is body z (a right-handed turn about z).
B = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]], dtype=float)
BIAS_BOARD_DPS = np.array([0.8, -1.2, 0.5])
# (phase, axis moved: 0 roll / 1 pitch / 2 yaw, from deg, to deg, ramp s, hold s)
STEPS = (
    ("still", 0, 0, 0, 0.0, 6.0),
    ("nose_down", 1, 0, 30, 1.0, 3.0), ("level_1", 1, 30, 0, 1.0, 2.0),
    ("left_down", 0, 0, -30, 1.0, 3.0), ("level_2", 0, -30, 0, 1.0, 2.0),
    ("yaw_ccw_90", 2, 0, 90, 5.0, 2.0), ("yaw_cw_90", 2, 90, 0, 5.0, 2.0),
)
FRESH, FROZEN = 120, 80  # read_imu() repeats the whole block ~40 % of the time


def synthetic_log(path, rng, board_roll_from=("pitch", 1.0), board_pitch_from=("roll", -1.0), skip_left_tilt=False,
                  b=B, yaw_sign=1.0):
    """Probe-format log. The board's own roll/pitch: board_roll = sign * body <axis>, likewise pitch."""
    rows = [{"type": "header", "firmware": "M-test"}]
    t, n, last = 0.0, 0, None
    angles = {"roll": 0.0, "pitch": 0.0, "yaw": 0.0}
    names = ("roll", "pitch", "yaw")
    for phase, axis, a0, a1, ramp, hold in STEPS:
        if skip_left_tilt and phase in ("left_down", "level_2"):
            a0 = a1 = 0
        steps = int((ramp + hold) / READ_S)
        for k in range(steps):
            tk = k * READ_S
            x = min(tk / ramp, 1.0) if ramp else 1.0
            ang = a0 + (a1 - a0) * 0.5 * (1 - math.cos(math.pi * x))  # smooth ramp, deg
            rate = (a1 - a0) * 0.5 * math.pi / ramp * math.sin(math.pi * x) if ramp and x < 1 else 0.0  # deg/s
            angles[names[axis]] = ang
            w_body = np.zeros(3)
            w_body[axis] = rate  # single-axis turns from level: body rate = angle rate
            r, p = math.radians(angles["roll"]), math.radians(angles["pitch"])
            f_body = -G * np.array([math.sin(p), -math.cos(p) * math.sin(r), -math.cos(p) * math.cos(r)])
            accel = b @ f_body + rng.normal(0, 0.05, 3)
            gyro = b @ w_body + BIAS_BOARD_DPS + rng.normal(0, 0.3, 3)  # deg/s, as xgolib's /16.4 would give
            board_roll = board_roll_from[1] * angles[board_roll_from[0]]
            board_pitch = board_pitch_from[1] * angles[board_pitch_from[0]]
            block = list(accel) + list(gyro) + [board_roll * RPY, board_pitch * RPY, yaw_sign * angles["yaw"] * RPY]
            if n % (FRESH + FROZEN) >= FRESH and last is not None:
                block = last  # frozen: the whole block repeats
            last = block
            t0 = int((t + tk) * 1e9)
            rows.append({"type": "imu", "phase": phase, "call": "read_imu", "t0": t0, "t1": t0 + 4_000_000, "v": block})
            n += 1
        t += steps * READ_S
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return path


def test_recovers_the_board_axes_unit_bias_and_roll_pitch(tmp_path):
    r = rep.report(synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(0)))
    assert np.array_equal(np.array(r["accel_to_body"]), B.T)  # body = B^T @ board
    assert r["accel_map_right_handed"] and r["gyro_axes_same_as_accel"]
    assert np.array_equal(np.array(r["gyro_to_body"]), B.T) and r["gyro_map_right_handed"]
    u = r["gyro_unit"]
    assert u["unit_from_turns"] == "deg/s" and u["unit_from_board_yaw"] == "deg/s" and u["board_yaw_sign"] == 1
    for f in u["factor_to_rps_from_turns"]:
        assert f == pytest.approx(math.pi / 180, rel=0.05)  # freezes bridged by straight lines: a few % at most
    assert np.allclose(r["gyro_bias_rps_body"], np.radians(B.T @ BIAS_BOARD_DPS), atol=2e-3)
    rp = r["roll_pitch"]
    assert rp["body_pitch_is"] == "+board_roll" and rp["body_roll_is"] == "-board_pitch"
    assert rp["pitch_ratio"] == pytest.approx(1.0, abs=0.05) and rp["roll_ratio"] == pytest.approx(-1.0, abs=0.05)
    assert 0.3 < r["freezes"]["repeat_fraction"] < 0.5


def test_a_missing_tilt_is_an_error_not_a_guess(tmp_path):
    with pytest.raises(ValueError, match="left_down"):
        rep.report(synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(1), skip_left_tilt=True))


def test_an_upside_down_board_with_reversed_yaw(tmp_path):
    b = np.diag([1.0, -1.0, -1.0])  # turned 180 deg about x: y and z flip
    log = synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(2), board_roll_from=("roll", 1.0),
                        board_pitch_from=("pitch", -1.0), b=b, yaw_sign=-1.0)
    r = rep.report(log)
    assert np.array_equal(np.array(r["accel_to_body"]), b.T) and r["accel_map_right_handed"]
    assert r["gyro_axes_same_as_accel"] and r["gyro_unit"]["board_yaw_sign"] == -1
    assert r["gyro_unit"]["unit_from_turns"] == r["gyro_unit"]["unit_from_board_yaw"] == "deg/s"
    assert r["roll_pitch"]["body_roll_is"] == "+board_roll" and r["roll_pitch"]["body_pitch_is"] == "-board_pitch"


def test_a_saturated_imu_is_named_before_the_tilts_are_blamed(tmp_path):
    log = synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(3))
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    for r in rows:  # the 2026-12-31 fault: every axis pinned at int16 min, the board's own angles left as they were
        if r["type"] == "imu":
            r["v"] = [-19.6] * 3 + [-1998.048780487805] * 3 + r["v"][6:9]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    with pytest.raises(ValueError, match="IMU saturated"):
        rep.report(log)


def test_a_good_log_reports_no_railed_blocks(tmp_path):
    r = rep.report(synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(4)))
    assert set(r["railed_fraction"].values()) == {0.0}


def test_the_gyro_map_comes_from_the_gyro_when_the_accel_reads_the_gravity_vector(tmp_path):
    """2026-12-31: the accel read the gravity vector (minus the specific force), so its map came out left-handed."""
    b = np.diag([1.0, -1.0, -1.0])
    log = synthetic_log(tmp_path / "log.jsonl", np.random.default_rng(5), board_roll_from=("roll", 1.0),
                        board_pitch_from=("pitch", -1.0), b=b, yaw_sign=-1.0)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    for r in rows:
        if r["type"] == "imu":
            r["v"] = [-x for x in r["v"][0:3]] + r["v"][3:9]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    r = rep.report(log)
    assert not r["accel_map_right_handed"] and not r["gyro_axes_same_as_accel"]
    assert np.array_equal(np.array(r["gyro_to_body"]), b.T) and r["gyro_map_right_handed"]
    assert r["gyro_unit"]["unit_from_turns"] == "deg/s"

