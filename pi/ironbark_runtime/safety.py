"""The safety layer (architecture.md §3.3). It only clamps, zeroes and holds: it never originates motion.

Each guard is a small class that counts ticks (never seconds) and returns what it decided; the arbiter acts on it.
- ImuFilter: rejects implausible blocks (by reason), detects freezes, holds the last accepted block, latches imu_ready.
- CommandWatchdog: velocity TTL, the deadman, the trained velocity ranges, stream lost / dead.
- JointClamp: MOTOR_LIMIT minus the margin, and the per-tick step limit.
- BatteryMonitor: low / critical with Brian's re-arm hysteresis.
- tilt: Brian's own tilt_deg / is_fallen from metrics.py, loaded as-is (the single fall definition, D-6).

Written by Claude (2026-12-30).
"""

import importlib.util
from pathlib import Path

import numpy as np

from . import policy_io as io
from . import safety_config as cfg


def _load_brian_metrics():
    """Brian's metrics.py: next to this package on the Pi (deployed as brian_metrics.py), or in the repo."""
    here = Path(__file__).resolve().parent
    for path in (here / "brian_metrics.py", here.parents[1] / "ironbark_rl" / "brian" / "metrics.py"):
        if path.exists():
            spec = importlib.util.spec_from_file_location("brian_metrics", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)  # numpy only
            return module
    raise ImportError("Brian's metrics.py not found: deploy it as ironbark_runtime/brian_metrics.py")


brian_metrics = _load_brian_metrics()
FALL_TILT_DEG = brian_metrics.FALL_TILT_DEG  # Brian's: 46


def tilt_deg(gravity_body):
    return float(brian_metrics.tilt_deg(np.asarray(gravity_body, dtype=np.float64)))


def is_fallen(gravity_body):
    return bool(brian_metrics.is_fallen(np.asarray(gravity_body, dtype=np.float64)))


class ImuFilter:
    """Sanity filter on raw read_imu() blocks. Call read() on IMU ticks; every tick, the counters age by tick.

    status: never (no accepted block yet), live, frozen (IMU_FREEZE_READS identical blocks), rejected (see
    REJECT_REASONS). The held block is the last accepted one: the policy sees it while frozen or rejected, as the
    sim's imu_frozen term holds its value. rejected_by counts each reason, for the log.
    """

    REJECT_REASONS = ("read_failed", "zero_vector", "gyro_max", "rail", "accel_band")

    @staticmethod
    def reject_reason(block):
        """Why this block is implausible, or None. Checked in this order; the first that applies is counted."""
        if block is None:
            return "read_failed"  # xgolib returned [] (board.read_imu gives None)
        if not np.any(block[0:3]) or not np.any(block[3:6]):
            return "zero_vector"  # an exact-zero vector: the board sent nothing real
        if float(np.linalg.norm(block[3:6])) > cfg.GYRO_MAX_DPS:
            return "gyro_max"  # faster than the dog can turn (2026-11-08 outliers 1514-1623)
        if np.any(np.abs(block[0:3]) >= cfg.ACCEL_RAIL_MPS2) or np.any(np.abs(block[3:6]) >= cfg.GYRO_RAIL_XGOLIB):
            return "rail"  # an axis pinned at an int16 rail: the sensor isn't answering (2026-12-31 dead boot)
        g = float(np.linalg.norm(block[0:3])) / cfg.XGOLIB_ACCEL_G  # |accel| in g
        if not cfg.IMU_ACCEL_MIN_G <= g <= cfg.IMU_ACCEL_MAX_G:
            return "accel_band"  # not ~1 g: neither gravity at rest nor a plausible step load
        return None

    def __init__(self):
        self.status = "never"
        self.held = None  # (9,) last accepted block
        self.ready = False  # latch: IMU_READY_BLOCKS plausible fresh blocks in a row, then a nonzero yaw. Never a timer
        self.ready_run = 0  # plausible fresh blocks in a row: a rejection resets it, a freeze's repeats don't count
        self.last_live_tick = None  # last read that was accepted and not frozen
        self.last_accept_tick = None
        self.repeats = 0  # identical accepted blocks in a row, beyond the first
        self.prev = None  # last raw block, accepted or not
        self.rejected = 0  # counts for health
        self.rejected_by = dict.fromkeys(self.REJECT_REASONS, 0)  # the same, by reason (log)
        self.last_reason = None  # the last read's reject reason, None if accepted (log)
        self.freezes = 0

    def read(self, tick, block):
        """Feed one read_imu() result (None on a failed read). Returns True when imu_ready latches this read."""
        reason = self.last_reason = self.reject_reason(block)
        if reason is not None:
            self.rejected += 1
            self.rejected_by[reason] += 1
            self.ready_run = 0  # "in a row": any implausible block starts the count again
            self.status = "rejected" if self.status != "never" else "never"
            self.prev = block
            return False
        same = self.prev is not None and np.array_equal(block, self.prev)
        self.repeats = self.repeats + 1 if same else 0
        if not same:
            self.ready_run += 1  # a repeat is the same sample again: it neither counts nor resets
        self.prev = block
        self.held = np.array(block, dtype=np.float64)
        self.last_accept_tick = tick
        if self.repeats + 1 >= cfg.IMU_FREEZE_READS:
            if self.status != "frozen":
                self.freezes += 1
            self.status = "frozen"
        else:
            self.status = "live"
            self.last_live_tick = tick
        if not self.ready and self.ready_run >= cfg.IMU_READY_BLOCKS and block[8] != 0.0:
            self.ready = True
            return True
        return False

    def stale_ticks(self, tick):
        """Ticks since the last live read: frozen or rejected time. Before any live read: since tick 0."""
        return tick - (self.last_live_tick if self.last_live_tick is not None else 0)

    def frozen_ticks(self, tick):
        return self.stale_ticks(tick) if self.status == "frozen" else 0

    def age_ticks(self, tick):
        return None if self.last_accept_tick is None else tick - self.last_accept_tick


