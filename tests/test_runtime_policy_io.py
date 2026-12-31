"""pi/ironbark_runtime/policy_io.py and policy.py: joint conversion, observation, actions, ONNX checks. No GPU."""

import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from ironbark_runtime import policy as pol  # noqa: E402
from ironbark_runtime import policy_io as io  # noqa: E402

from ironbark_rl.assets import s2_joint_map  # noqa: E402
from ironbark_rl.runs import RUNS_DIR  # noqa: E402

EXP020_ONNX = RUNS_DIR / "logs/rsl_rl/ironbark_s2_walk_brian_stale_joints/2026-11-08_14-08-06_EXP-020-s43/policy.onnx"
# The map --hold boot readback (deg, xgo order 11..43): calf, thigh, hip per leg fl, fr, br, bl.
BOOT_FW = [19.27, 40.0, -0.61, 18.76, 40.0, -0.61, 19.78, 46.86, -0.61, 20.29, 45.61, -0.61]


def test_map_signs_and_offsets_match_the_pc_joint_map():
    assert io.XGO_ID_TO_SIM_JOINT == s2_joint_map.XGO_ID_TO_SIM_JOINT
    for k, xgo_id in enumerate(io.XGO_IDS):
        name = io.XGO_ID_TO_SIM_JOINT[xgo_id]
        assert io.SIGN_XGO[k] == s2_joint_map.XGO_SIGN[name]
        assert io.OFFSET_XGO_DEG[k] == s2_joint_map.ZERO_OFFSET_DEG[name]
    assert io.ZERO_OFFSET_DEG == s2_joint_map.ZERO_OFFSET_DEG


def test_reorder_indices_are_inverse_permutations():
    xgo = np.arange(12.0)
    assert np.array_equal(xgo[io.SIM_FROM_XGO][io.XGO_FROM_SIM], xgo)
    assert io.SIM_JOINTS[0] == "fl_hip_joint" and io.XGO_IDS[io.SIM_FROM_XGO[0]] == 13  # fl hip is id 13


def test_fw_and_sim_round_trip():
    sim = np.linspace(-0.5, 0.9, 12)
    assert np.allclose(io.fw_to_sim_rad(io.sim_rad_to_fw(sim)), sim, atol=1e-12)


def test_boot_readback_as_joint_obs():
    # br thigh: fw 46.86, offset +3.5, sign +1 -> sim 43.36 deg = 0.7568 rad; minus default 1.0 -> -0.2432.
    # fl hip: fw -0.61, offset 0, sign -1 -> sim +0.61 deg = 0.0106 rad; default 0.
    joints = io.fw_to_sim_rad(BOOT_FW) - io.DEFAULT_JOINT_POS_RAD
    assert joints[io.SIM_JOINTS.index("br_thigh_joint")] == pytest.approx(math.radians(43.36) - 1.0, abs=1e-9)
    assert joints[io.SIM_JOINTS.index("fl_hip_joint")] == pytest.approx(math.radians(0.61), abs=1e-9)
    assert joints[io.SIM_JOINTS.index("fr_calf_joint")] == pytest.approx(math.radians(18.76 + 2.6), abs=1e-9)


def test_projected_gravity_matches_a_zyx_rotation():
    for roll, pitch in ((0.0, 0.0), (0.2, 0.0), (0.0, -0.3), (0.25, 0.4)):
        # ZYX roll-pitch-yaw: R = Rz(yaw) Ry(pitch) Rx(roll); yaw must not matter.
        rx =np.array([[1, 0, 0], [0, math.cos(roll), -math.sin(roll)], [0, math.sin(roll), math.cos(roll)]])
        ry = np.array([[math.cos(pitch), 0, math.sin(pitch)], [0, 1, 0], [-math.sin(pitch), 0, math.cos(pitch)]])
        rz = np.array([[math.cos(0.7), -math.sin(0.7), 0], [math.sin(0.7), math.cos(0.7), 0], [0, 0, 1]])
        r = rz @ ry @ rx
        assert np.allclose(io.projected_gravity(roll, pitch), r.T @ np.array([0, 0, -1.0]), atol=1e-12)
    assert np.allclose(io.projected_gravity(0.0, 0.0), [0, 0, -1])


