"""How the board's own roll/pitch (what the Pi feeds projected_gravity) compares with the accel and the gyro.

usage: python tools/imu_board_angles.py docs/measurements/joint_control_imu-axes_<date>.jsonl

From an `imu-axes` log, fresh blocks only (repeats dropped), rail and junk blocks dropped (|a| outside 0.5-1.5 g):
- at rest (the still stretch): spread of board roll/pitch vs accel-derived roll/pitch, and the board's spikes;
- over the tilt steps: lag of board pitch/roll behind accel-derived angles and behind the integrated gyro
  (cross-correlation peak). Accel and board angles come in the same block and a freeze repeats the whole block,
  so freezes can't make a lag between them.

Frames as measured on 2026-12-31: accel = gravity vector in body FLU, gyro body = diag(+1, -1, -1) @ board.

Written by Claude (2026-12-31).
"""

import argparse
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import imu_axes_report as rep  # noqa: E402

RPY, G = rep.XGOLIB_RPY_PER_DEG, rep.XGOLIB_G
GYRO_TO_BODY = np.diag([1.0, -1.0, -1.0])  # measured 2026-12-31 (imu-axes 214218)
SPIKE_DEG = 5.0  # a board angle this far from its at-rest median counts as a spike
MAX_LAG_S, GRID_S = 1.5, 0.005  # cross-correlation search range and resampling step


def clean(rows):
    return [(t, v) for t, v in rep.fresh(rows) if not rep.is_railed(v) and 0.5 * G < np.linalg.norm(v[0:3]) < 1.5 * G]


def angles(V):
    """(accel roll, accel pitch, board roll, board pitch), deg. Accel is the gravity vector in FLU."""
    a = V[:, 0:3]
    return (np.degrees(np.arctan2(-a[:, 1], -a[:, 2])), np.degrees(np.arctan2(a[:, 0], np.hypot(a[:, 1], a[:, 2]))),
            V[:, 6] / RPY, V[:, 7] / RPY)


def lag_s(t, ref, sig):
    """(lag of sig behind ref in s, peak correlation), on a uniform grid."""
    g = np.arange(t[0], t[-1], GRID_S)
    r, s = np.interp(g, t, ref), np.interp(g, t, sig)
    r, s = r - r.mean(), s - s.mean()
    best = (0.0, -2.0)
    for k in range(-int(MAX_LAG_S / GRID_S), int(MAX_LAG_S / GRID_S) + 1):
        a, b = (r[:len(r) - k], s[k:]) if k >= 0 else (r[-k:], s[:len(s) + k])
        c = float(np.dot(a, b) / len(a) / (r.std() * s.std()))
        if c > best[1]:
            best = (k * GRID_S, c)
    return best


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("log", type=Path)
    args = p.parse_args()
    phases, _ = rep.load(args.log)
    still = clean(phases["still"])
    V = np.array([v for _, v in still])
    ar, ap, br, bp = angles(V)
    print(f"at rest ({len(V)} fresh clean blocks):")
    for name, x in (("board roll", br), ("board pitch", bp), ("accel roll", ar), ("accel pitch", ap)):
        dev = np.abs(x - np.median(x))
        print(f"  {name:11s} median {np.median(x):+5.1f}  p1/p99 {np.percentile(x, 1):+6.1f}/{np.percentile(x, 99):+6.1f}"
              f"  > {SPIKE_DEG:g} deg off: {np.mean(dev > SPIKE_DEG):5.1%}")
    bias = np.median(V[:, 3:6], axis=0)
    for label, names, k_acc, k_brd, k_gyr in (("pitch", ("nose_down", "level_1", "left_down"), 1, 3, 1),
                                             ("roll", ("left_down", "level_2", "yaw_ccw_90"), 0, 2, 0)):
        rows = [r for n in names for r in clean(phases[n])]
        t = np.array([r[0] for r in rows])
        W = np.array([r[1] for r in rows])
        acc, brd = angles(W)[k_acc], angles(W)[k_brd]
        w = (W[:, 3:6] - bias) @ GYRO_TO_BODY.T  # body, deg/s
        gyr = np.concatenate([[0.0], np.cumsum(0.5 * (w[1:, k_gyr] + w[:-1, k_gyr]) * np.diff(t))])
        gyr += acc[:20].mean() - gyr[:20].mean()
        for name, ref, sig in (("board behind accel", acc, brd), ("board behind gyro", gyr, brd),
                               ("accel behind gyro", gyr, acc)):
            lag, c = lag_s(t, ref, sig)
            print(f"  {label}: {name:18s} {1e3 * lag:+5.0f} ms  (peak r {c:.3f})")


if __name__ == "__main__":
    main()
