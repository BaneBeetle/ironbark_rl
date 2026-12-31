# Deployment notes: Pi policy runtime (Phase 2A week 6)

Requirements found so far for the runtime that runs a trained policy on the dog. Nothing here is built yet. Each line names its source. Thresholds are Brian's calls when the runtime gets built; until then they're `# MEASURE:`.

## IMU (Brian, 2026-11-07)

- **The runtime needs an IMU sanity filter.** Brian: "the runtime needs an IMU sanity filter (reject zeroed/impossible vectors, detect freezes)."
  - Reject zeroed vectors: the 2026-11-07 `imu` run had 5 of 2000 `read_imu()` reads with a whole accel or gyro vector at exactly 0.00.
  - Reject impossible values: e.g. gyro (−1513.7, +1623.4, +768.8) °/s in the same run. `# MEASURE:` the limits (gyro range, how far |accel| may sit from 9.8 m/s²); Brian's call.
  - Detect freezes: the whole IMU block repeated exactly for ~1 s at a time (999–1004 ms; 85% of reads). `# MEASURE:` how many identical reads count as frozen, once the `imu --label still` and `imu-loop` reruns show the refresh at rest and at a policy's read rate.
  - Open (Brian's design): what the policy does while the IMU is rejected or frozen (hold the last good value? stop?).
- **Fallback option, not decided:** if the onboard IMU proves unusable, wire a separate IMU to the Pi over I2C and read it directly, bypassing the motion board. Brian: "If the onboard IMU proves unusable, the fallback is a separate I2C IMU wired directly to the Pi; log that as an option." (The Pi user `lolly` is already in the `i2c` group.)
- **Gyro units and bias** (V2 archive `MEASURED_FACTS.md` vs. xgolib source): xgolib divides the raw gyro by 16.4 (deg/s on the usual scale); V2 lists rad/s, raw, **not bias-subtracted**. The sim's `base_ang_vel` is bias-free rad/s. `# MEASURE:` the unit (rotate by a known angle, integrate) and the bias at rest before a policy uses the gyro.
- **Treat an exact 0.0 from any `read_*` as a possible failure sentinel** (V2 LESSONS A2; xgolib returns 0 on a failed read).
- **Wait for the IMU's gyro-bias sampling** after power-on before any motion: yaw reads exactly 0.0 until it's done, and moving the dog then corrupts the bias (V2 smoke log). The probe uses the same non-zero-yaw latch as `motor_controller.py`.

## Joints

- **Never call `calibration()`**: it's the servo calibration register and can corrupt servo zeros (V2 archive, vendor).
- **Joint map:** verified by Brian (`ironbark_rl/assets/s2_joint_map.py`). `# MEASURE:` each joint's sign and zero offset vs. the sim before deployment.
  - **Don't command all joints to 0°** (Brian, 2026-11-09): it may be unsafe and exceeds the probe's ±15° rule (`MAX_EXCURSION_DEG`).
  - **Solve the offsets from safe poses, compared against sim renders at the matching angles:** (1) the boot pose, which Brian photographs; (2) each joint's held +10° direction-test pose, with the foot direction answered as in `map`.
  - **Use the joint readback logged at each photo as the firmware angle** (Brian, 2026-11-09, via his advisor session: not 0/48/14). The no-`reset()` Phase 1 runs (`passive`, `map`) read hip −0.6 on all legs, thigh 39.4/40.0/46.9/45.6 and calf 19.3/19.3/19.8/20.3 (fl/fr/br/bl), not 0/48/14.
  - **Prior to check, not a measurement** (Brian, 2026-11-09, via his advisor session): in the 2026-11-07 `map` run "it actually went the correct direction, which is forward, not backwards." It isn't per joint, hips don't move fore/aft, and `map` goes −10° when a joint has no room above, so it pins no sign. Record each joint's direction.
  - **Fuller recollection, still not a measurement** (Brian, 2026-11-09, via his advisor session, two days after the run, not typed at the prompt): "I remember very clearly that the test, the servos or the legs went forward towards the head, all in good direction." "The four hips moved outwards, all of them." The `map` log shows every joint was commanded +10.0, so this covers all 12: firmware + moves thighs and calves toward the head and hips outward. In the sim (forward kinematics, three poses), + moves the foot back for thighs and calves and inward for all four hips. If the recollection holds, every joint's sign is −1. Each wiggle went +10° and back twice, so the out-move and the return are easy to swap in memory.
  - **Signs, from the `map --hold` run** (Brian, 2026-11-09; `joint_control_map_20261110-004750.jsonl`): "Calf and Thighs move back, and hips move outward. confirmed". Only fl (11, 12, 13) was held at +10°, and its answers were skipped at the prompt. He stopped the run during 21's wiggles: "all other joints move the same pattern". With the sim's kinematics, that makes the sign +1 for thighs and calves and −1 for hips (`XGO_SIGN` in `s2_joint_map.py`). The recollection above was wrong for thighs and calves and right for hips. The zero offsets are still open.
  - **How much zero-offset error costs, in sim** (`tools/offset_sensitivity.py`, 2026-11-09, Brian: "Yes, run it"). EXP-020's three seeds on the frozen scoreboard; each dog's joint frame is off by a fixed error, uniform in ±M per joint. Mean of seeds, change vs M = 0 (which reproduces the official score):

    | ±M | Planar err | Yaw err | Falls (dogs of 768) | Joint-target rate | CoT |
    |---|---|---|---|---|---|
    | 0° | 0.0317 | 0.0909 | 0 | 2.433 | 1.53 |
    | 2° | +8.6 % | +7.5 % | 0 | +0.1 % | +6.4 % |
    | 3° | +19 % | +17 % | 0 | +0.1 % | +8.5 % |
    | 5° | +49 % | +44 % | 1 | +0.5 % | +13 % |
    | 7° | +87 % | +79 % | 2 | +1.3 % | +13 % |
    | 10° | +160 % | +146 % | 21 | +3.8 % | +16 % |

    At ±2° the seed ranges still overlap M = 0's. From ±3° up they don't. Random per-joint errors only: a shared error per joint type (e.g. every thigh off by the same amount) isn't tested. The policy was trained without an observation-side bias. Raw results: `IRONBARK_RUNS/offset_sensitivity/`.
  - **The same error on every joint of one type** (`--shared`, same setup). This is the error an offset estimated per joint type, e.g. from the limits, would have. Sim angles: + is foot back for thighs and calves, foot inward for hips. Change vs M = 0, mean of seeds:

    | Shared error | Planar err | Yaw err | Falls (of 768) |
    |---|---|---|---|
    | thighs +3° / −3° | +40 % / +25 % | +10 % / +4 % | 0 / 0 |
    | thighs +5° / −5° | +88 % / +72 % | +22 % / +20 % | 0 / 0 |
    | thighs +10° / −10° | +261 % / +206 % | +114 % / +118 % | 26 / 0 |
    | calves +3° / −3° | +28 % / +12 % | +9 % / 0 % | 0 / 0 |
    | calves +5° / −5° | +62 % / +40 % | +18 % / +6 % | 0 / 0 |
    | calves +10° / −10° | +181 % / +136 % | +74 % / +47 % | 19 / 0 |
    | hips +3° / −3° | +12 % / +8 % | +52 % / +38 % | 0 / 0 |
    | hips +5° / −5° | +48 % / +16 % | +130 % / +89 % | 1 / 0 |
    | hips +10° / −10° | +321 % / +43 % | +444 % / +233 % | 527 / 0 |

    A shared ±3° already costs more than a random ±3° per joint. The limits' slack is ±10° for thighs, ±2.5° for calves and ±3.4° for hips.
  - **The boot readback repeats:** the start pose of the 12 non-`gait` Phase 1 runs spans calves 17.8–21.3°, thighs 36.9–40.6° (front) and 43.7–46.9° (back), hips −0.4 to −2.3°.
  - **Tools:** the probe's `map --hold` photographs the boot pose before anything is commanded, then holds each joint at +10° until Enter, with the foot direction answered while held. It logs a `photo_pose` event with the readback at each photo. A joint without +10° of room is skipped: never minus, never 0°. Every joint had 15° of room both ways from the boot pose in the `map` run. `tools/render_pose.py --deg fl_thigh=67.3` renders the sim at given joint angles (sim degrees, orthographic left/right/front/back views).
  - **Matching: measure link angles in each photo and compare with the same angles in the sim** (Brian, 2026-11-09, via his advisor session: "Yes, measure"; the other option was by eye against renders).
  - **Reference: the body line** (Brian, 2026-11-09: "Yes, body line"; the other option was vertical). In practice, the line through the front and rear hip-pitch screws, which the MJCF puts at the same height.
  - **Thigh and calf offsets from the boot photos** (`tools/photo_offsets.py`, 2026-11-09). Firmware − sim, deg (sign +1):

    | Leg | Thigh | Calf |
    |---|---|---|
    | fl | +0.4 | −0.5 |
    | fr | +0.2 | −2.6 |
    | br | +3.5 | −0.2 |
    | bl | +4.2 | +0.4 |

    - **Method.** A 3D fit to the hip screw, knee screw and foot centre of each near leg. It fits the camera pose per photo, all eight angles and the foot's depth.
    - **Validation.** The fit is best at a 26 mm-equivalent lens (the iPhone main camera), with 0.3 px rms. Read flat, the front calves came out ~20 % shorter than the rear ones on both sides. The cause: the phone was ~31 cm away and the foot sits deeper than the screws.
    - **Uncertainty (1 sd per value), by source:**
      - point placement (2 px): 0.3–1.0°;
      - the lens (24–28 mm): ≤ 0.5°;
      - the readback: up to 0.9° if the dog was power-cycled between the photos and the `map --hold` run. The photos have no readback of their own; the numbers use the readback from that run's boot_photo phase.
      - a front/rear hip difference: a 3° difference would bias a side by up to 1.8° but raise the fit error to ~1 px, so the real 0.3 px bounds it.
    - **The joint-limit guesses were off by 6–10°** (thigh −6, calf −5.5).
  - **Hips: not measured.** The front photo was taken from ~30° above.
    - Fitting the camera rotation plus the two front hips to 8 straight edges gives offsets of −1.3 to −3.4° (fl) and −1.7 to −3.4° (fr) with all edges.
    - Dropping any one body edge moves fl by up to 9°. That isn't usable at the ±2° the sensitivity tests call for.
    - **Decided: hips 0 for now** (Brian, 2026-12-30, relayed by his advisor session: "yeah send it and start the runtime"). `ZERO_OFFSET_DEG` in `s2_joint_map.py` carries 0 for all four hips, marked `# MEASURE:`.
      - Measure later only if real yaw tracking comes out clearly worse than sim, or when a real-hardware tracking number is needed: a foot-gap ruler measurement or a square-on front photo.
      - Brian's eye (splayed or pinched feet at boot or on the stand) is the check for gross errors only. It can't see ~3°, and a 3° error shared by all four hips costs +38–52 % yaw tracking error in sim (table above).
      - The hip-offset error goes into the randomization plan later; the range is Brian's call.
      - Still unknown: whether the dog was power-cycled between the boot photos and the `map --hold` run, so the thigh and calf values keep the extra 0.9° above.
- **Command all 12 joints together, starting from their measured angles.** The first `motor()` call puts the firmware in joint mode, and every joint then drives to its last joint-mode setpoint, so unsent joints jump (~8° seen). Source: Phase 1 `gait` run.
- **Round commands to the nearest byte:** xgolib's `conver2u8` truncates (up to 0.62° low). The probe adds half a byte step first (Brian, 2026-11-07).
- **Build `XGO_DOG(port, 115200, version="xgomini")` directly.** The `XGO()` factory (which `motor_controller.py` uses) calls `reset()`, which moves the dog.
- **`motor()` stops the firmware gait; `stop()` hands control back.** The runtime and `motor_controller.py` can't both drive the dog.

## Safety: if the Pi hangs (Brian, 2026-11-07)

Source: `v2-archive/findings/2026-09-30-pi-hang.md`. On 2026-09-30 the Pi dropped off the network mid-session (no mDNS, ping or SSH; steady green LED; cause never found: brownout, Wi-Fi drop or kernel hang). **The motion board keeps executing the last command** (V2 smoke Q1: `forward()` ran the whole 8 s window), and the watchdog that sends `stop()` runs on the Pi, so it can't stop the dog. A PC-side deadman can't either: its stops go through the Pi.

Brian's requirements before any policy deployment:

1. **Test what the board does when the Pi stops sending mid-motion, in joint mode and in gait mode, dog on the stand.** Not built yet. Open questions it answers: does a joint-mode setpoint just hold (expected) and does the gait keep walking (V2 says yes)? Does the board have any timeout of its own (none is documented)?
2. **Every motion session has a physical kill switch within reach:** the power switch or a battery disconnect.
3. **Log enough before and during each session that a hang leaves evidence.** From the finding:
   - make the Pi's journal persistent (`/var/log/journal` exists), so `journalctl -b -1` after recovery shows the previous boot;
   - log `vcgencmd get_throttled` periodically during the session (its undervoltage bits clear on reboot);
   - log Wi-Fi state (`iw wlan0 get power_save`, signal strength);
   - reserve DHCP addresses or use hostnames for both hosts (`raspberrypi.local` worked).

Notes:
- xgolib's timed commands (`move_x(step, runtime=…)` and the like) don't survive a Pi hang: they `time.sleep(runtime)` on the Pi and then send 0 (read in `xgolib_dog.py`). Only a board-side timeout would, and none is known.
- On 2026-11-07 the Pi was unreachable twice (at the start of the session and right after the Phase 1 probe run). Brian: both times he had powered it off; neither was a hang.

## Sessions

- **Battery:** 99% -> 79% in ~3 min of intermittent motion in V2; the dog locks out at <= 9%, so a full charge lasts roughly 13 min of that use. Plugging in the charger cuts power (no tethered runs). Log `battery_pct` in every run (the probe does). (V2 archive LESSONS A5.)

## Timing the sim was trained with

- 12-joint command rate: 102 Hz max (wire-bound); 55.6 Hz with one `read_motor()` per loop. A 50 Hz policy loop with a joint read and an IMU read is tight; `imu-loop` measures it.
- Command delay modeled as 40 ms (EXP-009). Joint readback modeled as a 130 ms round-robin sample-and-hold (EXP-010). The runtime should feed the policy the raw stale readings the same way the sim does (the obs-parity test, week 6).

Results behind these lines: [phase1-joint-control-results.md](phase1-joint-control-results.md), [phase1-xgolib-api.md](phase1-xgolib-api.md).
