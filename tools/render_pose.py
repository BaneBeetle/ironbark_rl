"""Render the S2 sim at given joint angles, to compare against photos of the real dog (zero offsets).

  python tools/render_pose.py                                  # the MJCF default pose (thigh 1.0 rad, hip and calf 0)
  python tools/render_pose.py --deg fl_thigh=67.3 fl_calf=10   # change joints from the default pose
  python tools/render_pose.py --deg fl_thigh=67.3 --name boot_guess --views left front

Brian, 2026-11-09: zero offsets come from photos of the boot pose and of each joint held at +10 deg
(probe `map --hold`), compared against sim renders at the matching angles. This tool is the render half.

Angles are sim joint angles in degrees, in the MJCF's own convention: thigh and calf turn about -y,
hips about +x on the left legs and -x on the right ones. Kinematics only: the base is fixed in the air
and nothing is simulated, so every joint sits exactly at its angle. Views are orthographic (no
perspective), so a link's angle reads the same anywhere in the frame. Images and a JSON of the angles
go to IRONBARK_RUNS/renders (outside the repo).
"""

import argparse
import json
import math
import re
import sys
from pathlib import Path

import mujoco
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from ironbark_rl.assets.s2 import S2_INIT_STATE, get_s2_spec
from ironbark_rl.runs import RUNS_DIR

RENDER_DIR = RUNS_DIR / "renders"
LEGS = ("fl", "fr", "br", "bl")
PARTS = ("hip", "thigh", "calf")
JOINTS = tuple(f"{leg}_{part}_joint" for leg in LEGS for part in PARTS)  # sim joint order, s2_joint_map.py
BASE_HEIGHT_M = 0.20  # S2_INIT_STATE's spawn height; any height works, nothing touches the ground
# Camera azimuth (deg) per view, elevation 0. MuJoCo's free camera looks along (cos az, sin az, 0), so it
# sits on the opposite side: az -90 looks along -y from the dog's left (+y). The dog faces +x.
# Checked by segmentation in tests/test_render_pose.py.
VIEWS = {"left": -90.0, "right": 90.0, "front": 180.0, "back": 0.0}
VIEW_HEIGHT_M = 0.30  # orthographic frame height: the ~25 cm dog with its legs fits with a margin
CAMERA_DISTANCE_M = 1.0  # outside the dog; with an orthographic camera it doesn't change the scale
FRAME_HEIGHT, FRAME_WIDTH = 720, 960
LABEL_FONT_PX = 22
LABEL_MARGIN_PX = 12


def joint_name(short: str) -> str:
    """'fl_thigh' or 'fl_thigh_joint' -> 'fl_thigh_joint'."""
    name = short if short.endswith("_joint") else f"{short}_joint"
    if name not in JOINTS:
        raise ValueError(f"unknown joint {short!r}: use <leg>_<part> with legs {LEGS} and parts {PARTS}")
    return name


def parse_deg(items: list[str]) -> dict[str, float]:
    """['fl_thigh=67.3', 'fl_calf=10'] -> {'fl_thigh_joint': 67.3, 'fl_calf_joint': 10.0}."""
    out = {}
    for item in items:
        short, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"{item!r}: expected <leg>_<part>=<deg>, e.g. fl_thigh=67.3")
        out[joint_name(short.strip())] = float(value)
    return out


def default_deg() -> dict[str, float]:
    """The MJCF default pose (S2_INIT_STATE, a Mini2S placeholder) in sim degrees, per joint."""
    pose = {}
    for name in JOINTS:
        rad = [v for pattern, v in S2_INIT_STATE.joint_pos.items() if re.fullmatch(pattern, name)]
        if len(rad) != 1:
            raise ValueError(f"{name}: {len(rad)} S2_INIT_STATE patterns match, expected 1")
        pose[name] = math.degrees(rad[0])
    return pose


def build_model() -> mujoco.MjModel:
    model = get_s2_spec().compile()
    model.vis.global_.orthographic = 1
    model.vis.global_.fovy = VIEW_HEIGHT_M  # orthographic: the frame height in metres, not an angle
    model.vis.headlight.ambient[:] = 0.5
    model.vis.headlight.diffuse[:] = 0.6
    return model


