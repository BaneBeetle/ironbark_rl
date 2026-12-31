#!/usr/bin/env python3
"""Phase 1 joint-control feasibility probe. Runs ON THE PI. Brian runs it; Claude never does.

Every subcommand opens the servo UART and can move the servos. Before each run: dog on a stand with
all four feet off the ground, motor_controller stopped, a hand on the power switch.

  cd ~/ironbark && .venv/bin/python joint_control_probe.py read                    # readback latency + max rate; no joint commands
  cd ~/ironbark && .venv/bin/python joint_control_probe.py imu --label still       # IMU refresh rate; no joint commands
  cd ~/ironbark && .venv/bin/python joint_control_probe.py imu-probe               # read-only: 0x61, int16 IMU registers, slow reads
  cd ~/ironbark && .venv/bin/python joint_control_probe.py imu-loop                # IMU in a policy-like loop (holds all 12 joints)
  cd ~/ironbark && .venv/bin/python joint_control_probe.py imu-axes                # M-3 + M-25: you tilt and turn the dog by hand; read-only
  cd ~/ironbark && .venv/bin/python joint_control_probe.py map                     # wiggle each joint id; you name the leg/joint
  cd ~/ironbark && .venv/bin/python joint_control_probe.py map --hold              # + photos: boot pose, then each joint held at +10 deg
  cd ~/ironbark && .venv/bin/python joint_control_probe.py passive --leg 1         # torque OFF on one leg, move it by hand
  cd ~/ironbark && .venv/bin/python joint_control_probe.py step --joints leg1      # step response per joint, per motor_speed
  cd ~/ironbark && .venv/bin/python joint_control_probe.py sine --joints leg1      # tracking vs. frequency
  cd ~/ironbark && .venv/bin/python joint_control_probe.py rate --read-every 1     # 12-joint command rate (also --read-every 0)
  cd ~/ironbark && .venv/bin/python joint_control_probe.py gait --joint 12         # firmware gait vs. motor(): which wins

Questions (docs/phase1-xgolib-api.md): max sustained 12-joint motor() rate; read_motor() latency and
rate; is readback the measured position or an echo of the setpoint (`passive`); step delay and rise
time vs. motor_speed; what motor() does while the firmware gait runs and how reset() hands back.
Not covered (needs xgolib internals, after the source read): one multi-register write, 2 Mbaud.

Output: <out-dir>/joint_control_<test>_<date>.jsonl. One header line, then one line per sample
(optional write, then one read_motor()) or event, then a footer. Fetch with scp into
docs/measurements/ on the PC; the analysis runs there.

Timing: every test length is a sample count, never seconds (Pi-side rule: no wall-clock logic).
The clock is only logged: time.perf_counter_ns() before and after every write and every read.
The date in the file name and header is a label.

Safety: nothing is commanded until the IMU has finished its power-on gyro-bias sampling (yaw reads
exactly 0.0 until then; moving the dog during it corrupts the bias, V2 smoke log). The first joint
command sends all 12 leg joints their measured angles (otherwise unsent joints jump to their last
joint-mode setpoints, measured 2026-11-07). Every command is
clamped to the joint's measured start pose +- MAX_EXCURSION_DEG and to xgolib's MOTOR_LIMIT minus
LIMIT_MARGIN_DEG. The probe aborts if a command at the start pose moves anything
(HOLD_DRIFT_ABORT_DEG), or if a step moves a joint other than the one commanded (READ_ORDER wrong).
On exit, Ctrl+C or error it re-sends the start pose (step/sine/rate), re-enables torque (passive),
or stops the gait and calls reset() (gait).

Written by Claude (2026-11-07). The xgolib block was checked against the Pi's xgolib 1.1.10
source; the probe refuses to run if xgolib_dog.py's hash differs.
"""

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import platform
import select
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

# ---------------------------------------------------------------------------------------------
# xgolib facts the probe depends on, read from the Pi's source (2026-11-07), never from memory:
# ~/ironbark/.venv/lib/python3.13/site-packages/xgolib/xgolib_dog.py, dist xgolib 1.1.10.
# If that file's hash changes, every test refuses to open the port until this block is rechecked.
# ---------------------------------------------------------------------------------------------
API_VERIFIED_SHA256 = "4371a423707b8225f1866ee01fa66ab9a57e5db9a7c42129bec51e15b94daaa8"  # xgolib_dog.py
# read_motor(): index i < 12 is MOTOR_ID[i] with MOTOR_LIMIT[i % 3]; 12..14 are the arm (rows 3..5).
# motor() uses the same MOTOR_ID list. An unpack failure (1 s busy-poll timeout) returns [].
READ_ORDER = [11, 12, 13, 21, 22, 23, 31, 32, 33, 41, 42, 43, 51, 52, 53]
# __motor(index): leg joints use MOTOR_LIMIT[(index - 1) % 3], i.e. by joint position 1/2/3.
LIMIT_ROW = {1: 0, 2: 1, 3: 2}
# move_x(step) maps step over +-VX_LIMIT (25, xgomini) to one byte; the source gives no physical unit.
# motor_controller uses up to 14 (V2_FORWARD_STEP_MAX). Proposed by Claude; Brian's call.
GAIT_PROBE_STEP = 5.0
GAIT_STEP_MAX = 14.0  # never above what motor_controller already uses (V2_FORWARD_STEP_MAX)
IMU_STATE_REGISTER = 0x61  # XGOorder["IMU"]; Yahboom's protocol: "IMU state", read/write, 0 close / 1 self-stable
COMMAND_ROUNDING = "nearest"  # XgoLink.write adds half a byte step; logs before 2026-11-07 evening are "truncate"
IMU_READY_MAX_READS = 5000  # read_yaw() polls before giving up. MEASURE: bias-sampling length after power-on

# Leg joint ids, leg 1-4 x joint 1-3 (xgolib numbering, docs/phase1-xgolib-api.md). Arm ids 51-53 unused.
LEG_IDS = [11, 12, 13, 21, 22, 23, 31, 32, 33, 41, 42, 43]

# Safety envelope. Proposed by Claude; Brian's call.
MAX_EXCURSION_DEG = 15.0  # no command goes further than this from the joint's measured start pose
LIMIT_MARGIN_DEG = 3.0  # stay this far inside MOTOR_LIMIT: xgolib clamps silently at the limit
HOLD_DRIFT_ABORT_DEG = 3.0  # commanding the start pose must not move any leg joint more than this

