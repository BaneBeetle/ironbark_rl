"""Every Pi safety threshold, each with its tag (interfaces.md §10): measured / vendor / trained / design / MEASURE.

The design numbers are Brian's, set 2026-11-08 (decisions.md §3.1) unless the tag says otherwise. A constant that is
None is not set yet: using it raises, and the behaviour that needs it is refused at mode entry.
Constraints between constants are checked by check() at startup (LESSONS B4).

Written by Claude (2026-12-30).
"""

import os

# --- command stream (failure-modes §1) ---
VELOCITY_TTL_TICKS = 15  # design: Brian 2026-11-08. The PC's default ttl_ticks per velocity message (300 ms)
CMD_LOST_TICKS = 50  # design: Brian 2026-11-08. No S1 message this long -> cmd_stream_lost (1 s)
CMD_DEAD_TICKS = 250  # design: Brian 2026-11-08. No S1 message this long -> IDLE_HOLD (5 s)
BRAIN_VELOCITY_TTL_MAX = 100  # design: Brian 2026-11-08. Cap on ttl_ticks from src "brain" (2 s)
# design: Brian 2026-12-31. interfaces §7 caps every velocity's ttl_ticks at this; decisions §3 had no value.
# 25 ticks = 0.5 s: at a 0.3 m/s walk the dog goes at most 15 cm blind if the sender goes quiet. Above the PC's
# default (15), so one lost 20 Hz message doesn't stop the dog; below CMD_LOST_TICKS (50). oracle-questions.md Q1.
VELOCITY_TTL_MAX = 25
# design: Brian 2026-11-08 (`true` until D-14's conditions are met). The Pi env var may only make it stricter.
REQUIRE_DEADMAN = True if os.environ.get("REQUIRE_DEADMAN", "true").lower() != "false" else False
# trained: the sim's command ranges (D-8): m/s, m/s, rad/s, body frame.
VELOCITY_RANGE = {"vx": (-0.5, 0.6), "vy": (-0.3, 0.3), "wz": (-0.8, 0.8)}

# --- IMU sanity filter (failure-modes §4) ---
IMU_FREEZE_READS = 3  # design: Brian 2026-11-08. Identical blocks in a row -> frozen (120 ms at 25 Hz reads)
GYRO_MAX_DPS = 1000.0  # design: Brian 2026-11-08. |gyro| above this (xgolib units) -> rejected; outliers 1514-1623
IMU_STALE_TICKS = 75  # design: Brian 2026-11-08. Frozen/rejected this long -> velocity zero; > longest freeze (50)
IMU_DEAD_TICKS = 150  # design: Brian 2026-11-08. Frozen/rejected this long -> IDLE_HOLD
# Plausibility (Brian 2026-12-31, Oracle Q13: "Yes, use those"). On 2026-12-31 a whole boot read int16 rails; the
# rules above passed 5 % of those blocks. These two pass none of them and keep 98-99 % of good blocks.
XGOLIB_ACCEL_G = 9.8  # vendor: xgolib accel = int16 / 16384 * 9.8 (m/s^2); the dead boot read exactly -19.6
ACCEL_RAIL_MPS2 = 32767 / 16384 * XGOLIB_ACCEL_G - 1e-3  # vendor scale: an accel axis this big is an int16 rail
GYRO_RAIL_XGOLIB = 32767 / 16.4 - 1e-2  # vendor: gyro = int16 / 16.4; the dead boot read -1998.05 = -32768 / 16.4
# design: Brian 2026-12-31. |accel| outside this band (in g) -> rejected: the dog at rest reads 1.00-1.01 g, the dead
# boot's unpinned blocks didn't, and the good boot's junk blocks read ~0.06 g.
IMU_ACCEL_MIN_G = 0.5
# MEASURE: footstrike peaks on the first floor walk (log |a| per block); a walking dog may pass 1.5 g and lose blocks.
# Safe for the feet-in-the-air test: no footstrikes there.
IMU_ACCEL_MAX_G = 1.5
# design: Brian 2026-12-31. imu_ready latches after this many plausible fresh blocks in a row (then a nonzero yaw):
# a dead IMU can't fake 25 in a row. ~1 s at 25 Hz reads; a freeze's repeats don't count, so the good 2026-12-31
# boot replayed at 40 ms reads took a median 2.1 s, p95 7.1 s, worst 10.1 s. The dead boots never got there.
IMU_READY_BLOCKS = 25

