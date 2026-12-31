"""Motion-board adapter: the only module that imports xgolib (architecture.md §3.4).

It wraps the calls a probe has logged, hides their quirks, and blocks the rest until they have a log:
- builds XGO_DOG(port, 115200, version="xgomini") directly; never the XGO() factory (it calls reset(), which
  moves the dog); never calibration();
- write_joints: all 12 or nothing, xgolib id order, clamped to MOTOR_LIMIT, rounded to the nearest byte;
- read_joints / read_imu / read_battery: None on a failed read (xgolib returns [] after a 1 s busy-poll, which
  also overruns the tick: counted by the loop);
- set_motor_speed, stop: logged by the Phase 1 probe;
- action, unload_allmotor / load_allmotor, stationary attitude: blocked (M-10, M-24; no probe log);
- refuses to start unless the installed xgolib_dog.py has the hash the probe verified, and its MOTOR_LIMIT table
  matches policy_io's.

The xgolib facts are the probe's (pi/joint_control_probe.py, checked against the Pi's xgolib 1.1.10 source
2026-11-07). Board -> body IMU conversion lives in ImuCalibration below; its constants were measured on 2026-12-31
(M-3, M-25) and raise MeasureMissing if set back to None.

Written by Claude (2026-12-30).
"""

import hashlib
import importlib.util
import math

import numpy as np

from . import policy_io as io

API_VERIFIED_SHA256 = "4371a423707b8225f1866ee01fa66ab9a57e5db9a7c42129bec51e15b94daaa8"  # xgolib_dog.py, 1.1.10
READ_ORDER = (11, 12, 13, 21, 22, 23, 31, 32, 33, 41, 42, 43, 51, 52, 53)  # vendor: read_motor()/MOTOR_ID order
MOTOR_SPEED_RANGE = (1, 255)  # vendor: motor_speed(0..255), 0 becomes 1
XGOLIB_RPY_PER_DEG = 3.14 / 180  # vendor: read_imu() roll/pitch/yaw = float deg / 180 * 3.14 (not math.pi)
IMU_BLOCK_LEN = 9  # vendor: accel xyz (m/s^2), gyro xyz (int16 / 16.4), roll/pitch/yaw (see above)

# The IMU calibration below is measured (M-3, M-25): Brian's hand-moved `imu-axes` run of 2026-12-31, accepted by him
# ("Accept the run"), docs/measurements/joint_control_imu-axes_20261231-214218.jsonl, read by tools/imu_axes_report.py.
# Re-measure if the board is remounted or the firmware changes.
# body = IMU_GYRO_TO_BODY @ board: the gyro is forward-right-down. From the gyro's own turns: nose down, left down,
# 90 deg CCW (each sign agreed with the expected body axis).
IMU_GYRO_TO_BODY = ((1, 0, 0), (0, -1, 0), (0, 0, -1))
# body = IMU_ACCEL_TO_BODY @ board, kept in the board's sign convention (interfaces §4: "raw from the board"; its
# example reads z -9.7 at rest): the accel reports the gravity vector on the body's own axes, (-0.15, 0.27, -9.81)
# m/s^2 at rest. Not the gyro's map. Telemetry only: the policy's gravity comes from roll/pitch.
IMU_ACCEL_TO_BODY = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
# rad/s per xgolib gyro unit: deg/s (the turns gave 0.0180 and 0.0161 rad/s per unit; pi/180 = 0.0175).
GYRO_TO_RPS = math.pi / 180
# Body ZYX roll and pitch are the board's own, same sign: 0.96 (roll) and 1.03 (pitch) of the accel's tilt, measured
# from the still stretch. The board's angles lag ~100 ms and spike ~8 % of the time (progress.md, 2026-12-31).
BODY_ROLL_FROM = ("roll", 1)
BODY_PITCH_FROM = ("pitch", 1)


class BoardError(RuntimeError):
    """The board or xgolib isn't what this adapter was checked against, or a call was malformed."""