# Stimulus sizes. Proposed by Claude; Brian's call.
STEP_AMP_DEG = 10.0  # ~20x joint 1's byte resolution (0.51 deg), so the edge stands well above quantization
SINE_AMP_DEG = 10.0  # same reasoning as the step
RATE_AMP_DEG = 3.0  # all 12 joints move at once in `rate`: keep it small
MOTOR_SPEED_MAX = 255  # top of motor_speed()'s 1..255 range. MEASURE: does 255 mean fastest? `step --speeds`

# Test lengths in samples (one sample = an optional write + one read_motor()).
# MEASURE: samples per second. `read` measures it (the docs' wire arithmetic gives ~3-4 ms per read).
SETTLE_SAMPLES = 40  # reads before a test; their median per joint is the start ("hold") pose
# Readback refresh, measured 2026-11-07: read_motor() answers in ~3.6 ms, but the firmware re-polls
# each servo only every ~105 ms (round-robin), so a reading can be up to ~105 ms (~28 reads) stale.
PRE_SAMPLES = 100  # quiet reads after commanding the hold pose: >= 3 refreshes, so the last joint has settled
STILL_CHECK_TAIL = 40  # the drift check uses only the last 40 reads (> 1 refresh): earlier ones can be stale
STEP_SAMPLES = 150  # reads after each step edge. MEASURE: must outlast the rise; check in the plots
MAP_WIGGLES = 2  # `map`: out-and-back moves per joint before asking (r repeats)
# `map --hold`: reads logged per photo before logging stops; the pose stays held until Enter either way.
# 20000 reads x ~3.6 ms ~ 73 s (read latency measured 2026-11-07). Bounds the log, not the hold.
PHOTO_MAX_SAMPLES = 20000
READ_SAMPLES = 2000  # `read`: back-to-back read_motor() calls
IMU_SAMPLES = 2000  # `imu`: reads per phase (read_imu blocks, then read_roll/read_pitch alternating)
IMU_PROBE_SAMPLES = 1000  # `imu-probe`: read_imu + 3 int16 reads per iteration (~12 ms each, ~12 s)
IMU_STATE_READS = 5  # `imu-probe`: reads of register 0x61
SLOW_IMU_ITERS = 300  # `imu-probe` slow phase: ~30 s, long enough for several ~1 s freezes
# read_motor() calls between slow IMU reads: 26 x 3.6 ms + 4.1 ms ~ 100 ms (Brian's ~100 ms).
# MEASURE: the actual spacing comes from the logged timestamps.
SLOW_IMU_PAD_READS = 26
IMU_LOOP_ITERS = 1500  # `imu-loop`: policy-like iterations (~20 ms each, so ~30 s: still, then tilting)
# `imu-axes` (M-3, M-25): read_imu() back to back, measured ~4.6 ms each, so 13000 reads is ~60 s, M-3's bias window.
IMU_AXES_STILL_READS = 13000
IMU_AXES_MAX_READS = 20000  # per hand-moved step (~90 s); Enter normally ends it first
# (phase, what Brian does). Each starts on Enter and ends on Enter, so the motion and the hold are both logged.
IMU_AXES_STEPS = (
    ("nose_down", "tilt the dog NOSE DOWN about 30 deg, slowly, and hold it there ~3 s"),
    ("level_1", "bring it back LEVEL and hold ~3 s"),
    ("left_down", "tilt the dog's LEFT side DOWN about 30 deg (its own left), slowly, and hold ~3 s"),
    ("level_2", "bring it back LEVEL and hold ~3 s"),
    ("yaw_ccw_90", "turn the dog (on its stand, flat on the table) 90 deg COUNTER-clockwise seen from above, "
     "from one table edge to the other, over ~5 s, and hold ~3 s"),
    ("yaw_cw_90", "turn it back 90 deg CLOCKWISE to the first edge, over ~5 s, and hold ~3 s"),
)
PASSIVE_MAX_SAMPLES = 20000  # `passive`: upper bound; Enter ends it earlier
SINE_PERIODS = "200,100,50,25"  # sine periods in samples; the analysis converts to Hz with the logged clock
SINE_CYCLES = 3  # cycles per period: enough to fit gain and phase
RATE_ITERS = 2000  # `rate`: 12-joint writes; long enough to fill the UART buffer and see steady state
RATE_PERIOD = 100  # `rate` sine period, in iterations
GAIT_SAMPLES = 300  # reads per gait-test phase. MEASURE: reset() and gait start must settle within it


class ProbeError(RuntimeError):
    """A safety check failed: stop the test, restore, and log why."""


def ns():
    return time.perf_counter_ns()  # monotonic; only logged, never used to decide anything


