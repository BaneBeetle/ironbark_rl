"""M-3 + M-25 from an `imu-axes` probe log: the board's IMU axes vs. the sim's body frame, gyro unit and bias.

usage: python tools/imu_axes_report.py docs/measurements/joint_control_imu-axes_<date>.jsonl [--json]

What it measures (decisions.md §5):
- M-25: which board axis is body x (forward), y (left), z (up), with signs, from the accelerometer at level, nose
  down and left side down; and how the board's roll and pitch relate to body ZYX roll and pitch (the sim's
  projected_gravity convention). The gyro's axes are checked against the same map from the sign of the turn in
  each tilt and yaw step.
- M-3: the gyro unit, two ways: (a) the integrated z rate over each 90 deg table turn, (b) the slope of the gyro
  rate against the change of the board's own yaw between fresh blocks; and the gyro bias over the still stretch.

Body frame: x forward, y left, z up. Nose down is +pitch (about +y), left side down is -roll (about +x), counter-
clockwise from above is +yaw. At rest the accelerometer reads the specific force, +g up: level = (0, 0, +g).

Only fresh blocks count: read_imu() repeats the whole block for up to ~1 s (MEASURED_FACTS), so a repeated block
is dropped, and the integration bridges a freeze with a straight line between the fresh blocks either side.
The time base is the PC-side analysis of the Pi's logged perf_counter_ns around each read (logging only on the Pi).

Written by Claude (2026-12-30).
"""

import argparse
import json
import math
from pathlib import Path

import numpy as np

XGOLIB_G = 9.8  # xgolib's accel scale: int16 / 16384 * 9.8 (m/s^2)
XGOLIB_RPY_PER_DEG = 3.14 / 180  # xgolib's read_imu() roll/pitch/yaw: float deg / 180 * 3.14
HOLD_FRACTION = 1 / 3  # the last third of a hand-moved step is its hold
TURN_DEG = 90.0  # each yaw step is a 90 deg table turn, edge to edge
# step -> (body axis whose accel changes, sign of the change): nose down, body x reads -g sin(30); left side
# down (roll -30), body y reads g sin(-30). Both fall.
TILT_STEPS = {"nose_down": (0, -1.0), "left_down": (1, -1.0)}
GYRO_SIGN_STEPS = {"nose_down": (1, 1.0), "left_down": (0, -1.0), "yaw_ccw_90": (2, 1.0), "yaw_cw_90": (2, -1.0)}
UNITS = {"deg/s": math.pi / 180, "rad/s": 1.0}  # candidate meanings of xgolib's gyro value -> factor to rad/s
UNIT_MATCH_TOL = 0.15  # a unit "matches" if the measured factor is within 15 % of it
# "Step not done" guard: a tilt of ~9 deg or more (g sin 9 deg = 0.15 g). Level noise is a few hundredths of m/s^2,
# so this still tells a skipped step from a done one. Was 0.3 g (for ~30 deg tilts); lowered after Brian accepted
# the 2026-12-31 run with hand tilts of 19.2 and 11.6 deg ("Accept the run").
MIN_TILT_ACCEL_CHANGE = 0.15 * XGOLIB_G
# An int16 rail (+-32767/-32768 counts) at xgolib's scales: accel /16384 * 9.8, gyro /16.4 (2000 dps range).
ACCEL_RAIL = 32767 / 16384 * XGOLIB_G - 1e-3  # |accel| at or above this is a rail value, m/s^2
GYRO_RAIL = 32767 / 16.4 - 1e-2  # |gyro| at or above this is a rail value, xgolib units
# Most of a phase's fresh blocks on a rail: the sensor isn't answering (2026-12-31: 95 %; good logs: 0 %), so stop
# before blaming the tilts. Any value between those works; this is a report check, not a runtime threshold.
IMU_SATURATED_FRACTION = 0.5


def load(path):
    """{phase: [(t_s, block (9,))]} of the good read_imu() rows, in order; plus the header."""
    phases, header = {}, None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["type"] == "header":
            header = row
        if row["type"] != "imu" or row.get("call") != "read_imu":
            continue
        v = row["v"]
        if len(v) != 9:
            continue  # failed read: xgolib returns []
        phases.setdefault(row["phase"], []).append((0.5e-9 * (row["t0"] + row["t1"]), np.array(v, dtype=float)))
    return phases, header