def test_small_commands_are_zeroed_like_the_sim():
    assert np.array_equal(io.trained_command(0.05, 0.0, 0.08), np.zeros(3))  # norm 0.094
    assert np.allclose(io.trained_command(0.3, 0.0, 0.0), [0.3, 0, 0])
    assert np.allclose(io.trained_command(0.0, 0.0, 0.11), [0, 0, 0.11])  # rad/s counts in the same norm


def test_phase_clock():
    walk = np.array([0.3, 0.0, 0.0])
    assert np.allclose(io.phase(0, walk), [0.0, 1.0])
    assert np.allclose(io.phase(5, walk), [1.0, 0.0], atol=1e-12)  # 0.1 s of a 0.4 s cycle
    assert np.allclose(io.phase(20, walk), [0.0, 1.0], atol=1e-9)  # one full cycle
    assert np.array_equal(io.phase(7, np.zeros(3)), np.zeros(2))  # standing: zeros


def test_obs_layout_and_the_gyro_frame():
    obs = io.build_obs(
        gyro_body_rps=[0.1, 0.2, 0.3], gravity_body=[0.0, 0.0, -1.0], command=np.array([0.3, 0.0, 0.0]),
        policy_tick=0, joints_fw_deg_xgo=BOOT_FW, last_action=np.full(12, 0.5),
    )
    assert obs.shape == (35,) and obs.dtype == np.float32
    assert np.allclose(obs[0:3], [-0.1, -0.2, 0.3])  # the sim's IMU site is turned 180 deg about z
    assert np.allclose(obs[9:11], [0.0, 1.0])
    assert np.allclose(obs[23:35], 0.5)
    with pytest.raises(ValueError):
        io.build_obs([np.nan, 0, 0], [0, 0, -1], np.zeros(3), 0, BOOT_FW, np.zeros(12))


def test_zero_action_targets_the_default_pose():
    t = io.joint_targets_fw_deg(np.zeros(12))
    assert np.allclose(t, io.default_pose_fw_deg())
    k = io.XGO_IDS.index(42)  # bl thigh: default 1.0 rad = 57.30 deg, offset +4.2
    assert t[k] == pytest.approx(math.degrees(1.0) + 4.2)
    k = io.XGO_IDS.index(33)  # br hip: action +1 -> sim +0.25 rad = +14.32 deg -> fw -14.32 (sign -1)
    a = np.zeros(12)
    a[io.SIM_JOINTS.index("br_hip_joint")] = 1.0
    assert io.joint_targets_fw_deg(a)[k] == pytest.approx(-math.degrees(0.25))
    with pytest.raises(ValueError):
        io.joint_targets_fw_deg(np.full(12, np.inf))


def test_metadata_check_rejects_a_different_layout():
    good = {
        "joint_names": ",".join(io.SIM_JOINTS), "observation_names": ",".join(io.OBS_NAMES),
        "action_scale": "0.25", "default_joint_pos": "0,1,0,0,1,0,0,1,0,0,1,0",
    }
    pol.check_metadata(good)
    for key, bad in (("joint_names", ",".join(reversed(io.SIM_JOINTS))), ("action_scale", "0.5"),
                     ("default_joint_pos", "0,1.1,0,0,1,0,0,1,0,0,1,0"), ("observation_names", "base_ang_vel")):
        with pytest.raises(pol.PolicyLoadError):
            pol.check_metadata(good | {key: bad})


@pytest.mark.skipif(not EXP020_ONNX.exists(), reason="EXP-020 export not on this machine")
def test_exported_policy_loads_and_runs():
    pytest.importorskip("onnxruntime")
    policy = pol.OnnxPolicy(EXP020_ONNX)
    a = policy(np.zeros(35, dtype=np.float32))
    assert a.shape == (12,) and np.all(np.isfinite(a))
    assert len(policy.sha256) == 64