class CommandWatchdog:
    """The velocity the policy may see this tick, and the stream's health. Every S1 message feeds seen()."""

    def __init__(self):
        self.last_rx_tick = None  # any S1 message
        self.vel = None  # last accepted velocity message (dict)
        self.vel_tick = None
        self.ttl = 0
        self.lost = False  # cmd_stream_lost is active
        self.velocity_clamped = 0  # counts for health

    def seen(self, tick):
        """Any S1 message arrived. Returns 'cmd_stream_ok' if this ends a loss, else None."""
        self.last_rx_tick = tick
        if self.lost:
            self.lost = False
            return "cmd_stream_ok"
        return None

    def velocity(self, tick, msg):
        """Accept a velocity message. Raises ValueError if its ttl can't be bounded (VELOCITY_TTL_MAX unset)."""
        if cfg.VELOCITY_TTL_MAX is None:
            raise ValueError("VELOCITY_TTL_MAX is not set (Brian's call): velocity refused")
        cap = cfg.VELOCITY_TTL_MAX  # interfaces §7: ttl_ticks in 1..VELOCITY_TTL_MAX
        if msg["src"] == "brain":
            cap = min(cap, cfg.BRAIN_VELOCITY_TTL_MAX)  # and the brain is capped tighter
        self.vel, self.vel_tick = msg, tick
        self.ttl = min(int(msg["ttl_ticks"]), cap)  # >= 1: the message parser rejects anything less

    def ticks_silent(self, tick):
        return tick - self.last_rx_tick if self.last_rx_tick is not None else tick

    def check_lost(self, tick):
        """Returns 'cmd_stream_lost' on the tick the loss starts, else None."""
        if not self.lost and self.ticks_silent(tick) >= cfg.CMD_LOST_TICKS:
            self.lost = True
            return "cmd_stream_lost"
        return None

    def dead(self, tick):
        return self.ticks_silent(tick) >= cfg.CMD_DEAD_TICKS

    def command(self, tick):
        """(vx, vy, wz, src, deadman, ttl_left, clamped): TTL, deadman and the trained ranges applied."""
        if self.vel is None or tick - self.vel_tick >= self.ttl:
            return 0.0, 0.0, 0.0, "watchdog" if self.vel is not None else "none", False, 0, False
        m = self.vel
        ttl_left = self.ttl - (tick - self.vel_tick)
        if cfg.REQUIRE_DEADMAN and not m["deadman"]:
            return 0.0, 0.0, 0.0, m["src"], False, ttl_left, False
        out, clamped = [], False
        for key in ("vx", "vy", "wz"):
            lo, hi = cfg.VELOCITY_RANGE[key]
            v = min(max(float(m[key]), lo), hi)
            clamped |= v != float(m[key])
            out.append(v)
        self.velocity_clamped += clamped
        return out[0], out[1], out[2], m["src"], bool(m["deadman"]), ttl_left, clamped


class JointClamp:
    """Targets (12, deg, xgo order) inside MOTOR_LIMIT - JOINT_MARGIN_DEG, moving at most JOINT_STEP_MAX_DEG a tick."""

    def __init__(self):
        self.lo = io.LIMIT_LO_XGO + cfg.JOINT_MARGIN_DEG
        self.hi = io.LIMIT_HI_XGO - cfg.JOINT_MARGIN_DEG
        self.clamped_total = 0
        self.last_limit = np.zeros(12, dtype=bool)  # (12,) joints the margin clamp moved on the last call
        self.last_step = np.zeros(12, dtype=bool)  # (12,) joints the step clamp moved, after the margin clamp

    def __call__(self, target, previous):
        """Returns (clamped (12,), number of joints changed). `previous` is the last angles written (None at adopt).

        Also sets last_limit / last_step: which joints each clamp moved. A joint can be in both.
        """
        t = np.asarray(target, dtype=np.float64)
        out = np.clip(t, self.lo, self.hi)
        self.last_limit = np.abs(out - t) > 1e-9
        self.last_step = np.zeros(12, dtype=bool)
        if previous is not None:
            prev = np.asarray(previous, dtype=np.float64)
            inside = out
            out = np.clip(inside, prev - cfg.JOINT_STEP_MAX_DEG, prev + cfg.JOINT_STEP_MAX_DEG)
            self.last_step = np.abs(out - inside) > 1e-9
        n = int(np.sum(np.abs(out - t) > 1e-9))
        self.clamped_total += n
        return out, n


class BatteryMonitor:
    """Low at <= BATTERY_LOW_PCT, critical at <= BATTERY_CRITICAL_PCT, both clear only above BATTERY_REARM_PCT."""

    def __init__(self):
        self.pct = None
        self.low = False
        self.critical = False

    def update(self, pct):
        """Returns the events this reading fires, in order."""
        events = []
        if pct is None:
            return events
        self.pct = pct
        if pct <= cfg.BATTERY_LOW_PCT and not self.low:
            self.low = True
            events.append("battery_low")
        if pct <= cfg.BATTERY_CRITICAL_PCT and not self.critical:
            self.critical = True
            events.append("battery_critical")
        if pct > cfg.BATTERY_REARM_PCT and (self.low or self.critical):
            self.low = self.critical = False
            events.append("battery_ok")
        return events
