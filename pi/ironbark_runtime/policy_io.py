"""Policy I/O: the observation the policy reads and the joint targets it writes (interfaces.md §9).

Must match the trained task exactly: IronBark-S2-Walk-Flat-Brian-StaleJoints (EXP-010 lineage). Every constant
below is copied from that task or from a measurement, never chosen here; tests/test_runtime_policy_io.py checks
them against the sim, and tests/test_obs_parity_sim.py checks the whole observation against the sim's own.

Frames. "Body" is x forward, y left, z up (interfaces §1), the sim's `base` frame. The board's IMU axes are not
known yet (M-3, M-25), so the IMU layer maps board -> body; this module only takes body-frame values.

Two things about the sim that the runtime has to reproduce, found while building this (2026-12-30):
- base_ang_vel is in the frame of the sim's IMU site, which sits on `base_model`, turned 180 deg about z from
  `base`. So the policy was trained on (-wx, -wy, +wz) of the body rates (SIM_GYRO_AXES).
- projected_gravity is in the `base` frame: (sin p, -cos p sin r, -cos p cos r) for ZYX roll r, pitch p.

Written by Claude (2026-12-30).
"""

import math

import numpy as np

# --- joint order and map ------------------------------------------------------------------------------------
# The policy's joint order (ONNX metadata `joint_names`; checked at load).
SIM_JOINTS = (
    "fl_hip_joint", "fl_thigh_joint", "fl_calf_joint",
    "fr_hip_joint", "fr_thigh_joint", "fr_calf_joint",
    "br_hip_joint", "br_thigh_joint", "br_calf_joint",
    "bl_hip_joint", "bl_thigh_joint", "bl_calf_joint",
)
# xgolib's order for motor() and read_motor() (the first 12 of MOTOR_ID; xgolib 1.1.10 source).
XGO_IDS = (11, 12, 13, 21, 22, 23, 31, 32, 33, 41, 42, 43)
# measured: Brian's `map` run 2026-11-07 (ironbark_rl/assets/s2_joint_map.py): legs 1-4 = fl, fr, br, bl,
# joints 1-3 = calf, thigh, hip. Tests check this against s2_joint_map.py.
_LEGS = ("fl", "fr", "br", "bl")
_PARTS = ("calf", "thigh", "hip")
XGO_ID_TO_SIM_JOINT = {i: f"{_LEGS[i // 10 - 1]}_{_PARTS[i % 10 - 1]}_joint" for i in XGO_IDS}
_SIM_JOINT_TO_XGO_ID = {name: i for i, name in XGO_ID_TO_SIM_JOINT.items()}

# xgo-order array -> sim-order array: sim = xgo[SIM_FROM_XGO]; and back: xgo = sim[XGO_FROM_SIM].
SIM_FROM_XGO = np.array([XGO_IDS.index(_SIM_JOINT_TO_XGO_ID[n]) for n in SIM_JOINTS])
XGO_FROM_SIM = np.array([SIM_JOINTS.index(XGO_ID_TO_SIM_JOINT[i]) for i in XGO_IDS])

# xgolib angle = sign * sim angle + offset (deg). measured: signs from Brian's `map --hold` run (2026-11-09);
# thigh and calf offsets from the boot photos (2026-11-09, ~1 deg sd). Same numbers as s2_joint_map.py (tested).
_SIGN = {"hip": -1.0, "thigh": 1.0, "calf": 1.0}
SIGN_XGO = np.array([_SIGN[XGO_ID_TO_SIM_JOINT[i].split("_")[1]] for i in XGO_IDS])
# MEASURE: hip offsets are 0 by Brian's decision (2026-12-30), not measured: foot-gap ruler or a square-on front
# photo, only if real yaw tracking comes out clearly worse than sim (docs/deployment-notes.md).
ZERO_OFFSET_DEG = {
    "fl_hip_joint": 0.0, "fl_thigh_joint": 0.4, "fl_calf_joint": -0.5,
    "fr_hip_joint": 0.0, "fr_thigh_joint": 0.2, "fr_calf_joint": -2.6,
    "br_hip_joint": 0.0, "br_thigh_joint": 3.5, "br_calf_joint": -0.2,
    "bl_hip_joint": 0.0, "bl_thigh_joint": 4.2, "bl_calf_joint": 0.4,
}
OFFSET_XGO_DEG = np.array([ZERO_OFFSET_DEG[XGO_ID_TO_SIM_JOINT[i]] for i in XGO_IDS])