def set_pose(model: mujoco.MjModel, data: mujoco.MjData, deg: dict[str, float]) -> None:
    """Base fixed upright at BASE_HEIGHT_M, every leg joint at its angle; forward kinematics only."""
    for name, value in deg.items():
        jid = model.joint(name).id
        lo, hi = np.degrees(model.jnt_range[jid])
        if model.jnt_limited[jid] and not lo <= value <= hi:
            raise ValueError(f"{name} = {value:g} deg is outside the MJCF range [{lo:.1f}, {hi:.1f}]")
        data.qpos[model.jnt_qposadr[jid]] = math.radians(value)
    base = model.joint("floating_base").id
    adr = model.jnt_qposadr[base]
    data.qpos[adr:adr + 7] = [0.0, 0.0, BASE_HEIGHT_M, 1.0, 0.0, 0.0, 0.0]
    mujoco.mj_forward(model, data)


def render(model: mujoco.MjModel, data: mujoco.MjData, views, height=FRAME_HEIGHT, width=FRAME_WIDTH,
           segmentation=False):
    """{view: (height, width, 3) uint8}, each an orthographic camera on the base's centre.

    segmentation=True returns geom ids in channel 0 instead of colours (-1 where nothing is drawn).
    """
    model.vis.global_.offheight = max(model.vis.global_.offheight, height)  # the offscreen buffer must fit the frame
    model.vis.global_.offwidth = max(model.vis.global_.offwidth, width)
    cam = mujoco.MjvCamera()
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.lookat[:] = data.xpos[model.body("base").id]
    cam.distance = CAMERA_DISTANCE_M
    cam.elevation = 0.0
    option = mujoco.MjvOption()
    option.sitegroup[2] = 0  # hide the payload marker spheres (s2.py, visual only): they float above the body
    images = {}
    with mujoco.Renderer(model, height, width) as renderer:
        if segmentation:
            renderer.enable_segmentation_rendering()
        for view in views:
            cam.azimuth = VIEWS[view]
            renderer.update_scene(data, camera=cam, scene_option=option)
            images[view] = renderer.render().copy()
    return images


def _font() -> ImageFont.ImageFont:
    for name in ("arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, LABEL_FONT_PX)
        except OSError:
            continue
    return ImageFont.load_default()


def label(image: np.ndarray, lines: list[str]) -> Image.Image:
    img = Image.fromarray(image)
    draw, font = ImageDraw.Draw(img), _font()
    y = LABEL_MARGIN_PX
    for line in lines:
        draw.text((LABEL_MARGIN_PX, y), line, fill=(255, 255, 255), font=font)
        y += LABEL_FONT_PX + 4
    return img


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Render the S2 sim at given joint angles (sim degrees).")
    p.add_argument("--deg", nargs="*", default=[], help="<leg>_<part>=<deg>, changed from the MJCF default pose")
    p.add_argument("--views", nargs="+", choices=list(VIEWS), default=list(VIEWS))
    p.add_argument("--name", default=None, help="file name stem (default: the changed joints)")
    p.add_argument("--out-dir", type=Path, default=RENDER_DIR)
    p.add_argument("--height", type=int, default=FRAME_HEIGHT)
    p.add_argument("--width", type=int, default=FRAME_WIDTH)
    args = p.parse_args(argv)
    try:
        changed = parse_deg(args.deg)
    except ValueError as e:
        p.error(str(e))
    deg = default_deg() | changed
    model = build_model()
    data = mujoco.MjData(model)
    try:
        set_pose(model, data, deg)
    except ValueError as e:
        p.error(str(e))
    images = render(model, data, args.views, args.height, args.width)
    stem = args.name or ("default" if not changed else "_".join(f"{n[:-6]}{v:+g}" for n, v in changed.items()))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    caption = [", ".join(f"{n[:-6]} {v:g}" for n, v in changed.items()) or "MJCF default pose", "sim deg; others default"]
    for view, image in images.items():
        out = args.out_dir / f"{stem}_{view}.png"
        label(image, [f"{view} view"] + caption).save(out)
        print(f"saved {out}")
    meta = {"sim_deg": {n: round(v, 3) for n, v in deg.items()}, "changed": changed, "views": args.views,
            "orthographic_frame_height_m": VIEW_HEIGHT_M}
    (args.out_dir / f"{stem}.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
