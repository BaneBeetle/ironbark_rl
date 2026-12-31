"""The arbiter: modes, the motor owner, the handoffs, and one tick of decisions (architecture.md §3.2).

Pure logic, no I/O: the loop (loop.py) feeds it the S1 messages drained this tick and the reads from the end of
the previous tick, and writes what it returns. Everything counts ticks; nothing reads a clock.

Readings of the docs where they leave a choice (logged in docs/runtime/oracle-questions.md, not decided):
- BOOT's adopt holds the measured pose; the ramp to the policy's default pose runs on IDLE_HOLD -> POLICY.
- POLICY -> IDLE_HOLD happens on a `mode: IDLE_HOLD` request (after STAND_TICKS of forced zero velocity) and on
  faults; zero velocity alone keeps the policy standing until CMD_DEAD_TICKS (failure-modes §1).
- IDLE_HOLD and ESTOP hold the latest measured angles, as the mode table says.
- The tilt cutoff uses the board's own roll and pitch: tilt = acos(cos r cos p) doesn't depend on which axis is
  which or on their signs, so it runs before M-25 is measured.

Written by Claude (2026-12-30).
"""

import math

import numpy as np

from . import board as bd
from . import policy_io as io
from . import safety
from . import safety_config as cfg

MODES = ("BOOT", "IDLE_HOLD", "POLICY", "ACTION", "REST", "ESTOP")
# Where a write comes from: the adopt, a hold (IDLE_HOLD, ESTOP), the ramp into POLICY, or the policy itself.
WRITE_SOURCES = ("adopt", "hold", "ramp", "policy")
JOINT_NAMES = tuple(io.XGO_ID_TO_SIM_JOINT[i].removesuffix("_joint") for i in io.XGO_IDS)  # (12,) xgo order