class XgoLink:
    """Every xgolib call the probe makes, in one place (checked against xgolib_dog.py, see the block above)."""

    def __init__(self, port, baud):
        # Importing xgolib runs only definitions (no port access). XGO_DOG directly, not the XGO()
        # factory: with version "auto" the factory probes bauds and calls reset(), which moves the dog.
        from xgolib import xgolib_dog

        self.xd = xgolib_dog
        # Opens the port, reads firmware/yaw, sets the global XGOparam limits by firmware. No motion.
        self.dog = xgolib_dog.XGO_DOG(port, baud, version="xgomini", verbose=False)
        self.last_u8 = None  # raw bytes of the last good read_motor()

    def write(self, ids, deg):
        # xgolib's conver2u8 truncates: int(255 / range * (deg - lo)). Adding half a byte step first
        # makes that round-to-nearest, so commanding a read-back angle sends the same byte (Brian, 2026-11-07).
        nudged = [d + 0.5 * self.byte_step(j) for j, d in zip(ids, deg)]
        self.dog.motor(ids, nudged)  # one write-only packet per joint (register 0x50 + i), no ack
        table = self.xd.XGOorder["MOTOR_ANGLE"]  # xgolib keeps the last byte sent per joint here
        return [table[READ_ORDER.index(j) + 1] for j in ids]  # exact bytes on the wire

    def byte_step(self, jid):
        lo, hi = self.xd.XGOparam["MOTOR_LIMIT"][LIMIT_ROW[jid % 10]]
        return (hi - lo) / 255

    def read(self):
        deg = list(self.dog.read_motor())  # [] when __unpack times out (1 s busy-poll)
        self.last_u8 = list(self.dog.rx_data[: len(deg)]) if deg else None
        return deg

    def yaw(self):
        return self.dog.read_yaw()  # 0 while the IMU samples gyro bias (and on a failed read)

    def imu_block(self):
        # read_imu(): 24-byte register 0x65. unpack_imu -> accel xyz (int16 / 16384 * 9.8, m/s^2),
        # gyro xyz (int16 / 16.4, deg/s), roll/pitch/yaw (float deg / 180 * 3.14, ~rad). [] on failure.
        return list(self.dog.read_imu())

    def imu_state(self):
        """Register 0x61, self-stabilization (0 off, 1 on). A read request only (mode 0x02).

        xgolib has no public reader for it, so this calls xgolib's private __read/__unpack exactly the way
        its own read_battery() does. Returns None if the reply doesn't arrive.
        """
        self.dog._XGO_DOG__read(IMU_STATE_REGISTER, 1)
        return int(self.dog.rx_data[0]) if self.dog._XGO_DOG__unpack() else None

    def imu_int16(self, axis):
        return self.dog.read_imu_int16(axis)  # registers 0x66-0x68 ("roll"/"pitch"/"yaw"), int16; [] on failure

    def set_imu_mode_off(self):
        self.dog.imu(0)  # writes 0x61 = 0: the firmware stops its own leg corrections (Brian: only if 0x61 reads 1)

    def roll(self):
        return self.dog.read_roll()  # float deg, rounded to 2 dp; 0 on failure

    def pitch(self):
        return self.dog.read_pitch()

    def speed(self, value):
        self.dog.motor_speed(value)  # 0..255 (0 becomes 1); "only effective when controlling servos separately"

    def unload(self, leg):
        self.dog.unload_motor(leg)  # 1..4 legs, 5 arm

    def load(self, leg):
        self.dog.load_motor(leg)

    def reset(self):
        self.dog.reset()  # action(255): stop and return every parameter to its initial state

    def gait_forward(self, step):
        self.dog.move_x(step)  # VX register, step clipped to +-VX_LIMIT

    def gait_stop(self):
        self.dog.stop()  # move_x(0), move_y(0), mark_time(0), turn(0)

    def firmware(self):
        return self.dog.read_firmware()

    def battery(self):
        return self.dog.read_battery()

    def limits(self):
        rows = self.xd.XGOparam["MOTOR_LIMIT"]  # module global, chosen by firmware letter in XGO_DOG.__init__
        return {jid: tuple(rows[LIMIT_ROW[jid % 10]]) for jid in LEG_IDS}


