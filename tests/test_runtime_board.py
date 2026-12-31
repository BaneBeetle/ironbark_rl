"""pi/ironbark_runtime/board.py against a fake xgolib: construction, all-12 writes, rounding, blocked calls, IMU."""

import math
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pi"))
sys.path.insert(0, str(ROOT / "tests"))
import fake_xgolib  # noqa: E402
from ironbark_runtime import board as bd  # noqa: E402
from ironbark_runtime import policy_io as io  # noqa: E402


def make_board(**kw):
    mod = fake_xgolib.make_module(**kw)
    return bd.Board("/dev/fake", xgolib_dog=mod), mod


def test_builds_xgo_dog_directly_as_xgomini_and_sends_nothing():
    b, mod = make_board()
    (dog,) = mod.instances
    assert dog.version == "xgomini" and dog.baud == 115200
    assert [c[0] for c in dog.calls] == []  # construction reads firmware only; no motor, no reset


def test_refuses_a_different_limit_table():
    with pytest.raises(bd.BoardError, match="MOTOR_LIMIT"):
        make_board(limits=[[-70, 57], [-66, 93], [-31, 31], [-65, 65], [-85, 50], [-75, 90]])


def test_probe_and_adapter_agree_on_the_vendor_facts():
    import importlib.util

    spec = importlib.util.spec_from_file_location("probe", ROOT / "pi" / "joint_control_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert bd.API_VERIFIED_SHA256 == probe.API_VERIFIED_SHA256
    assert list(bd.READ_ORDER) == probe.READ_ORDER
    assert list(io.XGO_IDS) == probe.LEG_IDS


def test_write_is_all_12_or_nothing():
    b, mod = make_board()
    for bad in (np.zeros(11), np.full(12, np.nan)):
        with pytest.raises(bd.BoardError):
            b.write_joints(bad)
    assert not [c for c in mod.instances[0].calls if c[0] == "motor"]


def test_write_rounds_to_the_nearest_byte_and_counts_clamps():
    b, mod = make_board()
    step = b.byte_step
    target = io.LIMIT_LO_XGO + 100.6 * step  # truncation would send 100; nearest is 101
    target[0] = 200.0  # calf 11 beyond its 57 deg limit
    encoded, u8, n_clamped = b.write_joints(target)
    assert u8[1:] == [101] * 11 and u8[0] == 255 and n_clamped == 1
    assert np.allclose(encoded[1:], io.LIMIT_LO_XGO[1:] + 101 * step[1:])
    (call,) = [c for c in mod.instances[0].calls if c[0] == "motor"]
    assert call[1] == list(io.XGO_IDS)


def test_a_readback_angle_sent_back_keeps_its_byte():
    b, mod = make_board(start_deg={j: 12.34 for j in io.XGO_IDS})
    read = b.read_joints()
    _, u8, _ = b.write_joints(read)
    lo, step = io.LIMIT_LO_XGO, b.byte_step
    assert u8 == [int(round((r - l) / s)) for r, l, s in zip(read, lo, step)]


def test_failed_reads_are_none():
    b, mod = make_board()
    dog = mod.instances[0]
    dog.fail_next_reads = 1
    assert b.read_joints() is None
    assert b.read_imu() is None  # no blocks queued: xgolib returns []
    dog.imu_blocks = [[0.0] * 9]
    assert b.read_imu().shape == (9,)


def test_blocked_calls_raise_and_never_reach_xgolib():
    b, mod = make_board()
    for call in (lambda: b.action(1), b.unload_allmotor, b.load_allmotor, lambda: b.attitude("p", 10)):
        with pytest.raises(bd.BlockedCall):
            call()
    assert mod.instances[0].calls == []


def test_motor_speed_range():
    b, _ = make_board()
    b.set_motor_speed(255)
    with pytest.raises(bd.BoardError):
        b.set_motor_speed(0)


def test_imu_calibration_is_missing_while_any_constant_is_unmeasured(monkeypatch):
    for name in ("IMU_GYRO_TO_BODY", "IMU_ACCEL_TO_BODY", "GYRO_TO_RPS", "BODY_ROLL_FROM", "BODY_PITCH_FROM"):
        with monkeypatch.context() as m:
            m.setattr(bd, name, None)
            with pytest.raises(bd.MeasureMissing, match=name):
                bd.ImuCalibration.from_config()


IMU_AXES_LOG = Path(__file__).resolve().parents[1] / "docs/measurements/joint_control_imu-axes_20261231-214218.jsonl"


@pytest.mark.skipif(not IMU_AXES_LOG.exists(), reason="the 2026-12-31 imu-axes log isn't in this checkout")
def test_the_measured_calibration_reads_brians_hand_tilts_and_turn_the_right_way():
    """On the run it came from: gravity from the board's roll/pitch matches the accel's, and the gyro integrates to
    the tilts and the turn with the right body signs (body x forward, y left, z up)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import imu_axes_report as rep

    cal = bd.ImuCalibration.from_config()
    phases, _ = rep.load(IMU_AXES_LOG)
    clean = {p: [(t, v) for t, v in rep.fresh(rows) if not rep.is_railed(v)] for p, rows in phases.items()}
    for step in ("nose_down", "left_down"):
        b = rep.hold(clean[step])
        g_board = io.projected_gravity(*cal.roll_pitch_rad(b))  # (3,) unit, what the policy sees
        g_accel = cal.accel_body_mps2(b) / np.linalg.norm(b[0:3])  # (3,) unit gravity vector, body
        assert np.degrees(np.arccos(np.clip(g_board @ g_accel, -1, 1))) < 3.0, step  # zero offsets ~1.4 deg
    assert io.projected_gravity(*cal.roll_pitch_rad(rep.hold(clean["nose_down"])))[0] > 0.3  # nose down: +x
    assert io.projected_gravity(*cal.roll_pitch_rad(rep.hold(clean["left_down"])))[1] > 0.15  # left down: +y
    bias = np.median([v[3:6] for _, v in clean["still"]], axis=0)

    def turned_deg(step, axis):
        rows = clean[step]
        t = np.array([r[0] for r in rows])
        w = np.array([cal.gyro_body_rps(np.concatenate([v[0:3], v[3:6] - bias, v[6:9]]))[axis] for _, v in rows])
        return math.degrees(float(np.sum(0.5 * (w[1:] + w[:-1]) * np.diff(t))))

    assert turned_deg("nose_down", 1) > 10.0  # nose down: + about body y
    assert turned_deg("left_down", 0) < -5.0  # left side down: - about body x
    assert 60.0 < turned_deg("yaw_ccw_90", 2) < 120.0  # ~90 deg CCW: + about body z
    assert -120.0 < turned_deg("yaw_cw_90", 2) < -60.0


def test_imu_calibration_maps_board_to_body():
    gyro_to_body = [[0, 1, 0], [-1, 0, 0], [0, 0, 1]]  # body x = board y, body y = -board x
    accel_to_body = [[1, 0, 0], [0, -1, 0], [0, 0, -1]]  # its own map (2026-12-31: accel and gyro differ)
    cal = bd.ImuCalibration(gyro_to_body, accel_to_body, math.pi / 180, ("pitch", 1), ("roll", -1))
    block = [0.1, 0.2, 9.8, 10.0, 20.0, 30.0, 5 * bd.XGOLIB_RPY_PER_DEG, -7 * bd.XGOLIB_RPY_PER_DEG, 0.0]
    assert np.allclose(cal.gyro_body_rps(block), np.radians([20.0, -10.0, 30.0]))
    assert np.allclose(cal.accel_body_mps2(block), [0.1, -0.2, -9.8])
    roll, pitch = cal.roll_pitch_rad(block)
    assert roll == pytest.approx(math.radians(-7)) and pitch == pytest.approx(math.radians(-5))


def test_imu_calibration_rejects_a_left_handed_or_mixed_map():
    for bad in ([[1, 0, 0], [0, 1, 0], [0, 0, -1]], [[1, 1, 0], [0, 1, 0], [0, 0, 1]]):
        with pytest.raises(bd.BoardError):
            bd.ImuCalibration(bad, np.eye(3), 1.0, ("roll", 1), ("pitch", 1))
        with pytest.raises(bd.BoardError, match="IMU_ACCEL_TO_BODY"):
            bd.ImuCalibration(np.eye(3), bad, 1.0, ("roll", 1), ("pitch", 1))
