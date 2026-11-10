"""Thigh and calf zero offsets from Brian's boot-pose side photos: a 3D camera fit against the sim's kinematics.

Brian, 2026-11-09: measure the offsets from the boot photos against the body line ("Yes, body line"). The body
line here is the line through the front and rear hip-pitch screws (the thigh joint axes), which the MJCF puts at
the same height, so every angle is relative to the body, not to gravity.

Why a 3D fit and not angles read off the photo: the phone was ~31 cm from the dog (26 mm-equivalent lens), so the
foot (~16 mm deeper than the screws) and the far end of the leg plane shift by tens of pixels. Read flat, the two
front calves came out ~20 % shorter than the rear ones on both sides, which identical parts can't be.

Model, per side photo: a pinhole camera (principal point at the image centre, square pixels, focal length from a
35 mm-equivalent value, shared by both photos) at an unknown pose (6 numbers). Features per near leg, in the
MJCF: H = hip-pitch screw (thigh body origin), K = knee screw (calf body origin), both SCREW_MM outward of the
link's outer face; F = the foot's round-end centre (foot site), FOOT_OUT_MM outward, fitted. Unknowns: 2 poses,
thigh and calf of all four legs (sim degrees), FOOT_OUT_MM: 21 numbers from 24 pixel coordinates. The focal
length is scanned; the fit's error is smallest at 26 mm, the iPhone main camera's focal length.

Offset = firmware - sim (thigh and calf sign +1, s2_joint_map.XGO_SIGN), using the boot readback logged by the
probe's boot_photo phase. The photos themselves have no readback: they were taken before that run (see
BOOT_READBACK).

  python tools/photo_offsets.py                 # scan the focal length, then offsets at the best one
  python tools/photo_offsets.py --f35 26 --noise 2
  python tools/photo_offsets.py --refine        # re-measure the pixel points from the photos first

Hips are held at 0 here. The hip screw sits ~50 mm outboard of the hip axis, so a hip roll moves it up or down.
The same hip angle on all four legs changes nothing (< 0.05 deg), but a 3 deg difference between a side's front
and rear hips biases that side's angles by up to ~1.8 deg and raises the fit error to ~1 px (tests).
"""

import argparse
import math
import sys

import mujoco
import numpy as np
from PIL import Image
from scipy import ndimage as ndi
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from ironbark_rl.assets.s2 import get_s2_spec
from ironbark_rl.runs import RUNS_DIR

PHOTO_DIR = RUNS_DIR / "photos" / "map_hold" / "prerun_boot_20261109"  # Brian's four boot photos (outside the repo)
LEGS = ("fl", "fr", "br", "bl")
OUTWARD = {"fl": 1.0, "bl": 1.0, "fr": -1.0, "br": -1.0}  # +y is the dog's left
# Firmware degrees (thigh, calf) at the map --hold run's boot_photo phase (joint_control_map_20261110-004750.jsonl).
# Assumes the dog wasn't power-cycled between the photos and that run. Across 13 Phase 1 runs the start pose of a
# single joint varied by sd 0.0-0.9 deg, so a different boot adds about that much.
BOOT_READBACK = {"fl": (40.0, 19.27), "fr": (40.0, 18.76), "br": (46.86, 19.78), "bl": (45.61, 20.29)}
SCREW_MM = 3.0  # screw head above the link's outer face; only its difference to FOOT_OUT_MM matters (the fit absorbs it)
SENSOR_SHORT_SIDE_MM = 25.96  # 35 mm-equivalent 4:3 frame (same diagonal as 36 x 24): portrait width maps to this
F35_SCAN_MM = (20.0, 24.0, 26.0, 28.0, 35.0)
# Pixel points (x, y) in the original photos: hip screw, knee screw, foot centre. Screws: circle fit to the head
# (screw_centre); feet: circle fit to the round end's outline (foot_centre). Each checked by eye on a zoomed overlay.
PHOTOS = {
    "1_boot_left.jpg": {"fl": [(205.0, 928.0), (541.3, 1317.1), (313.4, 1757.1)],
                        "bl": [(1480.7, 940.5), (1786.3, 1318.2), (1433.5, 1766.5)]},
    "3_boot_right.jpg": {"fr": [(1175.9, 789.7), (937.6, 1045.6), (1094.4, 1332.5)],
                         "br": [(301.4, 780.3), (98.6, 1017.6), (336.5, 1305.4)]},
}
SIZES = {"1_boot_left.jpg": (1932, 2576), "3_boot_right.jpg": (1512, 2016)}
# Camera axes in the base frame for the start guess: x right, y down, z along the view. Left photo: from +y.
START_ROTATION = {"1_boot_left.jpg": np.array([[-1, 0, 0], [0, 0, -1], [0, -1, 0]], float),
                  "3_boot_right.jpg": np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0]], float)}