class Recorder:
    """JSONL writer: header, samples and events, footer. Line-buffered so a crash keeps the data."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.f = open(path, "w", encoding="utf-8", buffering=1)
        self.n = 0

    def write(self, kind, **fields):
        self.f.write(json.dumps({"type": kind, "n": self.n, **fields}, default=str) + "\n")
        self.n += 1

    def close(self):
        self.f.close()


class Session:
    """One test run: logs every write and read, owns the hold pose and the safety checks."""

    def __init__(self, link, rec):
        self.link, self.rec = link, rec
        self.limits = link.limits()  # {motor id: (lo, hi)} deg, xgolib's MOTOR_LIMIT
        self.hold = {}  # {motor id: deg}, measured start pose
        self.touched = set()  # joints this run has commanded: restore re-sends their hold
        self.n_clamped = 0
        self.n_bad_reads = 0
        self.read_t = []  # (t0, t1) of every read, for the end-of-run summary only

    def event(self, name, **fields):
        self.rec.write("event", name=name, t=ns(), **fields)

    def band(self, jid):
        """Allowed command range: hold +- excursion, inside the limit margin."""
        lo, hi = self.limits[jid]
        h = self.hold[jid]
        return max(lo + LIMIT_MARGIN_DEG, h - MAX_EXCURSION_DEG), min(hi - LIMIT_MARGIN_DEG, h + MAX_EXCURSION_DEG)

    def room(self, jid):
        """(room below hold, room above hold) in deg. Negative: the hold pose is already outside the margin."""
        lo, hi = self.band(jid)
        return self.hold[jid] - lo, hi - self.hold[jid]

    def step_sign(self, jid, amp):
        down, up = self.room(jid)
        if min(down, up) < 0:
            return None  # hold sits inside the limit margin: never command this joint
        if up >= amp:
            return 1
        if down >= amp:
            return -1
        return None

    def sine_ok(self, jid, amp):
        return min(self.room(jid)) >= amp

    def clamp(self, jid, deg):
        lo, hi = self.band(jid)
        return min(max(deg, lo), hi)

    def write(self, targets, clamp=True):
        ids = list(targets)
        req = [round(float(targets[j]), 3) for j in ids]
        sent = [round(self.clamp(j, d), 3) for j, d in zip(ids, req)] if clamp else req
        self.n_clamped += sum(a != b for a, b in zip(req, sent))
        t0 = ns()
        u8 = self.link.write(ids, sent)
        t1 = ns()
        self.touched.update(ids)
        return {"ids": ids, "req_deg": req, "deg": sent, "u8": u8, "t0": t0, "t1": t1}

    def read(self):
        t0 = ns()
        deg = self.link.read()
        t1 = ns()
        ok = len(deg) == len(READ_ORDER)
        self.n_bad_reads += not ok
        self.read_t.append((t0, t1))
        u8 = getattr(self.link, "last_u8", None) if ok else None
        return {"t0": t0, "t1": t1, "deg": [round(float(d), 3) for d in deg], "u8": u8, "ok": ok}

    def wait_imu_ready(self):
        """Command nothing until yaw is non-zero: the same latch motor_controller uses (a state, not a timer)."""
        for i in range(IMU_READY_MAX_READS):
            yaw = self.link.yaw()
            if yaw:
                self.event("imu_ready", reads=i + 1, yaw=yaw)
                return
        raise ProbeError(f"yaw still 0.0 after {IMU_READY_MAX_READS} reads: IMU bias sampling not done; rerun later")

    def tick(self, phase, targets=None, read=True, clamp=True, **tags):
        cmd = self.write(targets, clamp) if targets else None
        rd = self.read() if read else None
        self.rec.write("sample", phase=phase, cmd=cmd, read=rd, **tags)
        return rd

    def segment(self, phase, targets, n, **tags):
        """Command once (if targets), then read n samples in total. Returns the reads."""
        reads = [self.tick(phase, targets, **tags)]
        reads += [self.tick(phase, **tags) for _ in range(n - 1)]
        return reads

    def measure_hold(self, phase="settle"):
        good = [r["deg"] for r in (self.tick(phase) for _ in range(SETTLE_SAMPLES)) if r["ok"]]
        if len(good) < SETTLE_SAMPLES // 2:
            raise ProbeError(f"only {len(good)}/{SETTLE_SAMPLES} good reads while settling")
        self.hold = {jid: statistics.median(r[i] for r in good) for i, jid in enumerate(READ_ORDER)}
        self.rec.write("hold", deg=self.hold)

    def max_dev(self, reads):
        """{leg joint id: max |deg - hold|} over the good reads."""
        dev = {jid: 0.0 for jid in LEG_IDS}
        for r in reads:
            if r and r["ok"]:
                for i, jid in enumerate(READ_ORDER):
                    if jid in dev:
                        dev[jid] = max(dev[jid], abs(r["deg"][i] - self.hold[jid]))
        return dev

    def check_still(self, reads, what):
        dev = self.max_dev(reads[-STILL_CHECK_TAIL:])  # only reads that had time to refresh
        worst = max(dev, key=dev.get)
        if dev[worst] > HOLD_DRIFT_ABORT_DEG:
            raise ProbeError(f"{what}: joint {worst} moved {dev[worst]:.1f} deg after commanding the hold pose")

    def check_mover(self, reads, jid):
        dev = self.max_dev(reads)
        mover = max(dev, key=dev.get)
        self.event("mover", commanded=jid, moved=mover, dev_deg=round(dev[mover], 3))
        if dev[mover] <= HOLD_DRIFT_ABORT_DEG:
            raise ProbeError(f"commanded joint {jid}, but no joint moved more than {HOLD_DRIFT_ABORT_DEG} deg")
        if mover != jid:
            raise ProbeError(f"commanded joint {jid}, but joint {mover} moved most: READ_ORDER is wrong")

    def adopt(self):
        """Send every leg joint its measured angle, before any single-joint command.

        Measured 2026-11-07 (gait test): the first motor() call puts the firmware in joint mode, and
        every joint then drives to its *last* joint-mode setpoint, so joints not in that call can jump
        (~8 deg seen). Sending all 12 at their current angles first makes that switch a no-op.
        The 12 packets take ~9.7 ms on the wire; joints later in the burst can still twitch in between.
        """
        reads = self.segment("adopt", {j: self.hold[j] for j in LEG_IDS}, PRE_SAMPLES, clamp=False)
        self.check_still(reads, "adopting the start pose")

    def restore(self):
        if self.touched:
            self.segment("restore", {j: self.hold[j] for j in sorted(self.touched)}, PRE_SAMPLES, clamp=False)


# ------------------------------------------------------------------------------------- tests


def run_read(s, args, ui):
    s.segment("read", None, args.samples)


def run_imu(s, args, ui):
    """Back-to-back IMU reads; no joint commands. Refresh rate = how often each channel's value changes.

    --set-imu-mode 0 (Brian: only if imu-probe read 0x61 = 1) first turns self-stabilization off and reads
    0x61 back. It's the one write this test can send.
    """
    if getattr(args, "set_imu_mode", None) is not None:
        before = imu_call(s, "imu_state", "read_0x61", s.link.imu_state)
        s.event("set_imu_mode", value=0, before=before)
        s.link.set_imu_mode_off()
        after = imu_call(s, "imu_state", "read_0x61", s.link.imu_state)
        s.event("imu_state", values=[before, after])
        print(f"register 0x61: {before} -> imu(0) -> {after}")
    calls = {"read_imu": s.link.imu_block, "read_roll": s.link.roll, "read_pitch": s.link.pitch}
    for phase, names in (("imu_block", ["read_imu"]), ("roll_pitch", ["read_roll", "read_pitch"])):
        for k in range(args.samples):
            name = names[k % len(names)]  # roll_pitch alternates the two registers
            t0 = ns()
            value = calls[name]()
            t1 = ns()
            s.rec.write("imu", phase=phase, call=name, t0=t0, t1=t1, v=value)


def imu_call(s, phase, call, fn, **tags):
    """One timed IMU read, logged as an `imu` row."""
    t0 = ns()
    value = fn()
    t1 = ns()
    s.rec.write("imu", phase=phase, call=call, t0=t0, t1=t1, v=value, **tags)
    return value


def run_imu_probe(s, args, ui):
    """Brian's read-only IMU checks (2026-11-07), dog still on the stand. Sends no commands, only read requests:
    1. register 0x61 (self-stabilization state), IMU_STATE_READS times;
    2. read_imu() alongside read_imu_int16 roll/pitch/yaw every iteration: do the int16 registers freeze too?
    3. slow: one read_imu() per ~100 ms, paced by read_motor() calls through the serial link (no clock).
    """
    states = [imu_call(s, "imu_state", "read_0x61", s.link.imu_state) for _ in range(IMU_STATE_READS)]
    s.event("imu_state", values=states)
    verdict = "ON: run `imu --label still-imu0 --set-imu-mode 0` next" if 1 in states else (
        "off" if set(states) == {0} else "unclear (see the log)")
    print(f"register 0x61 (self-stabilization): {states} -> {verdict}")
    print(f"alongside: {args.samples} x (read_imu + read_imu_int16 roll/pitch/yaw). Keep the dog still.")
    for i in range(args.samples):
        imu_call(s, "alongside", "read_imu", s.link.imu_block, i=i)
        for axis in ("roll", "pitch", "yaw"):
            imu_call(s, "alongside", f"int16_{axis}", lambda a=axis: s.link.imu_int16(a), i=i)
    print(f"slow: {args.slow_iters} x (read_imu + {args.pad_reads} read_motor), ~100 ms each. Keep the dog still.")
    for i in range(args.slow_iters):
        imu_call(s, "slow", "read_imu", s.link.imu_block, i=i)
        for _ in range(args.pad_reads):
            s.tick("slow_pad")  # read_motor() only: it's what spaces the IMU reads


def run_imu_loop(s, args, ui):
    """Policy-like loop, Brian's IMU rerun 2: every iteration holds all 12 joints (one 12-joint write), then
    read_motor() and read_imu(), the reads a deployed 50 Hz policy needs. The serial link paces it (~20 ms);
    no clock. Brian presses Enter when he starts tilting the dog, and again when he stops (logged as marks).
    """
    try:
        s.adopt()
        holds = {j: s.hold[j] for j in LEG_IDS}
        print("Keep the dog still. Press Enter when you start tilting it slowly, and Enter again when you stop.")
        marks = 0
        for i in range(args.iters):
            s.tick("loop", holds, clamp=False, i=i)  # 12-joint write + read_motor(), like a policy step
            t0 = ns()
            value = s.link.imu_block()
            t1 = ns()
            s.rec.write("imu", phase="loop", call="read_imu", t0=t0, t1=t1, v=value, i=i)
            if ui["stop"]():  # Enter: a state check, not a timer
                marks += 1
                s.event("mark", i=i, count=marks)
                print(f"  mark {marks} at iteration {i}")
    finally:
        s.restore()


def run_imu_axes(s, args, ui):
    """M-3 (gyro unit and bias) and M-25 (IMU axes and roll/pitch signs vs. the sim's body frame). Read-only.

    No joint commands: the firmware keeps its boot pose. Brian tilts and turns the whole dog by hand, on its
    stand, while read_imu() runs back to back. First a still, level stretch (bias, level gravity), then the
    IMU_AXES_STEPS, each from Enter to Enter. tools/imu_axes_report.py turns the log into the board -> body
    axis map, the gyro unit (90 deg turns against the integrated gyro and the yaw change) and the bias.
    Refuses to run if the firmware's self-stabilization (0x61) is on: it would move the legs on a tilt.
    """
    state = imu_call(s, "imu_state", "read_0x61", s.link.imu_state)
    s.event("imu_state", values=[state])
    if state != 0:
        raise ProbeError(f"register 0x61 reads {state}: self-stabilization may move the legs when you tilt the dog")
    print(f"Dog LEVEL on its stand, hands off: {args.still_reads} reads (~1 min). Press Enter to start.")
    ui["prompt"]("")
    for i in range(args.still_reads):
        imu_call(s, "still", "read_imu", s.link.imu_block, i=i)
    for phase, what in IMU_AXES_STEPS:
        ui["prompt"](f"Next: {what}. Press Enter, then do it; press Enter again when done. ")
        s.event("step_start", phase=phase)
        for i in range(args.max_reads):
            imu_call(s, phase, "read_imu", s.link.imu_block, i=i)
            if ui["stop"]():
                break
        else:
            s.event("step_cap", phase=phase, reads=args.max_reads)
            print(f"  {phase}: log full after {args.max_reads} reads, moving on")
        s.event("step_end", phase=phase)
    print("Done. Leave the dog level.")


def run_passive(s, args, ui):
    leg = args.leg
    s.segment("loaded", None, PRE_SAMPLES, leg=leg)
    s.event("unload", leg=leg)
    s.link.unload(leg)
    try:
        print(f"Torque is OFF on leg {leg}. Move its joints slowly by hand, one at a time. Press Enter when done.")
        for _ in range(args.max_samples):
            s.tick("unloaded", leg=leg)
            if ui["stop"]():
                break
        ui["prompt"]("Put the leg back near its start pose, then press Enter to turn torque back on. ")
    finally:
        s.event("load", leg=leg)
        s.link.load(leg)  # never leave a leg limp: the next session may put the dog on the ground
    s.segment("reloaded", None, STEP_SAMPLES, leg=leg)


def run_step(s, args, ui):
    try:
        s.adopt()
        for speed in args.speeds:
            s.event("motor_speed", speed=speed)
            s.link.speed(speed)
            for jid in args.joints:
                sign = s.step_sign(jid, args.amp_deg)
                if sign is None:
                    s.event("skip", joint=jid, reason="no room for the step inside the safety band", room=s.room(jid))
                    print(f"skip joint {jid}: no room for a {args.amp_deg} deg step")
                    continue
                tags = {"joint": jid, "speed": speed}
                s.check_still(s.segment("pre", {jid: s.hold[jid]}, PRE_SAMPLES, **tags), f"joint {jid}")
                up = s.segment("up", {jid: s.hold[jid] + sign * args.amp_deg}, args.samples, **tags)
                s.check_mover(up, jid)
                s.segment("down", {jid: s.hold[jid]}, args.samples, **tags)
    finally:
        s.restore()


def run_sine(s, args, ui):
    try:
        s.adopt()
        s.event("motor_speed", speed=args.speed)
        s.link.speed(args.speed)
        for jid in args.joints:
            if not s.sine_ok(jid, args.amp_deg):
                s.event("skip", joint=jid, reason="no room for +-amp inside the safety band", room=s.room(jid))
                print(f"skip joint {jid}: no room for +-{args.amp_deg} deg")
                continue
            s.check_still(s.segment("pre", {jid: s.hold[jid]}, PRE_SAMPLES, joint=jid), f"joint {jid}")
            for period in args.periods:
                for k in range(args.cycles * period):
                    target = s.hold[jid] + args.amp_deg * math.sin(2 * math.pi * k / period)
                    s.tick("sine", {jid: target}, joint=jid, period=period, k=k)
                s.segment("post", {jid: s.hold[jid]}, PRE_SAMPLES, joint=jid, period=period)
    finally:
        s.restore()


def run_rate(s, args, ui):
    blocked = [jid for jid in LEG_IDS if not s.sine_ok(jid, args.amp_deg)]
    if blocked:
        raise ProbeError(f"joints {blocked} have no room for +-{args.amp_deg} deg; `rate` needs all 12")
    try:
        s.event("motor_speed", speed=args.speed)
        s.link.speed(args.speed)
        s.check_still(s.segment("pre", {j: s.hold[j] for j in LEG_IDS}, PRE_SAMPLES), "all legs")
        for i in range(args.iters):
            offset = args.amp_deg * math.sin(2 * math.pi * i / args.period)
            read = args.read_every > 0 and i % args.read_every == 0
            s.tick("rate", {j: s.hold[j] + offset for j in LEG_IDS}, read=read, i=i)
        s.segment("post", {j: s.hold[j] for j in LEG_IDS}, PRE_SAMPLES)
    finally:
        s.restore()


def run_gait(s, args, ui):
    jid = args.joint
    try:
        s.event("reset")
        s.link.reset()
        s.segment("reset_settle", None, args.samples)
        s.measure_hold("hold_after_reset")
        s.adopt()  # without it the other 11 joints jump to their old joint-mode setpoints (2026-11-07)
        sign = s.step_sign(jid, args.amp_deg)
        if sign is None:
            raise ProbeError(f"joint {jid}: no room for a {args.amp_deg} deg step after reset()")
        s.segment("idle_joint_up", {jid: s.hold[jid] + sign * args.amp_deg}, args.samples, joint=jid)
        s.segment("idle_joint_down", {jid: s.hold[jid]}, args.samples, joint=jid)
        s.event("gait_on", step=args.gait_step)
        s.link.gait_forward(args.gait_step)
        s.segment("gait", None, args.samples)
        s.segment("gait_joint_up", {jid: s.hold[jid] + sign * args.amp_deg}, args.samples, joint=jid)
        s.segment("gait_joint_down", {jid: s.hold[jid]}, args.samples, joint=jid)
        s.event("gait_off")
        s.link.gait_stop()
        s.segment("gait_stopped", None, args.samples)
    finally:
        s.event("reset_end")
        s.link.gait_stop()
        s.link.reset()  # hand control back to the firmware's default stand
        s.segment("reset_end", None, args.samples)


MAP_LEGS = ("fl", "fr", "br", "bl")  # front-left, front-right, back-right, back-left: the dog's own left and right
MAP_PARTS = ("hip", "thigh", "calf")  # hip: sideways swing; thigh: upper leg; calf: lower leg
MAP_DIRS = {"hip": ("out", "in"), "thigh": ("fwd", "back"), "calf": ("fwd", "back")}  # where the foot moves
_OPPOSITE = {"out": "in", "in": "out", "fwd": "back", "back": "fwd"}


def parse_map_answer(text):
    """'fl thigh fwd' -> ("fl", "thigh", "fwd"); 'r' / 's' pass through; anything else -> None."""
    words = text.strip().lower().split()
    if words in (["r"], ["s"]):
        return words[0]
    if len(words) == 3 and words[0] in MAP_LEGS and words[1] in MAP_PARTS and words[2] in MAP_DIRS[words[1]]:
        return tuple(words)
    return None


def photo(s, phase, ui, max_samples, **tags):
    """Keep reading while Brian photographs the pose; Enter ends it. Logs the pose the photo shows.

    Zero offsets come from these photos vs. sim renders (Brian, 2026-11-09), with the readback logged at each
    photo as the firmware angle. The logged pose is the per-joint median of the last STILL_CHECK_TAIL good reads
    before Enter: reads that had time to refresh. Nothing is commanded here. If the log fills first, it still
    waits for Enter: the boot photo must never run into the wiggles while Brian walks round the dog.
    """
    reads = []
    for _ in range(max_samples):
        reads.append(s.tick(phase, **tags))
        if ui["stop"]():
            break
    else:
        s.event("photo_cap", phase=phase, samples=max_samples, **tags)  # logging stops; the pose is still held
        ui["prompt"]("Photo log is full; the pose is still held. Press Enter when done: ")  # blocks: nothing moves
    good = [r["deg"] for r in reads[-STILL_CHECK_TAIL:] if r["ok"]]
    pose = {jid: round(statistics.median(g[i] for g in good), 3) for i, jid in enumerate(READ_ORDER)} if good else None
    s.event("photo_pose", phase=phase, deg=pose, reads=len(good), **tags)


def run_map(s, args, ui):
    """Wiggle one xgolib joint id at a time; Brian says which physical leg/joint moved and where the foot went.

    Before any policy deployment (Brian, 2026-11-07): the sim-joint <-> xgolib-id mapping stays # MEASURE:
    until this run confirms it; Claude then locks it in a tested config.

    --hold (zero offsets, Brian 2026-11-09): photograph the boot pose first, then hold each joint at
    +amp until Enter for its photo, and answer the foot direction while it is still held. Never 0 deg,
    never minus: a joint without +amp of room is skipped.
    """
    answers = {}
    try:
        if args.hold:
            print()
            print("Photograph the boot pose now (nothing is commanded yet). Press Enter when done.")
            photo(s, "boot_photo", ui, args.hold_max_samples)
        s.adopt()
        s.event("motor_speed", speed=args.speed)
        s.link.speed(args.speed)
        for jid in args.joints:
            sign = s.step_sign(jid, args.amp_deg)
            if sign is None:
                s.event("skip", joint=jid, reason="no room for the wiggle inside the safety band", room=s.room(jid))
                print(f"skip joint {jid}: no room for a {args.amp_deg} deg wiggle")
                continue
            if args.hold and sign != 1:
                s.event("skip", joint=jid, reason="no room above for the +amp photo hold", room=s.room(jid))
                print(f"skip joint {jid}: no room for a +{args.amp_deg:g} deg hold")
                continue
            while True:
                print(f"\nJoint {jid}: {args.wiggles} wiggles of {args.amp_deg:g} deg. Watch which foot moves, and where.")
                tags = {"joint": jid}
                s.check_still(s.segment("pre", {jid: s.hold[jid]}, PRE_SAMPLES, **tags), f"joint {jid}")
                for _ in range(args.wiggles):
                    s.check_mover(s.segment("up", {jid: s.hold[jid] + sign * args.amp_deg}, args.samples, **tags), jid)
                    s.segment("down", {jid: s.hold[jid]}, args.samples, **tags)
                if args.hold:
                    held = s.hold[jid] + args.amp_deg
                    s.check_mover(s.segment("photo_settle", {jid: held}, PRE_SAMPLES, **tags), jid)
                    print(f"Joint {jid} is held at +{args.amp_deg:g} deg. Photograph it, then press Enter.")
                    photo(s, "joint_photo", ui, args.hold_max_samples, **tags)
                answer = None
                while answer is None:
                    answer = parse_map_answer(ui["prompt"](
                        f"Joint {jid}: '<leg> <joint> <where the foot went>', legs {'/'.join(MAP_LEGS)}, joints "
                        "hip (out/in) thigh (fwd/back) calf (fwd/back); r = wiggle again, s = skip: "))
                    if answer is None:
                        print("  not understood, e.g. 'fl thigh fwd'")
                if args.hold:
                    s.segment("photo_release", {jid: s.hold[jid]}, PRE_SAMPLES, **tags)  # back to the boot pose
                if answer == "r":
                    continue
                if answer == "s":
                    s.event("map_skip", joint=jid)
                    break
                leg, part, seen = answer
                plus = seen if sign > 0 else _OPPOSITE[seen]  # the wiggle went in the minus direction if sign < 0
                answers[jid] = {"leg": leg, "part": part, "plus_dir": plus}
                s.event("map_answer", joint=jid, leg=leg, part=part, seen_dir=seen, wiggle_sign=sign, plus_dir=plus)
                break
    finally:
        s.restore()
        taken = defaultdict(list)
        for jid, a in answers.items():
            taken[(a["leg"], a["part"])].append(jid)
        duplicates = {f"{leg} {part}": ids for (leg, part), ids in taken.items() if len(ids) > 1}
        s.event("map_summary", answers=answers, duplicates=duplicates)
        print(json.dumps({"map": answers, "duplicates": duplicates}, indent=1))


TESTS = {"read": run_read, "imu": run_imu, "imu-probe": run_imu_probe, "imu-loop": run_imu_loop, "imu-axes": run_imu_axes, "map": run_map, "passive": run_passive, "step": run_step, "sine": run_sine, "rate": run_rate, "gait": run_gait}


# ---------------------------------------------------------------------------------- plumbing


def installed_xgolib():
    try:
        return importlib.metadata.version("xgolib")  # reads package metadata; does not import xgolib
    except importlib.metadata.PackageNotFoundError:
        return None


def xgolib_dog_sha256():
    spec = importlib.util.find_spec("xgolib")  # locates the package without executing it
    if spec is None or spec.origin is None:
        return None
    return hashlib.sha256((Path(spec.origin).parent / "xgolib_dog.py").read_bytes()).hexdigest()


def check_api_verified():
    if API_VERIFIED_SHA256 is None or READ_ORDER is None or LIMIT_ROW is None:
        sys.exit("xgolib API block not verified yet (top of this file). Claude fills it from the Pi's source first.")
    found = xgolib_dog_sha256()
    if found != API_VERIFIED_SHA256:
        sys.exit(f"xgolib_dog.py hash {found} != verified {API_VERIFIED_SHA256}: xgolib changed, recheck the API block")


def motor_controller_running():
    try:
        out = subprocess.run(["pgrep", "-f", "motor_controller"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        return None  # no pgrep: the safety prompt asks Brian to check by hand
    return [int(p) for p in out.split() if int(p) != os.getpid()]


def enter_pressed():
    ready, _, _ = select.select([sys.stdin], [], [], 0)  # non-blocking: a state check, not a timer
    if ready:
        sys.stdin.readline()
    return bool(ready)


def safe_call(fn):
    try:
        return fn()
    except Exception as e:  # header info only: never worth aborting for
        return {"error": repr(e)}


def parse_joints(text):
    if text == "all":
        return list(LEG_IDS)
    if text.startswith("leg"):
        leg = int(text[3:])
        if leg not in (1, 2, 3, 4):
            raise argparse.ArgumentTypeError(f"no leg {leg}")
        return [10 * leg + 1, 10 * leg + 2, 10 * leg + 3]
    ids = [int(t) for t in text.split(",")]
    bad = [j for j in ids if j not in LEG_IDS]
    if bad:
        raise argparse.ArgumentTypeError(f"not leg joints: {bad}")
    return ids


def parse_ints(text):
    return [int(t) for t in text.split(",")]


def build_parser():
    p = argparse.ArgumentParser(description="Phase 1 joint-control probe (Brian runs it; moves servos).")
    p.add_argument("--port", default="/dev/ttyAMA0")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--out-dir", type=Path, default=Path("measurements"))
    sub = p.add_subparsers(dest="test", required=True)
    r = sub.add_parser("read", help="back-to-back read_motor(); no joint commands")
    r.add_argument("--samples", type=int, default=READ_SAMPLES)
    im = sub.add_parser("imu", help="back-to-back IMU reads; no joint commands")
    im.add_argument("--samples", type=int, default=IMU_SAMPLES)
    im.add_argument("--label", default=None, help="free text kept in the header, e.g. still")
    im.add_argument("--set-imu-mode", type=int, choices=[0], default=None,
                    help="first send imu(0): self-stabilization off (only if imu-probe read 0x61 = 1)")
    ip = sub.add_parser("imu-probe", help="read-only: 0x61 state, int16 IMU registers alongside read_imu, slow reads")
    ip.add_argument("--samples", type=int, default=IMU_PROBE_SAMPLES)
    ip.add_argument("--slow-iters", type=int, default=SLOW_IMU_ITERS)
    ip.add_argument("--pad-reads", type=int, default=SLOW_IMU_PAD_READS)
    ip.add_argument("--label", default=None, help="free text kept in the header")
    il = sub.add_parser("imu-loop", help="policy-like loop: hold all 12 joints, read_motor + read_imu each step")
    il.add_argument("--iters", type=int, default=IMU_LOOP_ITERS)
    il.add_argument("--label", default=None, help="free text kept in the header")
    ia = sub.add_parser("imu-axes", help="M-3 + M-25: tilt and turn the dog by hand; read-only, no joint commands")
    ia.add_argument("--still-reads", type=int, default=IMU_AXES_STILL_READS)
    ia.add_argument("--max-reads", type=int, default=IMU_AXES_MAX_READS)
    ia.add_argument("--label", default=None, help="free text kept in the header")
    mp = sub.add_parser("map", help="wiggle each joint id; say which physical leg/joint moved")
    mp.add_argument("--joints", type=parse_joints, default=parse_joints("all"))
    mp.add_argument("--amp-deg", type=float, default=STEP_AMP_DEG)
    mp.add_argument("--wiggles", type=int, default=MAP_WIGGLES)
    mp.add_argument("--samples", type=int, default=STEP_SAMPLES)
    mp.add_argument("--speed", type=int, default=MOTOR_SPEED_MAX)
    mp.add_argument("--hold", action="store_true",
                    help="photos for zero offsets: boot pose first, then each joint held at +amp until Enter")
    mp.add_argument("--hold-max-samples", type=int, default=PHOTO_MAX_SAMPLES)
    pa = sub.add_parser("passive", help="torque off on one leg; move it by hand")
    pa.add_argument("--leg", type=int, choices=[1, 2, 3, 4], required=True)
    pa.add_argument("--max-samples", type=int, default=PASSIVE_MAX_SAMPLES)
    st = sub.add_parser("step", help="step response per joint and motor_speed")
    st.add_argument("--joints", type=parse_joints, default=parse_joints("leg1"))
    st.add_argument("--amp-deg", type=float, default=STEP_AMP_DEG)
    st.add_argument("--speeds", type=parse_ints, default=[MOTOR_SPEED_MAX])
    st.add_argument("--samples", type=int, default=STEP_SAMPLES)
    si = sub.add_parser("sine", help="sine tracking per joint and period")
    si.add_argument("--joints", type=parse_joints, default=parse_joints("leg1"))
    si.add_argument("--amp-deg", type=float, default=SINE_AMP_DEG)
    si.add_argument("--periods", type=parse_ints, default=parse_ints(SINE_PERIODS))
    si.add_argument("--cycles", type=int, default=SINE_CYCLES)
    si.add_argument("--speed", type=int, default=MOTOR_SPEED_MAX)
    ra = sub.add_parser("rate", help="all 12 joints commanded every iteration")
    ra.add_argument("--amp-deg", type=float, default=RATE_AMP_DEG)
    ra.add_argument("--iters", type=int, default=RATE_ITERS)
    ra.add_argument("--read-every", type=int, default=1, help="read_motor() every N writes; 0 = never")
    ra.add_argument("--period", type=int, default=RATE_PERIOD)
    ra.add_argument("--speed", type=int, default=MOTOR_SPEED_MAX)
    ga = sub.add_parser("gait", help="motor() while the firmware gait runs")
    ga.add_argument("--joint", type=int, default=12, choices=LEG_IDS)
    ga.add_argument("--amp-deg", type=float, default=STEP_AMP_DEG)
    ga.add_argument("--gait-step", type=float, default=GAIT_PROBE_STEP)
    ga.add_argument("--samples", type=int, default=GAIT_SAMPLES)
    return p


def validate(args):
    amp = getattr(args, "amp_deg", None)
    if amp is not None and not 0 < amp <= MAX_EXCURSION_DEG:
        sys.exit(f"--amp-deg must be in (0, {MAX_EXCURSION_DEG}]")
    for v in getattr(args, "speeds", []) + [getattr(args, "speed", MOTOR_SPEED_MAX)]:
        if not 1 <= v <= MOTOR_SPEED_MAX:
            sys.exit(f"motor_speed must be in 1..{MOTOR_SPEED_MAX}")
    if any(p < 4 for p in getattr(args, "periods", [])):
        sys.exit("sine periods need at least 4 samples")
    if getattr(args, "wiggles", 1) < 1:
        sys.exit("--wiggles must be >= 1")
    if getattr(args, "hold_max_samples", 1) < 1:
        sys.exit("--hold-max-samples must be >= 1")
    if getattr(args, "read_every", 0) < 0:
        sys.exit("--read-every must be >= 0")
    if args.test == "gait" and not 0 < abs(args.gait_step) <= GAIT_STEP_MAX:
        sys.exit(f"--gait-step must be in (0, {GAIT_STEP_MAX}] in magnitude")


def confirm(prompt):
    running = motor_controller_running()
    if running:
        sys.exit(f"motor_controller is running (pids {running}). Stop it first: it owns the servo UART.")
    print("SAFETY: dog on a stand, all four feet off the ground; hand on the power switch.")
    if running is None:
        print("        pgrep not found: check by hand that motor_controller is NOT running.")
    if prompt("Type 'yes' to open the servo port and start: ").strip().lower() != "yes":
        sys.exit("aborted")


def summarize(s):
    lat = [(t1 - t0) / 1e6 for t0, t1 in s.read_t]
    if len(s.read_t) < 2:
        return {"reads": len(s.read_t)}
    span_s = (s.read_t[-1][1] - s.read_t[0][0]) / 1e9
    return {
        "reads": len(s.read_t),
        "read_latency_ms_median": round(statistics.median(lat), 3),
        "read_latency_ms_max": round(max(lat), 3),
        "reads_per_s": round((len(s.read_t) - 1) / span_s, 1) if span_s > 0 else None,
    }


def run(args, link, ui):
    stamp = time.strftime("%Y%m%d-%H%M%S")  # label only
    rec = Recorder(args.out_dir / f"joint_control_{args.test}_{stamp}.jsonl")
    s = Session(link, rec)
    rec.write(
        "header", test=args.test, args=vars(args), date=stamp, host=platform.node(), python=platform.python_version(),
        xgolib=installed_xgolib(), xgolib_dog_sha256=safe_call(xgolib_dog_sha256), firmware=safe_call(link.firmware),
        command_rounding=COMMAND_ROUNDING,
        battery=safe_call(link.battery), read_order=READ_ORDER, limits=s.limits, clock="perf_counter_ns",
        safety={"max_excursion_deg": MAX_EXCURSION_DEG, "limit_margin_deg": LIMIT_MARGIN_DEG,
                "hold_drift_abort_deg": HOLD_DRIFT_ABORT_DEG},
    )
    interrupted, error = False, None
    try:
        s.wait_imu_ready()  # before anything moves, even by hand (passive)
        if args.test != "gait":
            s.measure_hold()  # gait measures its hold after reset()
        TESTS[args.test](s, args, ui)
    except KeyboardInterrupt:
        interrupted = True
    except Exception as e:  # ProbeError or anything else: logged in the footer, then re-raised as exit 1
        error = f"{type(e).__name__}: {e}"
    summary = summarize(s)
    rec.write("footer", interrupted=interrupted, error=error, n_clamped=s.n_clamped, n_bad_reads=s.n_bad_reads,
              battery=safe_call(link.battery), **summary)
    rec.close()
    print(json.dumps({"file": str(rec.path), "interrupted": interrupted, "error": error,
                      "n_clamped": s.n_clamped, "n_bad_reads": s.n_bad_reads, **summary}, indent=1))
    return 1 if error else 0


def main(argv=None, link=None, ui=None):
    args = build_parser().parse_args(argv)
    validate(args)
    ui = ui or {"prompt": input, "stop": enter_pressed}
    if link is None:  # the real dog
        check_api_verified()
        confirm(ui["prompt"])
        link = XgoLink(args.port, args.baud)
    return run(args, link, ui)


if __name__ == "__main__":
    sys.exit(main())
