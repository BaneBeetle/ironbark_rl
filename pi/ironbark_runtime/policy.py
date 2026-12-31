"""The ONNX policy (architecture.md §3.5). The observation normaliser is inside the graph: feed raw values.

At load it checks the model against its own export metadata (joint order, observation names, action scale,
default pose) and the shapes [1, 35] -> [1, 12]; a mismatch is a startup failure (interfaces §11).
The file's sha256 goes in health.versions.

onnxruntime is imported here only, so everything else loads without it. MEASURE: forward time on the Pi 5
(design < 1 ms; M-2 times the whole tick).

Written by Claude (2026-12-30).
"""

import hashlib
from pathlib import Path

import numpy as np

from . import policy_io as io


class PolicyLoadError(RuntimeError):
    """The ONNX file doesn't match the layout this runtime was built for."""


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _floats(text):
    return np.array([float(x) for x in text.split(",")])


def check_metadata(meta):
    """Raise PolicyLoadError unless the export metadata matches policy_io's layout. Returns nothing."""
    need = ("joint_names", "observation_names", "action_scale", "default_joint_pos")
    missing = [k for k in need if k not in meta]
    if missing:
        raise PolicyLoadError(f"ONNX metadata lacks {missing}")
    if tuple(meta["joint_names"].split(",")) != io.SIM_JOINTS:
        raise PolicyLoadError(f"joint order {meta['joint_names']} != {','.join(io.SIM_JOINTS)}")
    if tuple(meta["observation_names"].split(",")) != io.OBS_NAMES:
        raise PolicyLoadError(f"observations {meta['observation_names']} != {','.join(io.OBS_NAMES)}")
    if float(meta["action_scale"]) != io.ACTION_SCALE:
        raise PolicyLoadError(f"action_scale {meta['action_scale']} != {io.ACTION_SCALE}")
    default = _floats(meta["default_joint_pos"])
    if default.shape != io.DEFAULT_JOINT_POS_RAD.shape or np.max(np.abs(default - io.DEFAULT_JOINT_POS_RAD)) > 1e-6:
        raise PolicyLoadError(f"default pose {meta['default_joint_pos']} != {io.DEFAULT_JOINT_POS_RAD.tolist()}")


class OnnxPolicy:
    """obs (35,) float32 -> raw action (12,) float32, on the CPU, one thread (the 50 Hz loop owns the core)."""

    def __init__(self, path):
        import onnxruntime as ort

        self.path = Path(path)
        self.sha256 = sha256_of(self.path)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1  # a 35-512-256-128-12 MLP: threads would only contend with the loop
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(self.path), sess_options=opts, providers=["CPUExecutionProvider"])
        (inp,), (out,) = self.session.get_inputs(), self.session.get_outputs()
        if list(inp.shape) != [1, io.OBS_DIM] or list(out.shape) != [1, io.ACTION_DIM]:
            raise PolicyLoadError(f"shapes {inp.shape} -> {out.shape}, expected [1, 35] -> [1, 12]")
        self.input_name, self.output_name = inp.name, out.name
        self.metadata = dict(self.session.get_modelmeta().custom_metadata_map)
        check_metadata(self.metadata)

    def __call__(self, obs):
        x = np.asarray(obs, dtype=np.float32).reshape(1, io.OBS_DIM)  # (1, 35)
        (y,) = self.session.run([self.output_name], {self.input_name: x})  # (1, 12)
        return y[0]  # (12,) raw action, sim order