# vendor: xgolib 1.1.10 XGOparam["MOTOR_LIMIT"] for xgomini, by joint position (id % 10). The adapter checks
# these against the installed xgolib at startup; xgolib clamps silently at them.
MOTOR_LIMIT_DEG = {1: (-73.0, 57.0), 2: (-66.0, 93.0), 3: (-31.0, 31.0)}
LIMIT_LO_XGO = np.array([MOTOR_LIMIT_DEG[i % 10][0] for i in XGO_IDS])
LIMIT_HI_XGO = np.array([MOTOR_LIMIT_DEG[i % 10][1] for i in XGO_IDS])

# --- the trained task ---------------------------------------------------------------------------------------
# trained: init_state.joint_pos of the S2 entity, = ONNX metadata `default_joint_pos` (checked at load).
# MEASURE: still the Mini2S placeholder (M-4, M-27); a different S2 default pose means retraining every policy.
_DEFAULT_RAD = {"hip": 0.0, "thigh": 1.0, "calf": 0.0}
DEFAULT_JOINT_POS_RAD = np.array([_DEFAULT_RAD[n.split("_")[1]] for n in SIM_JOINTS])
ACTION_SCALE = 0.25  # trained: JointPositionActionCfg.scale; target = default + scale * action (rad)
POLICY_DT_S = 0.02  # trained: 4 ms physics x decimation 5; the Pi loop is paced to this
PHASE_PERIOD_S = 0.4  # trained: the actor's `phase` term
# trained: the sim's command generator zeroes any command whose norm is <= 0.1 (luwu velocity_command.py), and
# the phase term goes to zero below 0.1. The norm mixes m/s and rad/s, as the sim's does.
STAND_COMMAND_NORM = 0.1
# The sim's gyro is read at an IMU site turned 180 deg about z from the body: obs = SIM_GYRO_AXES * body rates.
SIM_GYRO_AXES = np.array([-1.0, -1.0, 1.0])
OBS_NAMES = ("base_ang_vel", "projected_gravity", "command", "phase", "joint_pos", "actions")
OBS_SLOTS = {
    "base_ang_vel": slice(0, 3), "projected_gravity": slice(3, 6), "command": slice(6, 9),
    "phase": slice(9, 11), "joint_pos": slice(11, 23), "actions": slice(23, 35),
}
OBS_DIM = 35
ACTION_DIM = 12


def fw_to_sim_rad(fw_deg_xgo):
    """xgolib angles (12, deg, xgo order) -> sim joint angles (12, rad, sim order)."""
    fw = np.asarray(fw_deg_xgo, dtype=np.float64)  # (12,) deg, xgo order
    sim_deg_xgo = SIGN_XGO * (fw - OFFSET_XGO_DEG)  # (12,) deg: invert fw = sign * sim + offset (sign is +-1)
    return np.radians(sim_deg_xgo[SIM_FROM_XGO])  # (12,) rad, reordered to the policy's joint order


def sim_rad_to_fw(sim_rad):
    """Sim joint angles (12, rad, sim order) -> xgolib angles (12, deg, xgo order)."""
    sim_deg = np.degrees(np.asarray(sim_rad, dtype=np.float64))  # (12,) deg, sim order
    return SIGN_XGO * sim_deg[XGO_FROM_SIM] + OFFSET_XGO_DEG  # (12,) deg, xgo order


