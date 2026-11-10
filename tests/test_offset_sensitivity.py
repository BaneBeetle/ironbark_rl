"""tools/offset_sensitivity.py: the error draw, and that the shift moves the policy's whole joint frame."""

import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import offset_sensitivity as osens  # noqa: E402


def test_sample_errors_bounds_shape_and_repeatability():
    e = osens.sample_errors(64, 12, 5.0)
    assert e.shape == (64, 12)
    assert e.abs().max() <= math.radians(5.0) and e.abs().max() > math.radians(4.0)
    assert torch.equal(e, osens.sample_errors(64, 12, 5.0))  # same draw for every checkpoint
    assert torch.count_nonzero(osens.sample_errors(8, 12, 0.0)) == 0  # M = 0: the official conditions


NAMES = [f"{leg}_{part}_joint" for leg in ("fl", "fr", "br", "bl") for part in ("hip", "thigh", "calf")]


def test_shared_errors_hit_every_joint_of_one_type_exactly():
    e = osens.shared_errors(4, NAMES, "thigh", -5.0)
    thighs = [i for i, n in enumerate(NAMES) if "_thigh_" in n]
    assert e.shape == (4, 12)
    assert torch.allclose(e[:, thighs], torch.full((4, 4), math.radians(-5.0)))
    assert torch.count_nonzero(e) == 16  # 4 dogs x 4 thighs, nothing else
    with pytest.raises(ValueError):
        osens.shared_errors(4, NAMES, "knee", 5.0)


def fake_env(num_envs=3, num_joints=12):
    default = torch.full((num_envs, num_joints), 0.5)
    term = SimpleNamespace(_offset=default.clone(), _target_ids=slice(None))  # the action's copy, as in mjlab
    robot = SimpleNamespace(data=SimpleNamespace(default_joint_pos=default))
    base = SimpleNamespace(scene={"robot": robot}, action_manager=SimpleNamespace(get_term=lambda name: term))
    return SimpleNamespace(unwrapped=base), term, robot


def test_shift_moves_what_the_policy_reads_and_where_its_targets_land():
    env, term, robot = fake_env()
    default0 = robot.data.default_joint_pos.clone()
    e = osens.sample_errors(3, 12, 5.0)
    osens.shift_joint_frame(env, e)
    q_true = torch.randn(3, 12) * 0.2
    raw, scale = torch.randn(3, 12), 0.25
    # Observation: the policy sees (q_true - e) relative to its default pose.
    assert torch.allclose(q_true - robot.data.default_joint_pos, (q_true - e) - default0)
    # Target: what the policy asks for (raw * scale + default) lands e further on.
    assert torch.allclose(raw * scale + term._offset, (raw * scale + default0) + e)


@pytest.mark.parametrize("max_deg", [0.0, 2.0])
def test_zero_error_leaves_the_frame_alone_only_at_zero(max_deg):
    env, term, robot = fake_env()
    osens.shift_joint_frame(env, osens.sample_errors(3, 12, max_deg))
    unchanged = torch.equal(term._offset, torch.full((3, 12), 0.5))
    assert unchanged == (max_deg == 0.0)
