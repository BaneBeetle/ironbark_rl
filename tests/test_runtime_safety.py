"""pi/ironbark_runtime/safety.py and safety_config.py: each guard on known inputs. No GPU, no board."""

import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from ironbark_runtime import policy_io as io  # noqa: E402
from ironbark_runtime import safety  # noqa: E402
from ironbark_runtime import safety_config as cfg  # noqa: E402

from ironbark_rl.brian import metrics  # noqa: E402


def block(gz=1.0, yaw=0.5, roll=0.0, pitch=0.0):
    """A read_imu() block: accel (m/s^2), gyro (xgolib units), roll/pitch/yaw (x 3.14/180)."""
    return np.array([0.1, -0.2, 9.8, 0.3, -0.4, gz, roll, pitch, yaw])


def test_config_constraints_hold():
    cfg.check()


def test_velocity_ttl_max_is_brians_and_fits_the_pc_default(monkeypatch):
    assert cfg.VELOCITY_TTL_MAX == 25  # Brian 2026-12-31: 0.5 s
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", cfg.VELOCITY_TTL_TICKS - 1)
    with pytest.raises(ValueError, match="VELOCITY_TTL_MAX"):
        cfg.check()


def test_fall_threshold_and_tilt_are_brians():
    assert safety.FALL_TILT_DEG == metrics.FALL_TILT_DEG == 46
    g = io.projected_gravity(math.radians(30), math.radians(-35))
    assert safety.tilt_deg(g) == pytest.approx(float(metrics.tilt_deg(g)))
    assert safety.tilt_deg(g) == pytest.approx(math.degrees(math.acos(math.cos(math.radians(30)) * math.cos(math.radians(35)))))
    assert safety.is_fallen(io.projected_gravity(0.0, math.radians(46.5)))
    assert not safety.is_fallen(io.projected_gravity(0.0, math.radians(45.5)))


def test_imu_filter_rejects_zero_vectors_and_big_gyro():
    f = safety.ImuFilter()
    zero_accel = block()
    zero_accel[0:3] = 0.0
    for t, b in enumerate((None, zero_accel, block(gz=1200.0))):
        f.read(t, b)
        assert f.status == "never" and f.held is None
    assert f.rejected == 3
    f.read(3, block(gz=2.0))
    assert f.status == "live"
    f.read(4, None)
    assert f.status == "rejected" and np.array_equal(f.held, block(gz=2.0))  # holds the last accepted


def test_imu_filter_rejects_rails_and_accel_outside_the_band_and_counts_each_reason():
    f = safety.ImuFilter()
    dead = np.array([-19.6, -19.6, -19.6, -1998.05, -1998.05, -1998.05, 0.0, 0.0, 0.5])  # 2026-12-31 dead boot
    one_gyro_rail = block(gz=-1998.05)  # |gyro| 1998 > GYRO_MAX_DPS: the norm rule names it first
    accel_rail_only = block()
    accel_rail_only[0:3] = [19.6, 0.0, 0.0]  # 2 g on a rail
    junk = block()
    junk[0:3] = [-0.61, 0.0, 0.0]  # 2026-12-31 good boot's junk block: ~0.06 g
    heavy = block()
    heavy[0:3] = [0.0, 0.0, 1.6 * cfg.XGOLIB_ACCEL_G]
    for t, b in enumerate((None, dead, one_gyro_rail, accel_rail_only, junk, heavy)):
        f.read(t, b)
        assert f.held is None
    assert f.rejected_by == {"read_failed": 1, "zero_vector": 0, "gyro_max": 2, "rail": 1, "accel_band": 2}
    assert f.rejected == 6
    lean = block()
    lean[0:3] = [0.0, 0.0, 1.4 * cfg.XGOLIB_ACCEL_G]  # inside the band
    f.read(6, lean)
    assert f.status == "live" and f.rejected == 6


def test_a_gyro_axis_on_its_rail_is_rejected_even_under_the_gyro_cap(monkeypatch):
    monkeypatch.setattr(cfg, "GYRO_MAX_DPS", 5000.0)  # isolate the rail rule from the norm rule
    f = safety.ImuFilter()
    f.read(0, block(gz=32767 / 16.4))
    assert f.rejected_by["rail"] == 1 and f.held is None


def test_imu_ready_needs_25_plausible_fresh_blocks_in_a_row_then_a_nonzero_yaw():
    assert cfg.IMU_READY_BLOCKS == 25  # Brian 2026-12-31
    f = safety.ImuFilter()
    for k in range(cfg.IMU_READY_BLOCKS - 1):
        assert not f.read(2 * k, block(gz=1.0 + k, yaw=0.5))
    assert not f.ready and f.status == "live"  # accepted and held, but not trusted yet
    assert not f.read(48, block(gz=100.0, yaw=0.0))  # the 25th, but yaw is still zero
    assert f.read(50, block(gz=101.0, yaw=0.01)) and f.ready
    assert not f.read(52, block(gz=102.0, yaw=0.02))  # latches once


def test_a_rejected_block_restarts_the_count_and_a_freeze_neither_counts_nor_resets():
    f = safety.ImuFilter()
    for k in range(20):
        f.read(2 * k, block(gz=1.0 + k))
    f.read(40, None)  # failed read: starts again
    assert f.ready_run == 0
    for k in range(10):
        f.read(42 + 2 * k, block(gz=50.0 + k))
    for k in range(30):
        f.read(62 + 2 * k, block(gz=59.0))  # a freeze: the 10th block again, 30 times
    assert f.status == "frozen" and f.ready_run == 10 and not f.ready
    for k in range(cfg.IMU_READY_BLOCKS - 10):
        f.read(122 + 2 * k, block(gz=200.0 + k))
    assert f.ready and f.ready_run == cfg.IMU_READY_BLOCKS