START_ANGLES_DEG = (40.0, 15.0)  # thigh, calf: roughly the boot pose
FOOT_OUT_BOUNDS_MM = (-5.0, 30.0)  # the foot circle sits within the foot's width


class Legs:
    """MJCF forward kinematics for the photo features, in mm in the base frame."""

    def __init__(self):
        self.model = get_s2_spec().compile()
        self.data = mujoco.MjData(self.model)

    def features(self, angles: dict, foot_out_mm: float, hips: dict | None = None) -> dict:
        """angles {leg: (thigh, calf)} sim deg -> {leg: (3, 3) array of H, K, F}."""
        m, d = self.model, self.data
        d.qpos[:] = 0.0
        d.qpos[3] = 1.0  # identity base orientation
        for leg in LEGS:
            values = {"thigh": angles[leg][0], "calf": angles[leg][1], "hip": (hips or {}).get(leg, 0.0)}
            for part, deg in values.items():
                d.qpos[m.jnt_qposadr[m.joint(f"{leg}_{part}_joint").id]] = math.radians(deg)
        mujoco.mj_kinematics(m, d)
        base = d.xpos[m.body("base").id]
        out = {}
        for leg in LEGS:
            side = np.array([0.0, OUTWARD[leg], 0.0])
            hip_screw = (d.xpos[m.body(f"{leg}_thigh").id] - base) * 1000 + side * SCREW_MM
            knee_screw = (d.xpos[m.body(f"{leg}_calf").id] - base) * 1000 + side * SCREW_MM
            foot = (d.site_xpos[m.site(leg).id] - base) * 1000 + side * foot_out_mm
            out[leg] = np.array([hip_screw, knee_screw, foot])
        return out


def focal_px(f35_mm: float, width_px: int) -> float:
    return f35_mm / SENSOR_SHORT_SIDE_MM * width_px


def project(points_mm: np.ndarray, rotvec: np.ndarray, t_mm: np.ndarray, f_px: float, size) -> np.ndarray:
    """(n, 3) base-frame points -> (n, 2) pixels. Camera point = R @ X + t."""
    cam = points_mm @ Rotation.from_rotvec(rotvec).as_matrix().T + t_mm
    return np.c_[f_px * cam[:, 0] / cam[:, 2] + size[0] / 2, f_px * cam[:, 1] / cam[:, 2] + size[1] / 2]


def unpack(p: np.ndarray, photos: list[str]):
    poses = {name: (p[6 * i:6 * i + 3], p[6 * i + 3:6 * i + 6]) for i, name in enumerate(photos)}
    k = 6 * len(photos)
    angles = {leg: (p[k + 2 * i], p[k + 2 * i + 1]) for i, leg in enumerate(LEGS)}
    return poses, angles, p[k + 8]


def start_guess(photos: dict, sizes: dict, f35_mm: float, rotations: dict) -> np.ndarray:
    p = []
    for name, legs in photos.items():
        R = rotations[name]
        hips = [np.array(pts[0]) for pts in legs.values()]
        distance = focal_px(f35_mm, sizes[name][0]) * 150.0 / np.linalg.norm(hips[0] - hips[1])  # 150 mm hip spacing
        centre = -R[2] * (distance + 72.0) + np.array([-45.0, 0.0, -60.0])  # behind the image plane, roughly mid-dog
        p += [*Rotation.from_matrix(R).as_rotvec(), *(-R @ centre)]
    for _ in LEGS:
        p += list(START_ANGLES_DEG)
    return np.array(p + [10.0])


