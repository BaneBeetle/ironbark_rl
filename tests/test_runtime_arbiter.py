"""pi/ironbark_runtime/arbiter.py: modes, handoffs and guards, tick by tick, with a fake policy. No board."""

import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from ironbark_runtime import arbiter as arb  # noqa: E402
from ironbark_runtime import board as bd  # noqa: E402
from ironbark_runtime import policy_io as io  # noqa: E402
from ironbark_runtime import safety_config as cfg  # noqa: E402

BOOT_FW = np.array([19.27, 40.0, -0.61, 18.76, 40.0, -0.61, 19.78, 46.86, -0.61, 20.29, 45.61, -0.61])
CAL = bd.ImuCalibration(np.eye(3), np.eye(3), math.pi / 180, ("roll", 1), ("pitch", 1))


class FakePolicy:
    def __init__(self, action=None):
        self.action = np.zeros(12) if action is None else action
        self.obs = []

    def __call__(self, obs):
        self.obs.append(np.array(obs))
        return self.action


class Dog:
    """Feeds the arbiter like the loop does: a fresh IMU block on even ticks, joints on odd ticks."""

    def __init__(self, policy=None, cal=CAL):
        self.a = arb.Arbiter(policy=policy, imu_cal=cal)
        self.t = 0
        self.roll_deg = 0.0
        self.imu_ok = True
        self.writes = []
        self.events = []

    def tick(self, msgs=(), n=1):
        out = None
        for _ in range(n):
            for m in msgs:
                self.a.on_message(self.t, m)
            msgs = ()
            out = self.a.step(self.t)
            self.writes.append(out)
            if self.t % 2 == 0:
                gz = 1.0 + 0.001 * self.t if self.imu_ok else 1.0  # changes every read unless frozen
                r = self.roll_deg * bd.XGOLIB_RPY_PER_DEG
                self.a.on_imu(self.t, np.array([0.0, 0.0, 9.8, 0.2, -0.1, gz, r, 0.0, 0.3]))
            else:
                self.a.on_joints(self.t, BOOT_FW)
            self.events += self.a.events
            self.a.events = []
            self.t += 1
        return out

    def names(self):
        return [e[0] for e in self.events]


def msg(kind, **kw):
    base = {"type": kind, "seq": 7, "src": "teleop"}
    if kind == "velocity":
        base |= {"vx": 0.3, "vy": 0.0, "wz": 0.0, "ttl_ticks": 15, "deadman": True, "src": "pc"}
    if kind in ("estop", "clear_estop"):
        base |= {"reason": "operator"}
    if kind == "action":
        base |= {"request_id": "a1", "name": "sit"}
    return base | kw


@pytest.fixture(autouse=True)
def ttl_cap(monkeypatch):
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", 25)  # Brian's value (2026-12-31), pinned so the tests don't drift
    monkeypatch.setattr(cfg, "REQUIRE_DEADMAN", True)


def to_policy(d):
    """Request POLICY and run the ramp: the request tick writes ramp step 1, so ADOPT_RAMP_TICKS - 1 more."""
    d.tick([msg("mode", request="POLICY")])
    d.tick(n=cfg.ADOPT_RAMP_TICKS - 1)


def adopt_tick():
    """The tick adopt writes on: imu_ready latches after the step of the tick that reads the IMU_READY_BLOCKS-th
    block (one per even tick from tick 0), and the first joints (tick 1) need ADOPT_WAIT_TICKS of freshness."""
    return max(2 * (cfg.IMU_READY_BLOCKS - 1) + 1, 1 + cfg.ADOPT_WAIT_TICKS)


def booted(policy=None, cal=CAL):
    d = Dog(policy=policy, cal=cal)
    d.tick(n=adopt_tick() + 3)  # adopt, then two hold writes
    assert d.a.mode == "IDLE_HOLD"
    return d


def test_boot_writes_nothing_until_ready_and_a_full_readback_cycle_then_adopts_the_measured_pose():
    d = Dog()
    d.tick(n=adopt_tick())  # imu_ready after the 25th block (tick 48): adopt at tick 49
    assert all(w is None for w in d.writes) and d.a.mode == "BOOT" and d.a.imu.ready
    w = d.tick()
    assert d.a.mode == "IDLE_HOLD" and d.a.owner == "runtime" and d.a.set_motor_speed
    assert np.allclose(w, BOOT_FW)  # the first write is the 12 measured angles
    assert ("mode_changed", {"from": "BOOT", "to": "IDLE_HOLD", "reason": "adopt", "degraded": []}) in d.events


