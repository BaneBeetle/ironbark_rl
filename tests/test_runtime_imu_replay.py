"""The IMU guard on real logs: the 2026-12-31 dead boots must never reach POLICY, the good boots must.

Each probe log's raw read_imu() blocks are replayed through the runtime's own Arbiter at the runtime's cadence
(one IMU read every 2 ticks = 40 ms: the first probe read at or after each 40 ms point; the probe read every ~4.6 ms).
Joints are fed on odd ticks, and every tick asks for POLICY with a fresh velocity, as an eager operator would.
No GPU, no board.

Written by Claude (2026-12-31).
"""

import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from ironbark_runtime import arbiter as arb  # noqa: E402
from ironbark_runtime import board as bd  # noqa: E402
from ironbark_runtime import safety_config as cfg  # noqa: E402

LOGS = Path(__file__).resolve().parents[1] / "docs" / "measurements"
DEAD = ("joint_control_imu-axes_20261231-212629.jsonl", "joint_control_imu-axes_20261231-212901.jsonl")
GOOD = ("joint_control_imu-axes_20261231-214218.jsonl", "joint_control_imu_20261108-001338.jsonl",
        "joint_control_imu_20261108-002931.jsonl", "joint_control_imu_20261108-005045.jsonl")
READ_PERIOD_S = 0.040  # the runtime reads the IMU every other 20 ms tick
CAL = bd.ImuCalibration(np.eye(3), np.eye(3), math.pi / 180, ("roll", 1), ("pitch", 1))  # any valid one: gravity is roll/pitch
BOOT_FW = np.array([19.27, 40.0, -0.61, 18.76, 40.0, -0.61, 19.78, 46.86, -0.61, 20.29, 45.61, -0.61])


class ZeroPolicy:
    def __call__(self, obs):
        return np.zeros(12)


def runtime_blocks(path):
    """The blocks the runtime would have read: the first probe read at or after each 40 ms point (None = failed)."""
    reads = []
    for line in path.open(encoding="utf-8"):
        r = json.loads(line)
        if r.get("call") == "read_imu":
            v = r.get("v")
            reads.append((0.5e-9 * (r["t0"] + r["t1"]), np.array(v, dtype=np.float64) if v and len(v) == 9 else None))
    t = np.array([x[0] for x in reads])
    grid = np.arange(t[0], t[-1], READ_PERIOD_S)
    return [reads[i][1] for i in np.searchsorted(t, grid)]


def replay(path):
    a = arb.Arbiter(policy=ZeroPolicy(), imu_cal=CAL)
    seq, tick, policy_ticks, writes, refusals = 0, 0, 0, 0, set()
    for block in runtime_blocks(path):
        for _ in range(2):  # an IMU tick, then a joints tick
            seq += 1
            a.on_message(tick, {"type": "velocity", "seq": seq, "vx": 0.0, "vy": 0.0, "wz": 0.0, "ttl_ticks": 15,
                                "deadman": True, "src": "pc"})
            if a.mode == "IDLE_HOLD":
                seq += 1
                a.on_message(tick, {"type": "mode", "seq": seq, "src": "pc", "request": "POLICY"})
                refusals.add(a.rejected_reason)
            writes += a.step(tick) is not None
            if tick % 2 == 0:
                a.on_imu(tick, block)
            else:
                a.on_joints(tick, BOOT_FW)
            policy_ticks += a.mode == "POLICY"
            tick += 1
    return a, policy_ticks, writes, refusals


@pytest.fixture(autouse=True)
def brians_values(monkeypatch):
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", 25)
    monkeypatch.setattr(cfg, "REQUIRE_DEADMAN", True)


@pytest.mark.parametrize("name", DEAD)
def test_a_dead_imu_boot_never_gets_ready_never_adopts_and_never_reaches_policy(name):
    path = LOGS / name
    if not path.exists():
        pytest.skip(f"{name} not in this checkout")
    a, policy_ticks, writes, _ = replay(path)
    assert not a.imu.ready and a.mode == "BOOT"
    assert policy_ticks == 0 and writes == 0  # adopt waits for imu_ready: not even the hold is written
    assert a.imu.rejected_by["gyro_max"] + a.imu.rejected_by["rail"] + a.imu.rejected_by["accel_band"] > 0
    assert a.imu.held is None or a.imu.ready_run < cfg.IMU_READY_BLOCKS


@pytest.mark.parametrize("name", GOOD)
def test_a_good_imu_boot_gets_ready_and_reaches_policy(name):
    path = LOGS / name
    if not path.exists():
        pytest.skip(f"{name} not in this checkout")
    a, policy_ticks, writes, refusals = replay(path)
    assert a.imu.ready and writes > 0
    assert policy_ticks > 0, f"POLICY refused: {refusals}"
