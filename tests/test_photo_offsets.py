"""tools/photo_offsets.py: the 3D fit recovers known joint angles from synthetic photos of the sim."""

import sys
from pathlib import Path

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import photo_offsets as po  # noqa: E402


@pytest.fixture(scope="module")
def legs():
    return po.Legs()


def synthetic_photos(legs, angles, foot_out, f35):
    """Project the sim's features through two cameras ~31 cm out, a few degrees off square, like Brian's photos."""
    feats = legs.features(angles, foot_out)
    photos = {}
    tilt = {"1_boot_left.jpg": (4.0, -3.0, 1.0), "3_boot_right.jpg": (-5.0, 2.0, -1.5)}
    for name, R0 in po.START_ROTATION.items():
        R = Rotation.from_euler("xyz", tilt[name], degrees=True).as_matrix() @ R0
        centre = -R[2] * 380.0 + np.array([-45.0, 0.0, -50.0])
        rotvec, t = Rotation.from_matrix(R).as_rotvec(), -R @ centre
        near = ("fl", "bl") if name.startswith("1") else ("fr", "br")
        f_px = po.focal_px(f35, po.SIZES[name][0])
        photos[name] = {leg: [tuple(p) for p in po.project(feats[leg], rotvec, t, f_px, po.SIZES[name])] for leg in near}
    return photos


def test_fit_recovers_angles_and_foot_depth(legs):
    truth = {"fl": (41.0, 18.0), "fr": (38.5, 22.0), "br": (44.0, 17.5), "bl": (42.0, 21.0)}
    photos = synthetic_photos(legs, truth, foot_out=4.0, f35=26.0)
    angles, foot_out, rms, _ = po.fit(legs, photos, f35_mm=26.0)
    assert rms < 0.01
    assert foot_out == pytest.approx(4.0, abs=0.05)
    for leg in po.LEGS:
        assert angles[leg] == pytest.approx(truth[leg], abs=0.02)


def test_wrong_focal_length_shows_in_the_error(legs):
    truth = {leg: (40.0, 20.0) for leg in po.LEGS}
    photos = synthetic_photos(legs, truth, foot_out=2.0, f35=26.0)
    assert po.fit(legs, photos, f35_mm=35.0)[2] > 10 * po.fit(legs, photos, f35_mm=26.0)[2]


def test_offsets_are_firmware_minus_sim():
    off = po.offsets({"fl": (39.0, 21.0)}, {"fl": (40.0, 19.27)})
    assert off["fl"] == pytest.approx((1.0, -1.73))


def photos_with_hips(legs, truth, hips):
    """Synthetic photos of a dog whose hips sit at `hips`, to be fitted by a model that assumes hips at 0."""
    original = legs.features
    legs.features = lambda angles, foot_out, _hips=None: original(angles, foot_out, hips)
    try:
        return synthetic_photos(legs, truth, foot_out=4.0, f35=26.0)
    finally:
        legs.features = original


TRUTH = {"fl": (41.0, 18.0), "fr": (38.5, 22.0), "br": (44.0, 17.5), "bl": (42.0, 21.0)}


def test_equal_hips_on_all_legs_leave_the_fit_alone(legs):
    angles, _, rms, _ = po.fit(legs, photos_with_hips(legs, TRUTH, {leg: 3.0 for leg in po.LEGS}))
    assert rms < 0.1
    for leg in po.LEGS:
        assert angles[leg] == pytest.approx(TRUTH[leg], abs=0.05)


def test_a_front_rear_hip_difference_shows_in_the_error(legs):
    # the hip screw sits ~50 mm outboard of the hip axis, so one hip at +3 drops it ~2.6 mm and tilts the body line
    rms = po.fit(legs, photos_with_hips(legs, TRUTH, {"fl": 3.0}))[2]
    assert rms > 0.5
