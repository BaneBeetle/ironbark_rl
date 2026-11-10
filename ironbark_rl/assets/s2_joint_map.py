"""Which S2 sim joint each xgolib servo id drives. Verified on the real dog.

Brian, 2026-11-07 (Pi clock 2026-11-08 00:14), probe `map` run
docs/measurements/joint_control_map_20261108-001412.jsonl: each id was wiggled 10 deg on its own
(the readback confirmed each id moved only its own channel), and Brian named the leg and joint:
"11 was fl calf, 12 is fl thigh, 13 is fl hip, 21 is fr calf, 22 is fr thigh, 23 is fr hip, 31 is br calf,
32 is br thigh, 33 is br hip, 41 is bl calf, 42 is bl thigh, 43 is bl hip".
So xgolib legs 1-4 are fl, fr, br, bl (the vendor MJCF's order) and joints 1-3 are calf, thigh, hip.

Signs: XGO_SIGN below, from Brian's `map --hold` run (2026-11-09).
Still open before any policy deployment:
# MEASURE: the zero offset of each xgolib angle vs. its sim joint angle. Don't command 0 deg (Brian,
# 2026-11-09: may be unsafe, and exceeds the probe's +-15 deg rule); method in docs/deployment-notes.md.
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