def fit(legs_model: Legs, photos: dict = PHOTOS, sizes: dict = SIZES, f35_mm: float = 26.0,
        rotations: dict = START_ROTATION):
    """Least-squares fit. Returns (angles {leg: (thigh, calf)}, foot_out_mm, rms_px, poses)."""
    names = list(photos)

    def residuals(p):
        poses, angles, foot_out = unpack(p, names)
        feats = legs_model.features(angles, foot_out)
        r = []
        for name in names:
            rotvec, t = poses[name]
            for leg, pts in photos[name].items():
                r.append((project(feats[leg], rotvec, t, focal_px(f35_mm, sizes[name][0]), sizes[name])
                          - np.asarray(pts)).ravel())
        return np.concatenate(r)

    p0 = start_guess(photos, sizes, f35_mm, rotations)
    lo, hi = np.full(p0.size, -np.inf), np.full(p0.size, np.inf)
    lo[-1], hi[-1] = FOOT_OUT_BOUNDS_MM
    sol = least_squares(residuals, p0, bounds=(lo, hi), x_scale="jac")
    poses, angles, foot_out = unpack(sol.x, names)
    rms = float(np.sqrt((sol.fun.reshape(-1, 2) ** 2).sum(1).mean()))
    return angles, float(foot_out), rms, poses


def offsets(angles: dict, readback: dict = BOOT_READBACK) -> dict:
    """{leg: (thigh, calf)} firmware - sim, deg (sign +1 for both)."""
    return {leg: (readback[leg][0] - angles[leg][0], readback[leg][1] - angles[leg][1]) for leg in angles}


# --- re-measuring the pixel points (--refine) ---------------------------------------------------------------

def _otsu(values: np.ndarray) -> float:
    hist, edges = np.histogram(values, 256)
    centres = (edges[:-1] + edges[1:]) / 2
    w, mu = np.cumsum(hist), np.cumsum(hist * centres)
    with np.errstate(divide="ignore", invalid="ignore"):
        between = (mu[-1] * w - mu * w[-1]) ** 2 / (w * (w[-1] - w))
    return centres[np.nanargmax(between)]


def _circle(x: np.ndarray, y: np.ndarray):
    a, b, c = np.linalg.lstsq(np.c_[x, y, np.ones_like(x)], x ** 2 + y ** 2, rcond=None)[0]
    return a / 2, b / 2, math.sqrt(c + (a / 2) ** 2 + (b / 2) ** 2)


def screw_centre(gray: np.ndarray, guess, r: int = 30):
    """Centre of the silver screw head nearest the guess: Otsu threshold, fill the recess, circle-fit the outline."""
    xi, yi = (int(round(v)) for v in guess)
    win = ndi.gaussian_filter(gray[yi - r:yi + r + 1, xi - r:xi + r + 1], 1.0)
    mask = ndi.binary_opening(ndi.binary_fill_holes(win > _otsu(win)), iterations=2)
    labels, n = ndi.label(mask)
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    best = min(range(1, n + 1), key=lambda k: np.hypot(xx[labels == k].mean(), yy[labels == k].mean()))
    comp = labels == best
    ey, ex = np.nonzero(comp & ~ndi.binary_erosion(comp))
    cx, cy, _ = _circle(ex.astype(float), ey.astype(float))
    return cx + xi - r, cy + yi - r