def test_a_dead_imu_with_a_few_plausible_blocks_mixed_in_never_gets_ready():
    """The 2026-12-31 dead boot: 95 % of blocks on the rails, the rest scattered among them."""
    f = safety.ImuFilter()
    dead = np.array([-19.6, -19.6, -19.6, -1998.05, -1998.05, -1998.05, 0.0, 0.0, 0.5])
    for k in range(2000):
        f.read(2 * k, block(gz=1.0 + k) if k % 20 < 3 else dead)  # 3 good in every 20: 15 %, beyond what was seen
    assert not f.ready and f.ready_run < cfg.IMU_READY_BLOCKS


def test_imu_filter_freeze_after_three_identical_reads_and_stale_counting():
    f = safety.ImuFilter()
    f.read(0, block(gz=1.0))
    f.read(2, block(gz=2.0))
    f.read(4, block(gz=2.0))  # second identical: still live (can't tell yet)
    assert f.status == "live" and f.last_live_tick == 4
    f.read(6, block(gz=2.0))  # third: frozen
    assert f.status == "frozen" and f.freezes == 1
    assert f.stale_ticks(80) == 76 and f.frozen_ticks(80) == 76 and f.age_ticks(80) == 74
    f.read(82, block(gz=5.0))
    assert f.status == "live" and f.stale_ticks(82) == 0 and f.frozen_ticks(82) == 0


def velocity(**kw):
    return {"type": "velocity", "seq": 1, "vx": 0.3, "vy": 0.0, "wz": 0.1, "ttl_ticks": 15, "deadman": True,
            "src": "pc"} | kw


def test_watchdog_refuses_velocity_while_the_ttl_cap_is_unset(monkeypatch):
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", None)
    with pytest.raises(ValueError, match="VELOCITY_TTL_MAX"):
        safety.CommandWatchdog().velocity(0, velocity())


def test_watchdog_ttl_deadman_and_clamps(monkeypatch):
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", 25)
    monkeypatch.setattr(cfg, "REQUIRE_DEADMAN", True)
    w = safety.CommandWatchdog()
    w.velocity(10, velocity(vx=0.9, wz=-1.0))
    vx, vy, wz, src, deadman, ttl_left, clamped = w.command(10)
    assert (vx, wz, src, ttl_left, clamped) == (0.6, -0.8, "pc", 15, True)
    assert w.command(24)[0] == 0.6 and w.command(25)[:4] == (0.0, 0.0, 0.0, "watchdog")  # valid 15 ticks
    w.velocity(30, velocity(deadman=False))
    assert w.command(30)[:3] == (0.0, 0.0, 0.0)
    w.velocity(40, velocity(ttl_ticks=1000))
    assert w.ttl == 25  # capped at VELOCITY_TTL_MAX
    w.velocity(50, velocity(ttl_ticks=1000, src="brain"))
    assert w.ttl == 25  # the brain's own cap (100) is looser than VELOCITY_TTL_MAX here


def test_watchdog_stream_lost_and_dead():
    w = safety.CommandWatchdog()
    w.seen(0)
    assert w.check_lost(cfg.CMD_LOST_TICKS - 1) is None
    assert w.check_lost(cfg.CMD_LOST_TICKS) == "cmd_stream_lost" and w.lost
    assert w.check_lost(cfg.CMD_LOST_TICKS + 5) is None  # an edge, once
    assert not w.dead(cfg.CMD_DEAD_TICKS - 1) and w.dead(cfg.CMD_DEAD_TICKS)
    assert w.seen(300) == "cmd_stream_ok" and not w.lost


def test_joint_clamp_margin_and_step():
    c = safety.JointClamp()
    k = io.XGO_IDS.index(13)  # fl hip: MOTOR_LIMIT -31..31, margin 3 -> -28..28
    target = np.zeros(12)
    target[k] = 40.0
    out, n = c(target, None)
    assert out[k] == 28.0 and n == 1
    prev = np.zeros(12)
    target[k] = 20.0
    out, n = c(target, prev)
    assert out[k] == cfg.JOINT_STEP_MAX_DEG and n == 1


def test_joint_clamp_reports_which_clamp_moved_which_joint():
    c = safety.JointClamp()
    hip, thigh = io.XGO_IDS.index(13), io.XGO_IDS.index(12)  # fl hip, fl thigh
    prev = np.zeros(12)
    target = np.zeros(12)
    target[hip] = 40.0  # past the margin (28) and 40 deg from prev: both clamps
    target[thigh] = 15.0  # inside the limits, 15 deg from prev: step only
    out, n = c(target, prev)
    assert n == 2 and out[hip] == out[thigh] == cfg.JOINT_STEP_MAX_DEG
    assert np.flatnonzero(c.last_limit).tolist() == [hip]
    assert np.flatnonzero(c.last_step).tolist() == sorted([hip, thigh])
    c(target, None)  # adopt: no previous write, so no step clamp
    assert np.flatnonzero(c.last_limit).tolist() == [hip] and not c.last_step.any()


def test_battery_low_critical_and_rearm_above_30():
    b = safety.BatteryMonitor()
    assert b.update(25) == []
    assert b.update(20) == ["battery_low"]
    assert b.update(12) == ["battery_critical"]
    assert b.update(30) == []  # re-arms only ABOVE 30
    assert b.update(31) == ["battery_ok"] and not b.low and not b.critical
    assert b.update(None) == []
