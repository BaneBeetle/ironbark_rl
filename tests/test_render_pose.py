"""tools/render_pose.py: angle parsing, pose setting, and which side each view really shows."""

import math
import sys
from pathlib import Path

import mujoco
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import render_pose as rp  # noqa: E402


@pytest.fixture(scope="module")
def posed():
    model = rp.build_model()
    data = mujoco.MjData(model)
    rp.set_pose(model, data, rp.default_deg())
    return model, data


def test_parse_deg_accepts_short_and_full_names():
    assert rp.parse_deg(["fl_thigh=67.3", "br_calf_joint=-5"]) == {"fl_thigh_joint": 67.3, "br_calf_joint": -5.0}


@pytest.mark.parametrize("item", ["fl_knee=10", "xx_thigh=10", "fl_thigh"])
def test_parse_deg_rejects_bad_items(item):
    with pytest.raises(ValueError):
        rp.parse_deg([item])


def test_default_pose_is_the_mjcf_default():
    deg = rp.default_deg()
    assert set(deg) == set(rp.JOINTS)
    assert deg["fl_thigh_joint"] == pytest.approx(math.degrees(1.0)) and deg["fl_hip_joint"] == 0.0
    assert deg["bl_calf_joint"] == 0.0


def test_set_pose_puts_each_joint_at_its_angle():
    model = rp.build_model()
    data = mujoco.MjData(model)
    rp.set_pose(model, data, rp.default_deg() | {"fr_calf_joint": 20.0})
    assert data.qpos[model.jnt_qposadr[model.joint("fr_calf_joint").id]] == pytest.approx(math.radians(20.0))
    assert data.qpos[model.jnt_qposadr[model.joint("fl_calf_joint").id]] == 0.0


def test_set_pose_rejects_angles_outside_the_mjcf_range():
    model = rp.build_model()
    with pytest.raises(ValueError, match="outside the MJCF range"):
        rp.set_pose(model, mujoco.MjData(model), {"fl_hip_joint": 90.0})


def calf_pixels(model, seg):
    """{leg: (pixel count, mean column)} of each calf's geoms in a segmentation image."""
    out = {}
    for leg in rp.LEGS:
        ids = [g for g in range(model.ngeom) if model.body(model.geom_bodyid[g]).name == f"{leg}_calf"]
        mask = np.isin(seg[..., 0], ids)
        out[leg] = (int(mask.sum()), float(np.nonzero(mask)[1].mean()) if mask.any() else None)
    return out


def test_each_view_shows_the_side_it_names(posed):
    model, data = posed
    segs = rp.render(model, data, list(rp.VIEWS), height=240, width=320, segmentation=True)
    px = {view: calf_pixels(model, seg) for view, seg in segs.items()}
    # Side views: the near calves are seen, the far ones mostly hidden behind them.
    assert min(px["left"]["fl"][0], px["left"]["bl"][0]) > 3 * max(px["left"]["fr"][0], px["left"]["br"][0])
    assert min(px["right"]["fr"][0], px["right"]["br"][0]) > 3 * max(px["right"]["fl"][0], px["right"]["bl"][0])
    # From the left the dog faces image-left; from the right, image-right.
    assert px["left"]["fl"][1] < px["left"]["bl"][1] and px["right"]["fr"][1] > px["right"]["br"][1]
    # From the front the dog's left legs are on the image's right; from the back, on its left.
    assert px["front"]["fl"][1] > px["front"]["fr"][1] and px["back"]["bl"][1] < px["back"]["br"][1]


def test_main_writes_one_image_per_view_and_the_angles(tmp_path):
    assert rp.main(["--deg", "fl_thigh=67.3", "--views", "left", "front", "--out-dir", str(tmp_path),
                    "--height", "120", "--width", "160"]) == 0
    assert sorted(p.name for p in tmp_path.glob("*.png")) == ["fl_thigh+67.3_front.png", "fl_thigh+67.3_left.png"]
    meta = (tmp_path / "fl_thigh+67.3.json").read_text(encoding="utf-8")
    assert '"fl_thigh_joint": 67.3' in meta
