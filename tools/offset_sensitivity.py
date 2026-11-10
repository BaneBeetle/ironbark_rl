"""How much a joint zero-offset error costs a policy on the frozen scoreboard (sim only, no hardware).

Brian, 2026-11-09 ("Yes, run it"): before choosing how to measure the S2's zero offsets, find how many degrees
of error the policy tolerates.

A zero-offset error e (per joint) shifts the policy's whole joint frame: it reads q_true - e, and a target t
lands at t + e. Here every dog gets its own fixed e, uniform in [-M, M] deg per joint, on top of the
scoreboard's usual conditions. Those already include Luwu's startup encoder bias (+-0.04 rad on the command
side only), so M = 0 reproduces the official score.

  python tools/offset_sensitivity.py                                     # EXP-020's three seeds, M = 0 2 5 10
  python tools/offset_sensitivity.py --max-deg 0 5 --checkpoints <run>/model_1499.pt
  python tools/offset_sensitivity.py --shared thigh --max-deg 5 -5       # every thigh off by exactly +5, then -5

--shared PART: every joint of that type gets the same error, exactly M (signed), and the other joints none. That is
the error an offset estimated per joint type (e.g. from the joint limits) would have.

Writes RUNS_DIR/offset_sensitivity/<date>_<task>[_shared].json and prints one row per M per checkpoint.
"""

import argparse
import datetime
import json
import math
import sys
from pathlib import Path

import torch

from ironbark_rl.evaluation import EPISODES_PER_COMMAND, EVAL_SECONDS, EVAL_SEED, JOINT_ACTION, evaluate_many
from ironbark_rl.runs import RUNS_DIR

EXP_020_TASK = "IronBark-S2-Walk-Flat-Brian-StaleJoints"
EXP_020_RUNS = ("2026-11-08_08-49-59_EXP-020", "2026-11-08_14-08-06_EXP-020-s43", "2026-11-08_14-53-22_EXP-020-s44")
EXP_020_CHECKPOINTS = [RUNS_DIR / "logs" / "rsl_rl" / "ironbark_s2_walk_brian_stale_joints" / run / "model_1499.pt"
                       for run in EXP_020_RUNS]
MAX_ERROR_DEG = (0.0, 2.0, 5.0, 10.0)  # 2: a careful measurement; 5: a rough one; 10: the thigh limits' slack
ERROR_SEED = 0  # the same error draw for every checkpoint, so seeds compare like for like
OUT_DIR = RUNS_DIR / "offset_sensitivity"
KEYS = ("fall_rate", "planar_error_mps", "yaw_rate_error_radps", "joint_target_rate_radps", "cost_of_transport")


def sample_errors(num_envs: int, num_joints: int, max_deg: float, seed: int = ERROR_SEED) -> torch.Tensor:
    """(num_envs, num_joints) rad, uniform in [-max_deg, max_deg] deg, one fixed draw per dog and joint."""
    gen = torch.Generator().manual_seed(seed)
    return (torch.rand(num_envs, num_joints, generator=gen) * 2.0 - 1.0) * math.radians(max_deg)


PARTS = ("hip", "thigh", "calf")


def shared_errors(num_envs: int, joint_names: list[str], part: str, deg: float) -> torch.Tensor:
    """(num_envs, num_joints) rad: exactly `deg` on every `part` joint, 0 elsewhere."""
    if part not in PARTS:
        raise ValueError(f"unknown part {part!r}: one of {PARTS}")
    mask = torch.tensor([f"_{part}_" in name for name in joint_names])
    if not mask.any():
        raise ValueError(f"no {part} joints in {joint_names}")
    return mask.float().expand(num_envs, -1) * math.radians(deg)


def shift_joint_frame(env, error_rad: torch.Tensor) -> None:
    """Every dog's joint frame off by error_rad (num_envs, num_joints), robot joint order.

    The policy then reads q - e (its joint observations subtract default_joint_pos) and its targets land at
    t + e (the action adds its own offset, a copy of default_joint_pos taken when the env was built).
    """
    base = env.unwrapped
    robot = base.scene["robot"]
    error = error_rad.to(robot.data.default_joint_pos.device)
    term = base.action_manager.get_term(JOINT_ACTION)
    term._offset += error[:, term._target_ids]  # targets: t + e
    robot.data.default_joint_pos += error  # observations: q - (default + e)


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Scoreboard under a random per-joint zero-offset error.")
    p.add_argument("--task", default=EXP_020_TASK)
    p.add_argument("--checkpoints", nargs="+", type=Path, default=EXP_020_CHECKPOINTS)
    p.add_argument("--max-deg", nargs="+", type=float, default=list(MAX_ERROR_DEG))
    p.add_argument("--episodes-per-command", type=int, default=EPISODES_PER_COMMAND)
    p.add_argument("--shared", nargs="+", choices=PARTS, default=None,
                   help="per part: every joint of that type off by exactly M (signed) instead of a random draw")
    args = p.parse_args(argv)
    missing = [c for c in args.checkpoints if not c.exists()]
    if missing:
        p.error(f"missing checkpoints: {missing}")
    rows = []
    for part in args.shared or [None]:
        for max_deg in args.max_deg:
            def hook(env, max_deg=max_deg, part=part):
                robot = env.unwrapped.scene["robot"]
                n = env.unwrapped.num_envs
                error = (sample_errors(n, robot.data.default_joint_pos.shape[1], max_deg) if part is None
                         else shared_errors(n, list(robot.joint_names), part, max_deg))
                shift_joint_frame(env, error)
            for result in evaluate_many(args.task, args.checkpoints, args.episodes_per_command, EVAL_SECONDS,
                                        EVAL_SEED, env_hook=hook):
                row = {"shared": part, "max_error_deg": max_deg, "checkpoint": result["checkpoint"], **result["overall"]}
                rows.append(row)
                print(f"{part or 'random':6s} M {max_deg:+5.1f} deg  {Path(result['checkpoint']).parent.name:32s} "
                      + "  ".join(f"{k} {row[k]:.4f}" for k in KEYS), flush=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{datetime.date.today().isoformat()}_{args.task}{'_shared' if args.shared else ''}.json"
    out.write_text(json.dumps({"task": args.task, "error_seed": ERROR_SEED, "eval_seed": EVAL_SEED,
                               "episodes_per_command": args.episodes_per_command, "seconds": EVAL_SECONDS,
                               "rows": rows}, indent=1), encoding="utf-8")
    print(f"saved {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