def test_policy_is_refused_until_the_imu_is_measured_and_the_ttl_cap_is_set(monkeypatch):
    d = booted(policy=FakePolicy(), cal=None)
    d.tick([msg("mode", request="POLICY")])
    assert d.a.mode == "IDLE_HOLD" and d.a.rejected_reason == "imu_unmeasured"
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", None)
    d = booted(policy=FakePolicy())
    d.tick([msg("mode", request="POLICY")])
    assert d.a.rejected_reason == "velocity_ttl_max_unset"


def test_ramp_then_policy_from_tick_zero_with_zero_last_action():
    pol = FakePolicy()
    d = booted(policy=pol)
    d.tick([msg("velocity")])  # sent in IDLE_HOLD: ignored
    d.tick([msg("mode", request="POLICY")])
    assert d.a.mode == "POLICY" and d.a.owner == "runtime"
    d.tick(n=cfg.ADOPT_RAMP_TICKS - 1)
    assert np.allclose(d.writes[-1], io.default_pose_fw_deg()) and d.a.owner == "policy" and not pol.obs
    d.tick()
    (obs,) = pol.obs
    assert np.array_equal(obs[io.OBS_SLOTS["actions"]], np.zeros(12))
    assert np.array_equal(obs[io.OBS_SLOTS["command"]], np.zeros(3))  # the pre-POLICY velocity didn't carry
    assert np.array_equal(obs[io.OBS_SLOTS["phase"]], np.zeros(2))


def test_velocity_reaches_the_policy_then_expires():
    pol = FakePolicy()
    d = booted(policy=pol)
    to_policy(d)
    d.tick([msg("velocity")])
    assert pol.obs[-1][io.OBS_SLOTS["command"]][0] == pytest.approx(0.3)
    assert pol.obs[-1][io.OBS_SLOTS["phase"]].tolist() == [0.0, 1.0]  # policy tick 0
    d.tick(n=15)
    assert pol.obs[-1][io.OBS_SLOTS["command"]][0] == 0.0 and d.a.cmd[3] == "watchdog"


def test_idle_hold_request_forces_zero_velocity_then_holds_the_measured_pose():
    pol = FakePolicy()
    d = booted(policy=pol)
    to_policy(d)
    d.tick(n=3)
    d.tick([msg("velocity", ttl_ticks=25), msg("mode", request="IDLE_HOLD")])
    assert pol.obs[-1][io.OBS_SLOTS["command"]][0] == 0.0
    d.tick(n=cfg.STAND_TICKS)
    assert d.a.mode == "IDLE_HOLD" and np.allclose(d.a.hold, BOOT_FW)


def test_stream_lost_then_dead_drops_to_idle_hold():
    d = booted(policy=FakePolicy())
    d.tick([msg("mode", request="POLICY")])
    start = d.t - 1
    d.tick(n=cfg.CMD_LOST_TICKS)
    assert "cmd_stream_lost" in d.names() and "cmd_stream_lost" in d.a.active()
    d.tick(n=cfg.CMD_DEAD_TICKS - cfg.CMD_LOST_TICKS)
    assert d.a.mode == "IDLE_HOLD" and d.events[-1][1]["reason"] == "cmd_dead"
    assert d.t - start <= cfg.CMD_DEAD_TICKS + 2
    d.tick([msg("noop")])
    assert "cmd_stream_ok" in d.names()


def test_frozen_imu_zeroes_velocity_then_drops_to_idle_hold():
    pol = FakePolicy()
    d = booted(policy=pol)
    to_policy(d)
    d.imu_ok = False  # identical blocks from now on
    for _ in range(cfg.IMU_STALE_TICKS + 6):
        d.tick([msg("velocity")])
    assert "imu_frozen" in d.names() and pol.obs[-1][io.OBS_SLOTS["command"]][0] == 0.0
    d.tick([msg("velocity")], n=cfg.IMU_DEAD_TICKS - cfg.IMU_STALE_TICKS)
    assert d.a.mode == "IDLE_HOLD" and d.events[-1][1]["reason"] == "imu_dead"