def fresh(rows):
    """Drop repeated blocks (freezes) and exact-zero accel or gyro vectors (rejected reads)."""
    out, last = [], None
    for t, v in rows:
        if not np.any(v[0:3]) or not np.any(v[3:6]):
            continue
        if last is not None and np.array_equal(v, last):
            continue
        out.append((t, v))
        last = v
    return out


def railed_fraction(rows):
    """Share of blocks with any accel or gyro axis at an int16 rail (0.0 for no rows)."""
    if not rows:
        return 0.0
    v = np.array([b for _, b in rows])
    return float(np.mean([is_railed(b) for b in v]))


def is_railed(v):
    """Any accel or gyro axis of one block at an int16 rail."""
    return bool((np.abs(v[0:3]) >= ACCEL_RAIL).any() or (np.abs(v[3:6]) >= GYRO_RAIL).any())


def angle_deg(a, b):
    """Angle between two accel vectors, deg: the tilt between two holds, whatever the board axes."""
    c = float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))
    return math.degrees(math.acos(min(1.0, max(-1.0, c))))


def hold(rows):
    """Mean block over the last HOLD_FRACTION of a step's fresh reads."""
    tail = rows[int(len(rows) * (1 - HOLD_FRACTION)):]
    if not tail:
        raise ValueError("no fresh reads in a hold")
    return np.mean([v for _, v in tail], axis=0)


def axis_map(a_level, a_nose, a_left):
    """M with body = M @ board for accel (a signed permutation), from three rest poses. Raises if inconsistent."""
    m = np.zeros((3, 3))
    used = set()
    k = int(np.argmax(np.abs(a_level)))  # level: the axis that carries g is body z, +g up
    m[2, k] = math.copysign(1.0, a_level[k])
    used.add(k)
    for step, a in (("nose_down", a_nose), ("left_down", a_left)):
        body_axis, change_sign = TILT_STEPS[step]
        d = a - a_level
        k = int(np.argmax(np.abs(d)))
        if abs(d[k]) < MIN_TILT_ACCEL_CHANGE:
            raise ValueError(f"{step}: largest accel change {d[k]:+.2f} m/s^2, too small for a ~9 deg tilt: step not done?")
        if k in used:
            raise ValueError(f"{step}: board axis {k} already mapped: the tilts weren't about different axes")
        m[body_axis, k] = change_sign * math.copysign(1.0, d[k])  # body x falls nose down, body y falls left down
        used.add(k)
    return m


def integrate(rows, gyro_axis_vec, bias):
    """Integral of the bias-free gyro along one board direction over fresh reads (trapezoid), xgolib units x s."""
    if len(rows) < 2:
        return 0.0
    t = np.array([r[0] for r in rows])
    w = np.array([gyro_axis_vec @ (r[1][3:6] - bias) for r in rows])
    return float(np.sum(0.5 * (w[1:] + w[:-1]) * np.diff(t)))


def unit_name(factor):
    for name, f in UNITS.items():
        if abs(factor / f - 1) < UNIT_MATCH_TOL:
            return name
    return None


def rp_from_accel(f_body):
    """Body ZYX roll and pitch (deg) from the specific force at rest, f = -g * projected_gravity(r, p)."""
    fx, fy, fz = f_body
    return math.degrees(math.atan2(fy, fz)), math.degrees(math.atan2(-fx, math.hypot(fy, fz)))


