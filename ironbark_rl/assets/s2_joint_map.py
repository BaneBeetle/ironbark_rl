"""Which S2 sim joint each xgolib servo id drives. Verified on the real dog.

Brian, 2026-11-07 (Pi clock 2026-11-08 00:14), probe `map` run
docs/measurements/joint_control_map_20261108-001412.jsonl: each id was wiggled 10 deg on its own
(the readback confirmed each id moved only its own channel), and Brian named the leg and joint:
"11 was fl calf, 12 is fl thigh, 13 is fl hip, 21 is fr calf, 22 is fr thigh, 23 is fr hip, 31 is br calf,
32 is br thigh, 33 is br hip, 41 is bl calf, 42 is bl thigh, 43 is bl hip".
So xgolib legs 1-4 are fl, fr, br, bl (the vendor MJCF's order) and joints 1-3 are calf, thigh, hip.

Signs: XGO_SIGN below, from Brian's `map --hold` run (2026-11-09).
Zero offsets: ZERO_OFFSET_DEG below. Thighs and calves from the boot photos (2026-11-09); hips 0, not measured.
"""

# Where the foot goes when the xgolib angle increases. Brian, 2026-11-09, probe `map --hold`
# (docs/measurements/joint_control_map_20261110-004750.jsonl): "Calf and Thighs move back, and hips move
# outward. confirmed". Held at +10 deg (readback +10.7, +10.0, +9.2) on fl only: 11, 12, 13. Every answer was
# skipped at the prompt, so this is his word, not a logged answer. He stopped the run during 21's wiggles:
# "I stopped it cuz all other joints move the same pattern".
FIRMWARE_PLUS_FOOT_DIR = {"calf": "back", "thigh": "back", "hip": "out"}

XGO_ID_TO_SIM_JOINT = {
    11: "fl_calf_joint", 12: "fl_thigh_joint", 13: "fl_hip_joint",
    21: "fr_calf_joint", 22: "fr_thigh_joint", 23: "fr_hip_joint",
    31: "br_calf_joint", 32: "br_thigh_joint", 33: "br_hip_joint",
    41: "bl_calf_joint", 42: "bl_thigh_joint", 43: "bl_hip_joint",
}

SIM_JOINT_TO_XGO_ID = {name: xgo_id for xgo_id, name in XGO_ID_TO_SIM_JOINT.items()}

# xgolib angle = XGO_SIGN * sim angle + zero offset (deg). From FIRMWARE_PLUS_FOOT_DIR and the sim's kinematics:
# + moves the foot back for thighs and calves, and inward for every hip (tests/test_s2_joint_map.py).
# fl was held; fr, br and bl rest on Brian's word that they move the same pattern. Their thighs and calves
# agree: at the symmetric boot pose they read the same sign as fl's (thighs 40-47, calves 19-20). Their hips
# have only his word: the hip readback (~-0.6) can't show a sign.
XGO_SIGN = {name: -1 if name.endswith("_hip_joint") else 1 for name in SIM_JOINT_TO_XGO_ID}

# xgolib angle = XGO_SIGN * sim angle + ZERO_OFFSET_DEG (deg).
# Thighs and calves: the boot side photos against the body line (Brian, 2026-11-09: "Yes, body line"),
# tools/photo_offsets.py, docs/deployment-notes.md. About 1 deg sd each, plus up to 0.9 deg if the dog was
# power-cycled between the photos and the `map --hold` boot readback they're paired with (unknown).
# Hips: 0 for now (Brian, 2026-12-30, via his advisor session); the photos can't measure them.
# MEASURE: hip zero offsets. How: a foot-gap ruler measurement, or a square-on front photo. When: only if real yaw
# tracking comes out clearly worse than sim, or when a real-hardware tracking number is needed. Brian's eye
# (splayed or pinched feet at boot or on the stand) catches gross errors only: it can't see ~3 deg, and a 3 deg
# error shared by all four hips costs +38-52 % yaw tracking error in sim (EXP-020, --shared). The hip-offset error
# goes into the randomization plan later; its range is Brian's call.
ZERO_OFFSET_DEG = {
    "fl_hip_joint": 0.0, "fl_thigh_joint": 0.4, "fl_calf_joint": -0.5,
    "fr_hip_joint": 0.0, "fr_thigh_joint": 0.2, "fr_calf_joint": -2.6,
    "br_hip_joint": 0.0, "br_thigh_joint": 3.5, "br_calf_joint": -0.2,
    "bl_hip_joint": 0.0, "bl_thigh_joint": 4.2, "bl_calf_joint": 0.4,
}


def firmware_deg(name: str, sim_deg: float) -> float:
    """xgolib angle (deg) for a sim joint angle (deg)."""
    return XGO_SIGN[name] * sim_deg + ZERO_OFFSET_DEG[name]


def sim_deg(name: str, fw_deg: float) -> float:
    """Sim joint angle (deg) for an xgolib angle (deg): the inverse of firmware_deg."""
    return XGO_SIGN[name] * (fw_deg - ZERO_OFFSET_DEG[name])