def test_a_fall_estops_and_only_teleop_clears_it_once_upright():
    d = booted(policy=FakePolicy())
    d.roll_deg = 50.0
    d.tick(n=3)
    assert d.a.mode == "ESTOP" and "fell" in d.names() and "fall_unload_unmeasured" in d.events[-1][1]["degraded"]
    held = d.writes[-1]
    d.tick([msg("clear_estop", src="brain")])
    assert d.a.mode == "ESTOP"
    d.tick([msg("clear_estop")])
    assert d.a.mode == "ESTOP" and d.a.rejected_reason == "clear_estop: still fallen"
    assert np.allclose(d.writes[-1], held)  # held all along
    d.roll_deg = 5.0
    d.tick(n=2)
    d.tick([msg("clear_estop")])
    assert d.a.mode == "IDLE_HOLD" and "upright" in d.names() and "estop_cleared" in d.names()


def test_estop_during_boot_blocks_the_adopt_until_cleared():
    d = Dog()
    d.tick([msg("estop")])
    d.tick(n=adopt_tick() + 10)
    assert d.a.mode == "ESTOP" and all(w is None for w in d.writes)
    d.tick([msg("clear_estop")])
    d.tick(n=2)
    assert d.a.mode == "IDLE_HOLD"


def test_actions_and_rest_are_refused_until_the_handoffs_are_measured():
    d = booted()
    d.tick([msg("action"), msg("mode", request="REST")])
    results = [e[1] for e in d.events if e[0] == "action_result"]
    assert [r["reason"] for r in results] == ["handoff_unmeasured", "handoff_unmeasured"]
    assert d.a.mode == "IDLE_HOLD"


def test_a_non_finite_action_is_never_written():
    d = booted(policy=FakePolicy(action=np.full(12, np.nan)))
    to_policy(d)
    d.tick()
    assert d.a.mode == "IDLE_HOLD" and np.all(np.isfinite(d.writes[-1]))
    assert d.events[-1][1]["reason"] == "policy_fault"


def test_a_wild_action_is_clamped_to_the_margin_and_the_step_limit():
    d = booted(policy=FakePolicy(action=np.full(12, 40.0)))  # 40 x 0.25 rad = 573 deg off default
    to_policy(d)
    before = d.writes[-1].copy()
    d.tick()
    step = np.abs(d.writes[-1] - before)
    assert np.all(step <= cfg.JOINT_STEP_MAX_DEG + 1e-9) and d.a.joints_clamped == 12
    d.tick(n=40)
    lo, hi = io.LIMIT_LO_XGO + cfg.JOINT_MARGIN_DEG, io.LIMIT_HI_XGO - cfg.JOINT_MARGIN_DEG
    assert np.all(d.writes[-1] >= lo - 1e-9) and np.all(d.writes[-1] <= hi + 1e-9)


def test_clamp_counts_are_kept_per_joint_and_per_write_source():
    d = booted(policy=FakePolicy(action=np.full(12, 40.0)))
    assert d.a.write_source == "hold" and d.a.clamp_counts["adopt"]["writes"] == 1
    to_policy(d)
    assert d.a.write_source == "ramp" and d.a.clamp_counts["ramp"]["writes"] == cfg.ADOPT_RAMP_TICKS
    assert not d.a.clamp_counts["ramp"]["step"].any()  # the ramp is slow: the step clamp never fires
    d.tick(n=3)
    pol = d.a.clamp_counts["policy"]
    assert d.a.write_source == "policy" and pol["writes"] == 3
    assert np.all(pol["step"] >= 1)  # every joint asked for a 500+ deg jump on the first policy tick
    s = d.a.clamp_summary()
    assert set(s) == {"adopt", "hold", "ramp", "policy"} and s["policy"]["writes"] == 3
    assert set(s["policy"]["step"]) == set(arb.JOINT_NAMES) and "fl_calf" in arb.JOINT_NAMES
    assert s["ramp"]["step"] == {}  # zeros are left out


def test_battery_critical_stands_then_holds_and_blocks_policy():
    d = booted(policy=FakePolicy())
    to_policy(d)
    d.tick(n=2)
    d.a.on_battery(11)
    d.tick(n=cfg.STAND_TICKS)
    assert d.a.mode == "IDLE_HOLD" and d.events[-1][1]["reason"] == "battery_critical"
    d.tick([msg("mode", request="POLICY")])
    assert d.a.mode == "IDLE_HOLD" and d.a.rejected_reason == "battery_critical"
