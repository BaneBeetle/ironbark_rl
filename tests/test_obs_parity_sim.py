"""Obs-parity test, PC half (interfaces.md §9). GPU, ~1 min, opt-in: python -m pytest -m sim tests/test_obs_parity_sim.py

The policy walks four sim dogs (one standing, three walking) with noise off. At every step the Pi's obs assembly
(pi/ironbark_runtime/policy_io.py) gets what the dog would report: the held joint readback turned into xgolib
angles with the measured signs and offsets, roll and pitch, body rates, the command, the tick count, the last
action. It must rebuild the sim's own actor observation:
- exactly (float32 rounding) when the angles are passed through unrounded;
- within the sim's training noise when they're rounded to xgolib's byte grid, as the real readback is.
And the ONNX graph (what the Pi runs) must agree with the trainer's torch actor to 1e-5 on the same input.

Not covered here, still open: the board's IMU axes, gyro unit and roll/pitch convention (M-3, M-25), and the
real-log replay half of the test (needs a logged `state` sequence from the dog).
"""

import contextlib
import io as stdio
import math
import sys
from pathlib import Path

import numpy as np
import pytest
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from ironbark_runtime import policy as pol  # noqa: E402
from ironbark_runtime import policy_io as io  # noqa: E402

from ironbark_rl.runs import RUNS_DIR  # noqa: E402

pytestmark = pytest.mark.sim

TASK = "IronBark-S2-Walk-Flat-Brian-StaleJoints"
RUN = RUNS_DIR / "logs/rsl_rl/ironbark_s2_walk_brian_stale_joints/2026-11-08_14-08-06_EXP-020-s43"
COMMANDS = ((0.0, 0.0, 0.0), (0.3, 0.0, 0.0), (0.0, 0.0, 0.5), (-0.3, 0.2, -0.4))  # stand, walk, turn, mixed
STEPS = 100  # 2 s: many readback refreshes and gait cycles, no episode timeout
EXACT_TOL = 1e-4  # float32 vs float64 arithmetic on values of order 1
SIM_NOISE = {"base_ang_vel": 1.0, "projected_gravity": 0.1, "joint_pos": 0.1}  # the actor's training noise bounds
NORMALIZER_EPS = 1e-2  # rsl_rl EmpiricalNormalization: (x - mean) / (std + eps)


def build_env():
    if not torch.cuda.is_available():
        pytest.skip("needs the GPU")
    if not (RUN / "policy.onnx").exists():
        pytest.skip("EXP-020-s43 export not on this machine")
    pytest.importorskip("onnxruntime")
    with contextlib.redirect_stdout(stdio.StringIO()):
        import ironbark_rl.tasks  # noqa: F401
        from mjlab.envs import ManagerBasedRlEnv
        from mjlab.tasks.registry import load_env_cfg

        cfg = load_env_cfg(TASK, play=True)
        cfg.scene.num_envs = len(COMMANDS)
        cfg.terminations = {}
        cfg.observations["actor"].enable_corruption = False  # parity is about the formulas, not the noise
        twist = cfg.commands["twist"]
        twist.resampling_time_range = (1e9, 1e9)  # keep the commands set below
        twist.rel_heading_envs = 0.0
        env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
        obs, _ = env.reset()
    env.command_manager.get_term("twist").vel_command_b[:] = torch.tensor(COMMANDS, device=env.device)
    return env


def roll_pitch(quat_wxyz):
    """ZYX roll and pitch of a unit quaternion (w, x, y, z)."""
    w, x, y, z = (float(v) for v in quat_wxyz)
    roll = math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y))
    pitch = math.asin(max(-1.0, min(1.0, 2 * (w * y - z * x))))
    return roll, pitch


def byte_grid(fw_deg_xgo):
    """What read_motor() can report: each angle on its joint's 255-step grid over MOTOR_LIMIT, nearest step."""
    step = (io.LIMIT_HI_XGO - io.LIMIT_LO_XGO) / 255
    return io.LIMIT_LO_XGO + np.round((np.asarray(fw_deg_xgo) - io.LIMIT_LO_XGO) / step) * step


