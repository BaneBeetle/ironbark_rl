# Pi runtime: questions for the Oracle

Places where `docs/architecture/` is silent, or disagrees with a measurement, found while building
`pi/ironbark_runtime/` (2026-12-30/31). Each says what was built meanwhile. Nothing here is decided.
Thresholds are Brian's calls; those items are marked **Brian**.

1. **`VELOCITY_TTL_MAX` has no value** (interfaces §7 and §10 name it; decisions §3 doesn't set it).
   **Answered by Brian, 2026-12-31: 25 ticks (0.5 s).** His reason: at a 0.3 m/s walk, the dog goes at most
   15 cm blind if the sender goes quiet. It is above the default `VELOCITY_TTL_TICKS` (15), with room for one
   lost 20 Hz message, and below `CMD_LOST_TICKS` (50), so one message can't outlive the lost-stream alarm.
   Built: `safety_config.VELOCITY_TTL_MAX = 25`; `check()` enforces `VELOCITY_TTL_TICKS ≤ VELOCITY_TTL_MAX`.
   For the Oracle: should decisions §3 and interfaces §10 carry the value?
   Still open: `BRAIN_VELOCITY_TTL_MAX` (100) is above both `CMD_LOST_TICKS` and now `VELOCITY_TTL_MAX`, so
   the brain cap never binds. Which cap is meant to win?
2. **§9 says `base_ang_vel` is the body-frame gyro. The trained policy saw `(−wx, −wy, +wz)`.** The sim's IMU
   site sits on `base_model`, which is turned 180° about z from `base`. Checked by setting `qvel` in the sim.
   Built: the Pi matches training (`policy_io.SIM_GYRO_AXES`), and the parity test passes. Should §9 say
   "as trained"? Should the sim be fixed at the next retrain? That would change the obs of every new policy.
3. **Where the ramp runs.** §3.2's adopt writes the measured pose. Built: BOOT adopts and holds that pose. The
   ramp to the policy's default pose (`ADOPT_RAMP_TICKS`) runs on IDLE_HOLD → POLICY.
4. **What IDLE_HOLD holds after POLICY.** The mode table says the measured angles. Mid-stride, those lag by up
   to ~130 ms (round-robin readback), so holding them steps the servos back to a pose they already left.
   Holding the last angles written is the alternative. Built: measured angles, as the doc says.
5. **A failed read stalls the loop.** When xgolib's `unpack` times out, it busy-polls for up to 1 s inside the
   tick, which makes ~50 overrun ticks. The board keeps the last setpoint meanwhile (assumed until M-1). The
   §3.1 tick budget assumes reads succeed. Built: overruns are counted and never caught up. Accept this, or
   patch the timeout? Patching would change a vendor call.
6. **No schema for `clear_estop` or `noop`** in §7. Built: `clear_estop` carries `{src, reason}` like
   `estop`; `noop` is the bare envelope.
7. **File location.** §10 says `pi/safety_config.py`. Built as `pi/ironbark_runtime/safety_config.py`, inside
   the runtime package.
8. **Size.** The runtime is 1520 lines, against LESSONS A1's "~600 lines, ask what is being ported". By file:
   arbiter 332, loop 336, safety 205, board 171, messages 166, policy_io 154, policy 76, safety_config 65.
   Nothing is ported from V2. Most of the lines are telemetry and the refusals for unmeasured handoffs.
9. **Fall response.** failure-modes says: hold, then unload after `FALL_UNLOAD_TICKS`. Unload waits on M-24
   (§15). Built: a fall enters ESTOP and holds, and `degraded` shows `fall_unload_unmeasured`.
10. **Gyro bias isn't subtracted.** The trained gyro noise is ±1.0 rad/s, far above any plausible bias. M-3
    measures it. **Brian:** subtract it or not, once measured?
11. **`health.pi.throttled_hex` needs `vcgencmd`,** a subprocess that is too slow for the 50 Hz loop. Built:
    sysfs and `/proc` reads only, with null where the file is missing (it may be missing on the Pi 5). Should
    a separate Pi process own it over I1?
12. **The joint clamps vs the trained policy (data for Brian's `JOINT_STEP_MAX_DEG` and `JOINT_MARGIN_DEG`).**
    Setup: EXP-020-s43 in sim, 14 commands × 16 dogs × 9 s, scoring conditions (noise off), firmware degrees,
    0 falls.
    - Targets beyond `MOTOR_LIMIT` − 3°: 0–0.34 % of ticks per joint. Most often fr hip (0.34 %) and bl thigh
      (0.33 %).
    - Steps over 12°/tick: 0.01–2.8 % of steps, mostly calves (fr 2.8 %, fl 2.3 %, bl 1.0 %). Largest step 25°.
    - With training noise on: up to 0.44 % and 3.8 %.

    The policy never trained with either clamp. The step clamp acts on the target, while the sim's actuator
    model limited the motion. **Brian:** keep 12°/tick, or loosen it for the first feet-in-the-air test?
13. **failure-modes §4 has no rule for an IMU that answers with saturated values.** On 2026-12-31 the IMU read
    int16 rails for a whole boot: 95 % of blocks had all accel axes at −19.6 m/s² and all gyro axes at
    −1998.05 (logs `docs/measurements/joint_control_imu-axes_20261231-*.jsonl`). §4's filter (zero vector,
    |gyro| > `GYRO_MAX_DPS`, freezes, nonzero yaw) accepts the 5 % of blocks that aren't pinned, and `imu_ready`
    latches on the first of them. Replayed through the arbiter with a calibration, POLICY is entered 12 times and
    held until `imu_dead` each time. Built: nothing yet. POLICY is refused today only because the IMU calibration
    is unmeasured.
    **Answered by Brian, 2026-12-31** ("Yes, use those", relayed by his advisor session):
    - Reject any block with an axis at an int16 rail, and any block with |a| outside 0.5–1.5 g. His reason: on
      the real logs this blocks 100 % of the dead-IMU blocks and keeps over 99 % of good data. The 1.5 g upper
      bound is a starting value, `# MEASURE:` after the first floor walk (footstrike peaks are unmeasured).
    - `imu_ready` after 25 plausible blocks in a row (and the first nonzero yaw, as before). His reason: a dead
      IMU can't fake 25 in a row. He was first told "about 1 s"; the replay at the runtime's 40 ms cadence gives a
      median of 2.1 s, p95 7.1 s and a worst case of 10.1 s on a good boot, because freeze repeats don't count.
      Shown that, against 10 (under 1 s typical, 2.6 s worst; both block the dead boot), he kept it: "Keep 25
      then". The wait is paid once at boot and buys margin against a partly-working sensor.
    - Not put to him, built as follows: a freeze's repeated blocks neither count toward the 25 nor reset them; a
      rejected block in POLICY holds the last accepted one (§4 as written); rejected blocks are counted by reason.
    For the Oracle: should §4 and interfaces §10 carry these? Should a dead IMU at BOOT block `adopt` as well as
    POLICY? (Built: `adopt` waits for `imu_ready`, so it does.)