class BlockedCall(BoardError):
    """A vendor call no probe has logged yet (architecture §1 rule 9)."""


class MeasureMissing(BoardError):
    """A MEASURE constant is still None: the behaviour that needs it can't run (interfaces §10)."""


def xgolib_dog_sha256():
    spec = importlib.util.find_spec("xgolib")  # locates the package without executing it
    if spec is None or spec.origin is None:
        return None
    path = spec.origin.replace("__init__.py", "xgolib_dog.py")
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Board:
    """The motion board through xgolib. `xgolib_dog` is injectable so the PC tests run a fake."""

    def __init__(self, port, baud=115200, xgolib_dog=None):
        if xgolib_dog is None:
            sha = xgolib_dog_sha256()
            if sha != API_VERIFIED_SHA256:
                raise BoardError(f"xgolib_dog.py sha256 {sha} != verified {API_VERIFIED_SHA256}: recheck the adapter")
            from xgolib import xgolib_dog  # imports definitions only; no port access
        self.xd = xgolib_dog
        # Opens the port, reads firmware and yaw, picks the limit table by firmware letter. Sends no motion.
        self.dog = xgolib_dog.XGO_DOG(port, baud, version="xgomini", verbose=False)
        rows = self.xd.XGOparam["MOTOR_LIMIT"]  # module global, set in XGO_DOG.__init__
        for pos, (lo, hi) in io.MOTOR_LIMIT_DEG.items():
            if tuple(float(x) for x in rows[pos - 1]) != (lo, hi):
                raise BoardError(f"xgolib MOTOR_LIMIT row {pos - 1} = {rows[pos - 1]}, expected {(lo, hi)}")
        self.byte_step = (io.LIMIT_HI_XGO - io.LIMIT_LO_XGO) / 255  # (12,) deg per byte, xgo order
        self.firmware = self.dog.read_firmware()

    def write_joints(self, deg_xgo):
        """Command all 12 joints (deg, xgo order). Returns (deg actually encoded (12,), bytes sent [12], n clamped)."""
        a = np.asarray(deg_xgo, dtype=np.float64)
        if a.shape != (12,) or not np.all(np.isfinite(a)):
            raise BoardError(f"write_joints needs 12 finite angles, got {a.tolist()}")  # never a partial write
        clamped = np.clip(a, io.LIMIT_LO_XGO, io.LIMIT_HI_XGO)  # xgolib would clamp silently; here it's counted
        # conver2u8 truncates: int(255 / range * (deg - lo)). Half a byte step first makes it round to nearest.
        self.dog.motor(list(io.XGO_IDS), (clamped + 0.5 * self.byte_step).tolist())  # 12 write-only packets
        table = self.xd.XGOorder["MOTOR_ANGLE"]  # xgolib keeps the last byte sent per joint here
        u8 = [int(table[READ_ORDER.index(j) + 1]) for j in io.XGO_IDS]
        encoded = io.LIMIT_LO_XGO + np.array(u8) * self.byte_step  # what the board holds as the setpoint
        return encoded, u8, int(np.sum(clamped != a))

    def read_joints(self):
        """(12,) deg, xgo order: the board's sample-and-hold readback. None on a failed read."""
        deg = list(self.dog.read_motor())  # [] when xgolib's unpack times out (1 s busy-poll)
        return np.array(deg[:12], dtype=np.float64) if len(deg) >= 12 else None

    def read_imu(self):
        """(9,) raw block: accel xyz m/s^2, gyro xyz xgolib units, roll/pitch/yaw x 3.14/180. None on failure."""
        v = list(self.dog.read_imu())
        return np.array(v, dtype=np.float64) if len(v) == IMU_BLOCK_LEN else None

    def read_battery(self):
        """Integer percent, or None on a failed read."""
        v = self.dog.read_battery()
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def set_motor_speed(self, value):
        lo, hi = MOTOR_SPEED_RANGE
        if not lo <= int(value) <= hi:
            raise BoardError(f"motor_speed {value} outside {MOTOR_SPEED_RANGE}")
        self.dog.motor_speed(int(value))

    def stop(self):
        """Hands control back to the firmware (move_x/move_y/mark_time/turn 0). Logged in Phase 1."""
        self.dog.stop()

    # --- blocked until a probe has logged them (architecture §3.4) ---
    def action(self, action_id):
        raise BlockedCall(f"action({action_id}): no probe has logged action groups yet (M-10)")

    def unload_allmotor(self):
        raise BlockedCall("unload_allmotor(): not logged; only the per-leg unload has run (M-24)")

    def load_allmotor(self):
        raise BlockedCall("load_allmotor(): not logged; loading moves the joints before adopt can run (M-24)")

    def attitude(self, *args):
        raise BlockedCall("attitude() standing still: V2 logged it mid-walk in gait mode only")


