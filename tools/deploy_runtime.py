"""Copy the Pi runtime to the Pi (files only; it starts nothing that moves the dog).

What lands in ~/ironbark/ on the Pi:
  ironbark_runtime/                  pi/ironbark_runtime/ from this checkout (no __pycache__)
  ironbark_runtime/brian_metrics.py  ironbark_rl/brian/metrics.py: the tilt cutoff is Brian's own is_fallen
  ironbark_runtime/VERSION           the git sha it came from (+ "-dirty" if the checkout had changes)
  models/<run>/policy.onnx           with --model only
The previous ironbark_runtime/ is kept as ironbark_runtime.old/ (one backup). motor_controller.py is untouched.

Then a read-only check on the Pi: imports the package (no port, no sockets), prints the xgolib hash against the
adapter's verified one, and whether onnxruntime is installed (POLICY needs it; Brian's call to install it).

  python tools/deploy_runtime.py
  python tools/deploy_runtime.py --model <run_dir>/policy.onnx
  python tools/deploy_runtime.py --dry-run          # list what would be copied

The Pi is reached through WSL's `ssh pi` (Windows-side ssh isn't authorized on the Pi). If its DHCP address moved,
pass ssh options through, keeping the host key check on the key already known for the alias:
  python tools/deploy_runtime.py --ssh-opt HostName=192.168.68.76 --ssh-opt HostKeyAlias=192.168.68.56

Written by Claude (2026-12-31).
"""

import argparse
import io
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "pi" / "ironbark_runtime"
METRICS = ROOT / "ironbark_rl" / "brian" / "metrics.py"
SSH = ["wsl.exe", "-d", "Ubuntu-24.04", "--", "ssh"]
HOST = "pi"
REMOTE = "~/ironbark"

CHECK = r"""
import importlib.util, sys
sys.path.insert(0, ".")
import ironbark_runtime.loop as lp, ironbark_runtime.safety as s, ironbark_runtime.board as bd
sha = bd.xgolib_dog_sha256()
print("runtime", open("ironbark_runtime/VERSION").read().strip(), "| FALL_TILT_DEG", s.FALL_TILT_DEG)
print("xgolib_dog.py sha256", "OK" if sha == bd.API_VERIFIED_SHA256 else f"MISMATCH {sha}")
print("onnxruntime", "installed" if importlib.util.find_spec("onnxruntime") else "NOT installed (POLICY refused)")
"""


def git_version():
    sha = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "pi", "ironbark_rl/brian/metrics.py"], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.strip()
    return sha + ("-dirty" if dirty else "")


def bundle(version, model):
    """A .tar.gz of what lands in ~/ironbark (paths relative to it) and the list of names."""
    files = [(p, f"ironbark_runtime.new/{p.relative_to(PKG).as_posix()}") for p in sorted(PKG.rglob("*"))
             if p.is_file() and "__pycache__" not in p.parts]
    files.append((METRICS, "ironbark_runtime.new/brian_metrics.py"))
    if model is not None:
        files.append((model, f"models/{model.parent.name}/{model.name}"))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for src, name in files:
            tar.add(src, arcname=name)
        data = (version + "\n").encode()
        info = tarfile.TarInfo("ironbark_runtime.new/VERSION")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue(), [n for _, n in files] + ["ironbark_runtime.new/VERSION"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--model", type=Path, default=None, help="an exported policy.onnx to copy too")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--ssh-opt", action="append", default=[], metavar="KEY=VALUE", help="passed to ssh as -o KEY=VALUE")
    args = p.parse_args(argv)
    ssh = SSH + [a for o in args.ssh_opt for a in ("-o", o)] + [HOST]
    if args.model is not None and not args.model.is_file():
        sys.exit(f"no such model: {args.model}")
    version = git_version()
    blob, names = bundle(version, args.model)
    print(f"runtime {version}: {len(names)} files, {len(blob) / 1024:.0f} KiB")
    if args.dry_run:
        print("\n".join(names))
        return 0
    # Extract beside the live copy, then swap, so a failed copy never leaves a half-written runtime.
    swap = (f"mkdir -p {REMOTE} && cd {REMOTE} && rm -rf ironbark_runtime.new && tar -xzf - && "
            "rm -rf ironbark_runtime.old && { [ ! -d ironbark_runtime ] || mv ironbark_runtime ironbark_runtime.old; } "
            "&& mv ironbark_runtime.new ironbark_runtime")
    r = subprocess.run(ssh + [swap], input=blob, capture_output=True)
    if r.returncode != 0:
        sys.exit(f"copy failed ({r.returncode}): {r.stderr.decode(errors='replace').strip()}")
    r = subprocess.run(ssh + [f"cd {REMOTE} && .venv/bin/python -"], input=CHECK.encode(), capture_output=True)
    print(r.stdout.decode(errors="replace").strip() or r.stderr.decode(errors="replace").strip())
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