def foot_centre(gray: np.ndarray, guess, r: float, a0: float, a1: float, rays: int = 60):
    """Centre of the foot's round end: strongest dark-to-light step along rays at a0..a1 deg, robust circle fit."""
    g = ndi.gaussian_filter(gray, 1.2)
    pts = []
    for a in np.radians(np.linspace(a0, a1, rays)):
        t = np.linspace(0.6 * r, 1.6 * r, 200)
        x, y = guess[0] + t * np.cos(a), guess[1] + t * np.sin(a)
        step = np.diff(ndi.map_coordinates(g, [y, x], order=1))
        i = step.argmax()
        pts.append((x[i], y[i], step[i]))
    P = np.array(pts)
    P = P[P[:, 2] > 0.25 * P[:, 2].max()]
    x, y = P[:, 0], P[:, 1]
    for _ in range(4):
        cx, cy, cr = _circle(x, y)
        res = np.hypot(x - cx, y - cy) - cr
        keep = np.abs(res) < 2.5 * (1.4826 * np.median(np.abs(res)) + 0.5)
        x, y = x[keep], y[keep]
    return _circle(x, y)[:2]


# Foot outline search: (radius px, ray angles deg) per photo; the round end faces away from the knee.
FOOT_SEARCH = {"1_boot_left.jpg": (70.0, 60.0, 250.0), "3_boot_right.jpg": (52.0, -60.0, 130.0)}


def refine(photos: dict = PHOTOS) -> dict:
    out = {}
    for name, legs in photos.items():
        gray = np.asarray(Image.open(PHOTO_DIR / name).convert("L"), dtype=float)
        r, a0, a1 = FOOT_SEARCH[name]
        out[name] = {leg: [screw_centre(gray, pts[0]), screw_centre(gray, pts[1]), foot_centre(gray, pts[2], r, a0, a1)]
                     for leg, pts in legs.items()}
    return out


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Thigh/calf zero offsets from the boot side photos (3D camera fit).")
    p.add_argument("--f35", type=float, nargs="+", default=list(F35_SCAN_MM), help="35 mm-equivalent focal lengths")
    p.add_argument("--noise", type=float, default=0.0, help="re-fit with this much pixel noise (sd), 40 draws")
    p.add_argument("--refine", action="store_true", help="re-measure the pixel points from the photos first")
    args = p.parse_args(argv)
    photos = refine() if args.refine else PHOTOS
    if args.refine:
        for name, legs in photos.items():
            for leg, pts in legs.items():
                print(f"{name} {leg}: " + "  ".join(f"({x:.1f}, {y:.1f})" for x, y in pts))
    legs_model = Legs()
    results = []
    for f35 in args.f35:
        angles, foot_out, rms, _ = fit(legs_model, photos, f35_mm=f35)
        results.append((rms, f35, angles))
        off = offsets(angles)
        print(f"f35 {f35:5.1f} mm  rms {rms:5.2f} px  foot {foot_out:+5.1f} mm | "
              + "  ".join(f"{leg} {off[leg][0]:+5.2f} / {off[leg][1]:+5.2f}" for leg in LEGS))
    rms, f35, angles = min(results)
    off = offsets(angles)
    print(f"\nbest f35 {f35:g} mm (rms {rms:.2f} px). Offsets, firmware - sim, deg (thigh / calf):")
    for leg in LEGS:
        print(f"  {leg}: sim {angles[leg][0]:6.2f} / {angles[leg][1]:6.2f}   firmware {BOOT_READBACK[leg][0]:6.2f} / "
              f"{BOOT_READBACK[leg][1]:6.2f}   offset {off[leg][0]:+5.2f} / {off[leg][1]:+5.2f}")
    if args.noise > 0:
        rng = np.random.default_rng(0)
        draws = []
        for _ in range(40):
            noisy = {n: {leg: [tuple(np.add(pt, rng.normal(0, args.noise, 2))) for pt in pts] for leg, pts in legs.items()}
                     for n, legs in photos.items()}
            draws.append(offsets(fit(legs_model, noisy, f35_mm=f35)[0]))
        print(f"sd over 40 draws of {args.noise:g} px noise: " + "  ".join(
            f"{leg} {np.std([d[leg][0] for d in draws]):.2f} / {np.std([d[leg][1] for d in draws]):.2f}" for leg in LEGS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