def report(path):
    phases, header = load(path)
    need = ["still", "nose_down", "level_1", "left_down", "level_2", "yaw_ccw_90", "yaw_cw_90"]
    missing = [p for p in need if not phases.get(p)]
    if missing:
        raise ValueError(f"log has no reads for {missing}")
    raw_still = phases["still"]
    still = fresh(raw_still)
    f = {p: fresh(phases[p]) for p in need}
    railed = {p: railed_fraction(f[p]) for p in need}
    bad = {p: x for p, x in railed.items() if x > IMU_SATURATED_FRACTION}
    if bad:
        raise ValueError("IMU saturated (the sensor, not the tilts): fresh blocks with an axis at an int16 rail: "
                         + ", ".join(f"{p} {x:.0%}" for p, x in bad.items()) + ". Power-cycle hands-off and re-run.")
    f = {p: [(t, v) for t, v in f[p] if not is_railed(v)] for p in need}  # stray rail blocks out of every statistic
    still = f["still"]
    g_still = np.array([v[3:6] for _, v in still])
    # Median and MAD, not mean and SD: a good boot still has ~1.5 % junk blocks (2026-12-31: one gyro axis at
    # exactly 31.16 = 511 counts, accel like (-0.61, 0, 0)) that would pull both.
    bias = np.median(g_still, axis=0)  # xgolib gyro units, board axes
    gyro_sd = 1.4826 * np.median(np.abs(g_still - bias), axis=0)  # MAD -> SD for Gaussian noise
    a_level = hold(still)[0:3]
    a_nose, a_left = hold(f["nose_down"])[0:3], hold(f["left_down"])[0:3]
    m = axis_map(a_level, a_nose, a_left)
    out = {"file": str(path), "firmware": (header or {}).get("firmware"), "accel_to_body": m.astype(int).tolist(),
           "accel_map_right_handed": bool(round(np.linalg.det(m)) == 1),
           "railed_fraction": {p: round(x, 4) for p, x in railed.items()}}

    # The gyro's own map, from its turns alone. The accel can't stand in for it: on 2026-12-31 the accel read the
    # gravity vector in FLU while the gyro was forward-right-down. This is the map IMU_TO_BODY needs for the gyro.
    g_map = np.zeros((3, 3))
    for step in ("left_down", "nose_down", "yaw_ccw_90"):
        body_axis, expected = GYRO_SIGN_STEPS[step]
        per_board_axis = np.array([integrate(f[step], e, bias) for e in np.eye(3)])  # xgolib units x s
        k = int(np.argmax(np.abs(per_board_axis)))
        g_map[body_axis, k] = math.copysign(1.0, per_board_axis[k]) * expected
    out["gyro_to_body"] = g_map.astype(int).tolist()
    out["gyro_map_right_handed"] = bool(round(np.linalg.det(g_map)) == 1)

    # Do the accel and the gyro share one map? (Turning about each body axis, with the sign the accel map predicts.)
    gyro_signs = {}
    for step, (body_axis, expected) in GYRO_SIGN_STEPS.items():
        angle = integrate(f[step], m[body_axis], bias)  # along the board direction the accel map calls body_axis
        gyro_signs[step] = {"integral_xgolib_units_s": round(angle, 3), "expected_sign": expected,
                            "agrees": bool(math.copysign(1.0, angle) == expected)}
    out["gyro_axes_same_as_accel"] = all(g["agrees"] for g in gyro_signs.values())
    out["gyro_turns"] = gyro_signs

    # M-3 (a): 90 deg turns against the integrated z rate.
    turn_factors = [math.radians(TURN_DEG) / abs(gyro_signs[s]["integral_xgolib_units_s"]) for s in ("yaw_ccw_90", "yaw_cw_90")]
    # M-3 (b): gyro z rate against the change of the board's own yaw between fresh blocks, during the turns.
    rates, dyaws = [], []
    for step in ("yaw_ccw_90", "yaw_cw_90"):
        rows = f[step]
        for (t0, v0), (t1, v1) in zip(rows, rows[1:]):
            dt = t1 - t0
            if dt <= 0:
                continue
            dyaw = (v1[8] - v0[8]) / XGOLIB_RPY_PER_DEG  # deg, board yaw
            dyaw = (dyaw + 180.0) % 360.0 - 180.0  # unwrap a single step
            rates.append(g_map[2] @ (0.5 * (v0[3:6] + v1[3:6]) - bias))
            dyaws.append(math.radians(dyaw) / dt)  # rad/s from the board's own yaw
    rates, dyaws = np.array(rates), np.array(dyaws)
    slope = float(dyaws @ rates / (rates @ rates)) if len(rates) else float("nan")  # rad/s per xgolib unit
    out["gyro_unit"] = {
        "factor_to_rps_from_turns": [round(x, 5) for x in turn_factors],
        "factor_to_rps_from_board_yaw": round(abs(slope), 5),
        "board_yaw_sign": int(math.copysign(1, slope)),  # +1: the board's yaw grows counter-clockwise, like body z
        "unit_from_turns": unit_name(float(np.mean(turn_factors))),
        "unit_from_board_yaw": unit_name(abs(slope)),
        "deg_per_s_factor": round(math.pi / 180, 5),
    }
    factor = float(np.mean(turn_factors))
    out["gyro_bias_rps_body"] = [round(float(x), 5) for x in (g_map @ bias) * factor]
    out["gyro_noise_sd_rps_body"] = [round(float(x), 5) for x in np.abs(g_map) @ gyro_sd * factor]

    # M-25: the board's roll and pitch vs. body ZYX roll and pitch (from the accel at each hold).
    level_ref = hold(still)
    out["tilt_from_still_deg"] = {p: round(angle_deg(hold(f[p])[0:3], level_ref[0:3]), 1)
                                  for p in ("nose_down", "level_1", "left_down", "level_2")}
    rp = {}
    for step in ("nose_down", "left_down"):
        blk = hold(f[step])
        body_roll, body_pitch = rp_from_accel(m @ blk[0:3])
        board_roll, board_pitch = blk[6] / XGOLIB_RPY_PER_DEG, blk[7] / XGOLIB_RPY_PER_DEG
        # Relative to the still stretch: removes any mounting offset. Not level_1/level_2: hand-placed, and on
        # 2026-12-31 level_1 was still ~10 deg nose down when Enter was pressed.
        board_roll -= level_ref[6] / XGOLIB_RPY_PER_DEG
        board_pitch -= level_ref[7] / XGOLIB_RPY_PER_DEG
        rp[step] = {"body_roll_deg": round(body_roll, 1), "body_pitch_deg": round(body_pitch, 1),
                    "board_roll_deg": round(board_roll, 1), "board_pitch_deg": round(board_pitch, 1)}
    nose, left = rp["nose_down"], rp["left_down"]
    pitch_src = "board_pitch_deg" if abs(nose["board_pitch_deg"]) >= abs(nose["board_roll_deg"]) else "board_roll_deg"
    roll_src = "board_roll_deg" if abs(left["board_roll_deg"]) >= abs(left["board_pitch_deg"]) else "board_pitch_deg"
    out["roll_pitch"] = {
        "holds": rp,
        "body_pitch_is": f"{'+' if nose[pitch_src] * nose['body_pitch_deg'] > 0 else '-'}{pitch_src[:-4]}",
        "body_roll_is": f"{'+' if left[roll_src] * left['body_roll_deg'] > 0 else '-'}{roll_src[:-4]}",
        "pitch_ratio": round(nose[pitch_src] / nose["body_pitch_deg"], 3) if nose["body_pitch_deg"] else None,
        "roll_ratio": round(left[roll_src] / left["body_roll_deg"], 3) if left["body_roll_deg"] else None,
    }
    out["freezes"] = {"still_reads": len(raw_still), "still_fresh": len(still),
                      "repeat_fraction": round(1 - len(still) / max(1, len(raw_still)), 3)}
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("log", type=Path)
    p.add_argument("--json", action="store_true", help="print the whole result as JSON")
    args = p.parse_args()
    r = report(args.log)
    if args.json:
        print(json.dumps(r, indent=1))
        return
    print(f"accel -> body (body = M @ board): {r['accel_to_body']}  right-handed: {r['accel_map_right_handed']}")
    print(f"gyro -> body (body = M @ board): {r['gyro_to_body']}  right-handed: {r['gyro_map_right_handed']}")
    print(f"gyro axes same as accel: {r['gyro_axes_same_as_accel']}")
    u = r["gyro_unit"]
    print(f"gyro unit: turns {u['factor_to_rps_from_turns']} -> {u['unit_from_turns']}; "
          f"board yaw {u['factor_to_rps_from_board_yaw']} -> {u['unit_from_board_yaw']} (deg/s = {u['deg_per_s_factor']})")
    print(f"gyro bias (rad/s, body): {r['gyro_bias_rps_body']}  noise sd: {r['gyro_noise_sd_rps_body']}")
    rp = r["roll_pitch"]
    print(f"body pitch = {rp['body_pitch_is']} (ratio {rp['pitch_ratio']}); body roll = {rp['body_roll_is']} "
          f"(ratio {rp['roll_ratio']})")
    print(f"still: {r['freezes']}")
    print(f"railed fraction per phase: {r['railed_fraction']}")
    print(f"tilt of each hold from the still stretch (deg): {r['tilt_from_still_deg']}")


if __name__ == "__main__":
    main()