def torch_actor(ckpt_path):
    """The trainer's actor from the checkpoint: normaliser, then 35-512-256-128-12 with ELU."""
    sd = torch.load(ckpt_path, map_location="cpu", weights_only=False)["actor_state_dict"]
    mean, std = sd["obs_normalizer._mean"], sd["obs_normalizer._std"]
    layers = [(sd[f"mlp.{i}.weight"], sd[f"mlp.{i}.bias"]) for i in (0, 2, 4, 6)]

    def forward(obs):
        x = (torch.as_tensor(obs, dtype=torch.float32).reshape(1, -1) - mean) / (std + NORMALIZER_EPS)
        for k, (w, b) in enumerate(layers):
            x = x @ w.T + b
            if k < len(layers) - 1:
                x = torch.nn.functional.elu(x)
        return x[0].numpy()

    return forward


def pi_obs(env, e, joints_fw):
    robot = env.scene["robot"]
    roll, pitch = roll_pitch(robot.data.root_link_quat_w[e])
    cmd = env.command_manager.get_command("twist")[e].tolist()
    return io.build_obs(
        gyro_body_rps=robot.data.root_link_ang_vel_b[e].tolist(),  # body rates: what a correctly mapped IMU gives
        gravity_body=io.projected_gravity(roll, pitch),
        command=io.trained_command(*cmd),
        policy_tick=int(env.episode_length_buf[e]),
        joints_fw_deg_xgo=joints_fw,
        last_action=env.action_manager.action[e].tolist(),
    )


def test_pi_obs_rebuilds_the_sim_obs_and_onnx_matches_torch():
    from ironbark_rl.brian import obs as brian_obs

    env = build_env()
    try:
        robot = env.scene["robot"]
        assert tuple(robot.joint_names) == io.SIM_JOINTS
        assert np.allclose(robot.data.default_joint_pos[0].cpu().numpy(), io.DEFAULT_JOINT_POS_RAD)
        policy = pol.OnnxPolicy(RUN / "policy.onnx")
        reference = torch_actor(RUN / "model_1499.pt")
        readback = brian_obs.round_robin_readback(env)
        actions = torch.zeros(len(COMMANDS), io.ACTION_DIM, device=env.device)
        worst = {"exact": 0.0, "onnx_vs_torch": 0.0} | {f"grid_{k}": 0.0 for k in SIM_NOISE}
        phase_zero_when_standing = []
        roll_pitch_rate = 0.0  # the gyro axis flip only shows when the body rolls and pitches
        for _ in range(STEPS):
            obs, *_ = env.step(actions)
            sim_obs = obs["actor"].cpu().numpy()  # (dogs, 35), noise off
            roll_pitch_rate = max(roll_pitch_rate, float(robot.data.root_link_ang_vel_b[:, :2].abs().max()))
            held = (readback.held + robot.data.default_joint_pos).cpu().numpy()  # (dogs, 12) rad, sim order
            for e in range(len(COMMANDS)):
                fw = io.sim_rad_to_fw(held[e])  # what read_motor() would report, before byte rounding
                exact = pi_obs(env, e, fw)
                worst["exact"] = max(worst["exact"], float(np.max(np.abs(exact - sim_obs[e]))))
                grid = pi_obs(env, e, byte_grid(fw))
                for k in SIM_NOISE:
                    s = io.OBS_SLOTS[k]
                    worst[f"grid_{k}"] = max(worst[f"grid_{k}"], float(np.max(np.abs(grid[s] - sim_obs[e][s]))))
                a = policy(exact)
                worst["onnx_vs_torch"] = max(worst["onnx_vs_torch"], float(np.max(np.abs(a - reference(exact)))))
                actions[e] = torch.as_tensor(policy(sim_obs[e]), device=env.device)
                if COMMANDS[e] == (0.0, 0.0, 0.0):
                    phase_zero_when_standing.append(bool(np.all(exact[io.OBS_SLOTS["phase"]] == 0.0)))
        print(worst)
        assert worst["exact"] < EXACT_TOL
        for k, bound in SIM_NOISE.items():
            assert worst[f"grid_{k}"] < bound
        half_step_rad = math.radians(max((io.LIMIT_HI_XGO - io.LIMIT_LO_XGO) / 255) / 2)
        assert worst["grid_joint_pos"] <= half_step_rad + EXACT_TOL  # byte rounding is the only joint error
        assert worst["onnx_vs_torch"] < 1e-5
        assert all(phase_zero_when_standing)
        assert roll_pitch_rate > 0.1  # rad/s: the (-wx, -wy) flip was exercised, not hidden by zeros
        moved = float((robot.data.joint_pos - robot.data.default_joint_pos).abs().max())
        assert moved > 0.05  # the dogs really walked: the comparison saw changing joints, not a frozen pose
    finally:
        env.close()