# --- tilt cutoff: FALL_TILT_DEG and is_fallen are Brian's, from metrics.py (one definition, D-6) ---
FALL_UNLOAD_TICKS = 100  # design: Brian 2026-11-08. Hold -> unload after a fall. Unload is blocked until M-24

# --- joints (architecture §3.3) ---
JOINT_MARGIN_DEG = 3.0  # design: Brian 2026-11-08. Stay this far inside xgolib's MOTOR_LIMIT
JOINT_STEP_MAX_DEG = 12.0  # design: Brian 2026-11-08. Max target change per tick (servo spec 0.1 s/60 deg)
MOTOR_SPEED = 255  # measured: every Phase 1 joint test ran at 255; the sim's 40 ms command delay came from them

# --- handoffs (architecture §3.2) ---
ADOPT_WAIT_TICKS = 8  # measured: one full 12-joint readback cycle is 126-144 ms; 8 ticks = 160 ms
ADOPT_RAMP_TICKS = 50  # design: Brian 2026-11-08. Measured pose -> the policy's default pose (1 s)
STAND_TICKS = 25  # design: Brian 2026-11-08. Zero velocity this long before POLICY -> IDLE_HOLD (0.5 s)

# --- battery (failure-modes §7) ---
BATTERY_LOW_PCT = 20  # design: Brian (T3)
BATTERY_REARM_PCT = 30  # design: Brian (T3): battery_low re-arms above 30 %
BATTERY_CRITICAL_PCT = 12  # design: Brian 2026-11-08. Firmware lockout at 9 %
BATTERY_EVERY_TICKS = 250  # design: Brian 2026-11-08. On its own tick, with no other read (5 s)

# --- telemetry (interfaces §4, §5) ---
HEALTH_EVERY_TICKS = 50  # design (architecture §3.1): health at 1 Hz


def check():
    """Raise ValueError if the constants break the constraints written between them."""
    if not VELOCITY_TTL_TICKS < CMD_LOST_TICKS < CMD_DEAD_TICKS:
        raise ValueError("need VELOCITY_TTL_TICKS < CMD_LOST_TICKS < CMD_DEAD_TICKS")
    if VELOCITY_TTL_MAX is not None and VELOCITY_TTL_TICKS > VELOCITY_TTL_MAX:
        raise ValueError("need VELOCITY_TTL_TICKS <= VELOCITY_TTL_MAX: the PC's default ttl must fit under the cap")
    if not IMU_STALE_TICKS < IMU_DEAD_TICKS:
        raise ValueError("need IMU_STALE_TICKS < IMU_DEAD_TICKS")
    if IMU_STALE_TICKS <= 50:
        raise ValueError("IMU_STALE_TICKS must exceed the longest measured freeze (1004 ms = 50 ticks)")
    if not 0.0 < IMU_ACCEL_MIN_G < 1.0 < IMU_ACCEL_MAX_G:
        raise ValueError("need 0 < IMU_ACCEL_MIN_G < 1 < IMU_ACCEL_MAX_G: a dog at rest reads 1 g")
    if IMU_READY_BLOCKS < IMU_FREEZE_READS:
        raise ValueError("need IMU_READY_BLOCKS >= IMU_FREEZE_READS: ready must take longer than a freeze takes to spot")
    if not BATTERY_CRITICAL_PCT < BATTERY_LOW_PCT < BATTERY_REARM_PCT:
        raise ValueError("need BATTERY_CRITICAL_PCT < BATTERY_LOW_PCT < BATTERY_REARM_PCT")
    if BATTERY_EVERY_TICKS % 2:
        raise ValueError("BATTERY_EVERY_TICKS must be even: the battery tick replaces an IMU tick")