def projected_gravity(roll_rad, pitch_rad):
    """Unit gravity in the body frame from ZYX roll and pitch, as the sim's projected_gravity term gives it.

    Measured (M-25, 2026-12-31): with board.py's BODY_ROLL_FROM / BODY_PITCH_FROM, this matches the accel's gravity
    within 0.7 deg on Brian's hand tilts (tests/test_runtime_board.py).
    """
    sr, cr = math.sin(roll_rad), math.cos(roll_rad)  # roll about body x
    sp, cp = math.sin(pitch_rad), math.cos(pitch_rad)  # pitch about body y
    return np.array([sp, -cp * sr, -cp * cr])  # (3,): R^T (0, 0, -1) for R = Rz Ry Rx; level = (0, 0, -1)


def trained_command(vx, vy, wz):
    """The command as the trained policy knows it: zero when its norm is at or under STAND_COMMAND_NORM."""
    cmd = np.array([vx, vy, wz], dtype=np.float64)  # (3,) m/s, m/s, rad/s, body frame
    return cmd if np.linalg.norm(cmd) > STAND_COMMAND_NORM else np.zeros(3)  # the sim never shows 0 < norm <= 0.1


def phase(policy_tick, command):
    """(sin, cos) of the gait clock, as the sim's `phase` term: ticks since adopt x 20 ms over a 0.4 s period."""
    if np.linalg.norm(command) < STAND_COMMAND_NORM:
        return np.zeros(2)  # the sim zeroes the phase for a standing command
    g = (policy_tick * POLICY_DT_S) % PHASE_PERIOD_S / PHASE_PERIOD_S  # fraction of the gait cycle, [0, 1)
    return np.array([math.sin(2.0 * math.pi * g), math.cos(2.0 * math.pi * g)])


def build_obs(gyro_body_rps, gravity_body, command, policy_tick, joints_fw_deg_xgo, last_action):
    """The 35-float actor observation (float32), in the ONNX's input order.

    gyro_body_rps: (3,) rad/s, body frame, held last-good value while the IMU is frozen.
    gravity_body: (3,) from projected_gravity(), held likewise.
    command: (3,) from trained_command().
    policy_tick: policy steps since the last adopt (the sim's episode step counter).
    joints_fw_deg_xgo: (12,) the raw held read_motor() angles, xgo order, no interpolation (staleness is trained).
    last_action: (12,) the policy's previous raw output, sim order; zeros on the first tick after adopt.
    """
    obs = np.empty(OBS_DIM, dtype=np.float64)
    obs[OBS_SLOTS["base_ang_vel"]] = SIM_GYRO_AXES * np.asarray(gyro_body_rps, dtype=np.float64)
    obs[OBS_SLOTS["projected_gravity"]] = gravity_body
    obs[OBS_SLOTS["command"]] = command
    obs[OBS_SLOTS["phase"]] = phase(policy_tick, command)
    obs[OBS_SLOTS["joint_pos"]] = fw_to_sim_rad(joints_fw_deg_xgo) - DEFAULT_JOINT_POS_RAD  # like joint_pos_rel
    obs[OBS_SLOTS["actions"]] = last_action
    if not np.all(np.isfinite(obs)):
        raise ValueError(f"non-finite observation: {obs.tolist()}")
    return obs.astype(np.float32)


def joint_targets_fw_deg(action):
    """Policy output (12, sim order) -> joint targets (12, deg, xgo order), before the safety clamps."""
    a = np.asarray(action, dtype=np.float64)  # (12,) raw policy output, sim order
    if a.shape != (ACTION_DIM,) or not np.all(np.isfinite(a)):
        raise ValueError(f"bad action: {a.tolist()}")
    return sim_rad_to_fw(DEFAULT_JOINT_POS_RAD + ACTION_SCALE * a)  # the sim's JointPositionAction, then to fw


def default_pose_fw_deg():
    """The policy's default pose (action 0) as xgolib angles, xgo order: where the adopt ramp ends."""
    return sim_rad_to_fw(DEFAULT_JOINT_POS_RAD)