def _signed_permutation(m):
    m = np.asarray(m, dtype=np.float64)
    ok = m.shape == (3, 3) and np.all(np.isin(m, (-1.0, 0.0, 1.0))) and np.all(np.abs(m).sum(0) == 1)
    return ok and np.all(np.abs(m).sum(1) == 1) and round(np.linalg.det(m)) == 1


class ImuCalibration:
    """Raw board IMU block -> body-frame gyro (rad/s) and ZYX roll, pitch (rad). Body: x forward, y left, z up."""

    def __init__(self, gyro_to_body, accel_to_body, gyro_to_rps, roll_from, pitch_from):
        for name, m in (("IMU_GYRO_TO_BODY", gyro_to_body), ("IMU_ACCEL_TO_BODY", accel_to_body)):
            if not _signed_permutation(m):
                raise BoardError(f"{name} {m} is not a right-handed signed permutation")
        for name, src in (("roll", roll_from), ("pitch", pitch_from)):
            if src is None or src[0] not in ("roll", "pitch") or src[1] not in (-1, 1):
                raise BoardError(f"BODY_{name.upper()}_FROM {src} must be ('roll'|'pitch', +-1)")
        self.gyro_to_body = np.asarray(gyro_to_body, dtype=np.float64)
        self.accel_to_body = np.asarray(accel_to_body, dtype=np.float64)
        self.gyro_to_rps = float(gyro_to_rps)
        self.roll_from, self.pitch_from = roll_from, pitch_from

    @classmethod
    def from_config(cls):
        missing = [n for n, v in (("IMU_GYRO_TO_BODY", IMU_GYRO_TO_BODY), ("IMU_ACCEL_TO_BODY", IMU_ACCEL_TO_BODY),
                                  ("GYRO_TO_RPS", GYRO_TO_RPS), ("BODY_ROLL_FROM", BODY_ROLL_FROM),
                                  ("BODY_PITCH_FROM", BODY_PITCH_FROM)) if v is None]
        if missing:
            raise MeasureMissing(f"{', '.join(missing)} not measured yet (M-3, M-25)")
        return cls(IMU_GYRO_TO_BODY, IMU_ACCEL_TO_BODY, GYRO_TO_RPS, BODY_ROLL_FROM, BODY_PITCH_FROM)

    def gyro_body_rps(self, block):
        return self.gyro_to_body @ (np.asarray(block[3:6], dtype=np.float64) * self.gyro_to_rps)  # (3,) rad/s, body

    def accel_body_mps2(self, block):
        return self.accel_to_body @ np.asarray(block[0:3], dtype=np.float64)  # (3,) m/s^2, body, board's sign convention

    def roll_pitch_rad(self, block):
        board = {"roll": block[6] / XGOLIB_RPY_PER_DEG, "pitch": block[7] / XGOLIB_RPY_PER_DEG}  # deg
        roll = self.roll_from[1] * board[self.roll_from[0]]
        pitch = self.pitch_from[1] * board[self.pitch_from[0]]
        return math.radians(roll), math.radians(pitch)