class Arbiter:
    def __init__(self, policy=None, imu_cal=None):
        self.policy = policy  # OnnxPolicy or None (then POLICY is refused)
        self.imu_cal = imu_cal  # board.ImuCalibration or None (MEASURE: M-3, M-25; POLICY is refused)
        self.mode, self.owner = "BOOT", "none"
        self.imu, self.watch = safety.ImuFilter(), safety.CommandWatchdog()
        self.clamp, self.battery = safety.JointClamp(), safety.BatteryMonitor()
        self.joints = None  # (12,) latest held readback, deg, xgo order
        self.joints_changed_tick = [None] * 12
        self.first_joint_tick = None  # first good read_motor() this session (adopt waits a full cycle after it)
        self.hold = None  # (12,) angles held in IDLE_HOLD / ESTOP
        self.last_written = None  # (12,) angles written last tick, after clamps
        self.ramp = None  # [start (12,), end (12,), k] while ramping into POLICY
        self.policy_tick, self.last_action = 0, np.zeros(io.ACTION_DIM)
        self.stand_request_ticks = None  # counting forced zero velocity before POLICY -> IDLE_HOLD
        self.critical_ticks = None
        self.estop_reason = None
        self.fell_tick = None
        self.imu_stale_active = False
        self.last_cmd_seq = 0
        self.cmd = (0.0, 0.0, 0.0, "none", False, 0, False)  # what the policy saw this tick
        self.joints_clamped = 0
        self.write_source = None  # WRITE_SOURCES entry of this tick's write (None: nothing written)
        # Per-joint clamp counts by write source, for the air test's "how often did 12 deg/tick fire" (Brian).
        self.clamp_counts = {s: {"writes": 0, "limit": np.zeros(12, dtype=np.int64), "step": np.zeros(12, dtype=np.int64)}
                             for s in WRITE_SOURCES}
        self.set_motor_speed = False  # the loop sets MOTOR_SPEED on the board when this is True
        self.events = []  # [(name, detail)] produced this tick; the loop publishes and clears them
        self.rejected = 0
        self.rejected_reason = None

    # ---------------------------------------------------------------------------------------------- inputs

    def on_joints(self, tick, deg):
        """A read_motor() result from the end of the previous tick (None: failed)."""
        if deg is None:
            return
        if self.first_joint_tick is None:
            self.first_joint_tick = tick
        for k in range(12):
            if self.joints is None or deg[k] != self.joints[k]:
                self.joints_changed_tick[k] = tick
        self.joints = np.array(deg, dtype=np.float64)

    def on_imu(self, tick, block):
        if self.imu.read(tick, block):
            self.event("imu_ready", tick=tick)

    def on_battery(self, pct):
        for name in self.battery.update(pct):
            self.event(name, pct=pct)

    def on_message(self, tick, msg):
        """One validated S1 message (messages.parse_command)."""
        if self.watch.seen(tick):
            self.event("cmd_stream_ok", ticks=0)
        self.last_cmd_seq = msg["seq"]
        kind = msg["type"]
        if kind == "velocity":
            if self.mode == "POLICY":  # ignored outside POLICY (interfaces §7)
                try:
                    self.watch.velocity(tick, msg)
                except ValueError as e:
                    self.reject(str(e))
        elif kind == "mode":
            self.request_mode(tick, msg["request"])
        elif kind == "estop":
            self.enter_estop(tick, msg["reason"])
        elif kind == "clear_estop":
            self.clear_estop(tick, msg["src"])
        elif kind == "action":
            self.event("action_result", request_id=msg["request_id"], status="rejected", reason="handoff_unmeasured")

    # --------------------------------------------------------------------------------------------- the tick

    def step(self, tick):
        """Decide this tick. Returns the 12 angles to write (xgo order, after clamps) or None (write nothing)."""
        self.write_source, self.joints_clamped = None, 0
        self.check_stream(tick)
        self.check_imu(tick)
        self.check_tilt(tick)
        if self.mode != "POLICY":
            self.cmd = (0.0, 0.0, 0.0, "none", False, 0, False)
        if self.mode == "BOOT":
            return self.boot(tick)
        if self.mode == "POLICY":
            return self.policy_step(tick)
        return None if self.hold is None else self.write(self.hold, "hold")  # IDLE_HOLD, ESTOP: hold (none before adopt)

    def boot(self, tick):
        """BOOT -> IDLE_HOLD by adopt: once imu_ready latched and every joint's readback is a full cycle fresh."""
        if not self.imu.ready or self.joints is None:
            return None
        if tick - self.first_joint_tick < cfg.ADOPT_WAIT_TICKS:
            return None
        self.hold = self.joints.copy()  # all 12 measured angles first: the switch to joint mode is a no-op
        self.set_motor_speed = True  # every Phase 1 joint test set it first; the boot default is unknown
        self.change_mode("IDLE_HOLD", "adopt", owner="runtime")
        return self.write(self.hold, "adopt")

    def policy_step(self, tick):
        if self.ramp is not None:  # IDLE_HOLD -> POLICY: measured pose -> default pose
            start, end, k = self.ramp
            k += 1
            self.ramp[2] = k
            target = start + (end - start) * min(1.0, k / cfg.ADOPT_RAMP_TICKS)
            if k >= cfg.ADOPT_RAMP_TICKS:
                self.ramp, self.policy_tick, self.last_action = None, 0, np.zeros(io.ACTION_DIM)
                self.owner = "policy"
            return self.write(target, "ramp")
        vx, vy, wz, src, deadman, ttl_left, clamped = self.watch.command(tick)
        if self.imu_stale_active or self.battery.critical or self.stand_request_ticks is not None:
            vx = vy = wz = 0.0
            src = "watchdog"
        command = io.trained_command(vx, vy, wz)
        self.cmd = (float(command[0]), float(command[1]), float(command[2]), src, deadman, ttl_left, clamped)
        if self.stand_request_ticks is not None:
            self.stand_request_ticks += 1
            if self.stand_request_ticks >= cfg.STAND_TICKS:
                return self.to_idle_hold("requested")
        if self.battery.critical:
            self.critical_ticks = (self.critical_ticks or 0) + 1
            if self.critical_ticks >= cfg.STAND_TICKS:
                return self.to_idle_hold("battery_critical")
        block = self.imu.held
        roll, pitch = self.imu_cal.roll_pitch_rad(block)
        try:
            obs = io.build_obs(self.imu_cal.gyro_body_rps(block), io.projected_gravity(roll, pitch), command,
                               self.policy_tick, self.joints, self.last_action)
            action = np.asarray(self.policy(obs), dtype=np.float64)
            target = io.joint_targets_fw_deg(action)
        except ValueError as e:  # non-finite obs or action: a fault, never written
            self.reject(f"policy: {e}")
            return self.to_idle_hold("policy_fault")
        self.last_action = action
        self.policy_tick += 1
        return self.write(target, "policy")

    def write(self, target, source):
        out, n = self.clamp(target, self.last_written)  # no step limit on the first write (adopt)
        self.joints_clamped = n
        self.write_source = source
        counts = self.clamp_counts[source]
        counts["writes"] += 1
        counts["limit"] += self.clamp.last_limit
        counts["step"] += self.clamp.last_step
        self.last_written = out
        return out

    # ------------------------------------------------------------------------------------------- guards

    def check_stream(self, tick):
        if self.watch.check_lost(tick):
            self.event("cmd_stream_lost", ticks=self.watch.ticks_silent(tick))
        if self.mode == "POLICY" and self.watch.dead(tick):
            self.to_idle_hold("cmd_dead")

    def check_imu(self, tick):
        if self.imu.status == "never":
            return
        stale = self.imu.stale_ticks(tick)
        if stale >= cfg.IMU_STALE_TICKS and not self.imu_stale_active:
            self.imu_stale_active = True
            self.event("imu_frozen", frozen_ticks=stale)
        elif stale < cfg.IMU_STALE_TICKS and self.imu_stale_active:
            self.imu_stale_active = False
            self.event("imu_ok", frozen_ticks=0)
        if self.mode == "POLICY" and stale >= cfg.IMU_DEAD_TICKS:
            self.to_idle_hold("imu_dead")

    def tilt(self):
        """Tilt (deg) from the held block's own roll and pitch, through Brian's tilt_deg. None before any block."""
        if self.imu.held is None:
            return None
        r, p = (math.radians(self.imu.held[i] / bd.XGOLIB_RPY_PER_DEG) for i in (6, 7))
        return safety.tilt_deg(io.projected_gravity(r, p))  # symmetric in r, p and their signs

    def check_tilt(self, tick):
        tilt = self.tilt()
        if tilt is None or self.mode == "BOOT":
            return
        if tilt >= safety.FALL_TILT_DEG and self.fell_tick is None:
            self.fell_tick = tick
            self.event("fell", tilt_deg=round(tilt, 1), mode_before=self.mode)
            self.enter_estop(tick, "fell")  # holds; unload after FALL_UNLOAD_TICKS is blocked until M-24

    # --------------------------------------------------------------------------------------------- modes

    def request_mode(self, tick, request):
        if self.mode == "ESTOP":
            return self.reject_mode(request, "estop")
        if request == "POLICY":
            if self.mode != "IDLE_HOLD":
                return self.reject_mode(request, "walking" if self.mode == "POLICY" else f"from_{self.mode}")
            why = self.policy_blockers(tick)
            if why:
                return self.reject_mode(request, why)
            self.ramp = [self.hold.copy(), io.default_pose_fw_deg(), 0]
            self.stand_request_ticks = None
            self.watch.vel = None  # velocities seen before POLICY don't carry over
            self.change_mode("POLICY", "requested", owner="runtime")
        elif request == "IDLE_HOLD":
            if self.mode == "POLICY":
                if self.ramp is not None:
                    self.ramp = None
                    self.to_idle_hold("requested")
                elif self.stand_request_ticks is None:
                    self.stand_request_ticks = 0  # force zero velocity, then hold after STAND_TICKS
        elif request == "REST":
            self.reject_mode(request, "handoff_unmeasured")  # release is blocked until M-8 (failure-modes §15)

    def policy_blockers(self, tick):
        if self.policy is None:
            return "no_policy"
        if self.imu_cal is None:
            return "imu_unmeasured"
        if cfg.VELOCITY_TTL_MAX is None:
            return "velocity_ttl_max_unset"
        if not self.imu.ready:
            return "imu_not_ready"
        if self.imu_stale_active or self.imu.status != "live":
            return "imu_frozen"
        if self.battery.critical:
            return "battery_critical"
        if self.joints is None:
            return "no_joint_readback"
        return None

    def to_idle_hold(self, reason):
        self.hold = self.joints.copy() if self.joints is not None else self.last_written
        self.ramp, self.stand_request_ticks, self.critical_ticks = None, None, None
        self.cmd = (0.0, 0.0, 0.0, "watchdog", False, 0, False)
        self.change_mode("IDLE_HOLD", reason, owner="runtime")
        return self.write(self.hold, "hold")

    def enter_estop(self, tick, reason):
        if self.mode == "ESTOP":
            return
        if self.mode != "BOOT":  # in BOOT nothing is held and nothing will be: ESTOP blocks the adopt
            self.hold = self.joints.copy() if self.joints is not None else self.last_written
        self.ramp, self.stand_request_ticks = None, None
        self.estop_reason = reason
        self.event("estop", reason=reason)
        self.change_mode("ESTOP", reason, owner="runtime")

    def clear_estop(self, tick, src):
        if self.mode != "ESTOP":
            return
        if src != "teleop":
            return self.reject("clear_estop is honoured only from teleop")
        tilt = self.tilt()
        if tilt is not None and tilt >= safety.FALL_TILT_DEG:
            return self.reject("clear_estop: still fallen")
        if self.fell_tick is not None:
            self.fell_tick = None
            self.event("upright", tilt_deg=None if tilt is None else round(tilt, 1), mode_before="ESTOP")
        self.estop_reason = None
        self.event("estop_cleared", reason=src)
        if self.hold is None:  # e-stopped before the adopt: back to BOOT, which adopts as usual
            return self.change_mode("BOOT", "estop_cleared", owner="none")
        self.hold = self.joints.copy() if self.joints is not None else self.hold
        self.change_mode("IDLE_HOLD", "estop_cleared", owner="runtime")

    def change_mode(self, to, reason, owner):
        before = self.mode
        self.mode, self.owner = to, owner
        self.event("mode_changed", **{"from": before, "to": to, "reason": reason, "degraded": self.degraded()})

    def reject_mode(self, request, reason):
        self.reject(reason)
        self.event("action_result", request_id=None, status="rejected", reason=reason)

    def reject(self, reason):
        self.rejected += 1
        self.rejected_reason = reason

    # ----------------------------------------------------------------------------------------- telemetry

    def event(self, name, **detail):
        self.events.append((name, detail))

    def active(self):
        """Every paired Pi condition true right now, by its event name (interfaces §4)."""
        on = []
        if self.imu_stale_active:
            on.append("imu_frozen")
        if self.fell_tick is not None:
            on.append("fell")
        if self.battery.low:
            on.append("battery_low")
        if self.battery.critical:
            on.append("battery_critical")
        if self.mode == "ESTOP":
            on.append("estop")
        if self.watch.lost:
            on.append("cmd_stream_lost")
        return on

    def degraded(self):
        """Degraded notices, raised at mode entry (LESSONS C3)."""
        d = []
        if self.imu_stale_active:
            d.append("imu_frozen")
        if not cfg.REQUIRE_DEADMAN:
            d.append("deadman_off")
        if self.watch.lost:
            d.append("cmd_stream")
        if self.battery.critical:
            d.append("battery")
        if self.mode == "POLICY":
            d.append("hip_offsets_unmeasured")  # Brian 2026-12-30: 0 for now, MEASURE
        if self.mode == "ESTOP" and self.fell_tick is not None:
            d.append("fall_unload_unmeasured")  # M-24: the dog is held, not unloaded
        return d

    def clamp_summary(self):
        """Per write source: writes, and how many of them each clamp moved each joint (named, zeros left out)."""
        out = {}
        for source, c in self.clamp_counts.items():
            if c["writes"]:
                out[source] = {"writes": c["writes"],
                               "limit": {n: int(k) for n, k in zip(JOINT_NAMES, c["limit"]) if k},
                               "step": {n: int(k) for n, k in zip(JOINT_NAMES, c["step"]) if k}}
        return out
