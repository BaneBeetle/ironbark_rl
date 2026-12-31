"""IronBark V3 Pi runtime (docs/architecture/architecture.md §3). Runs ON THE PI; Brian runs it, Claude never does.

Modules:
  policy_io      the 35-float observation and the 12 joint targets, as the trained task sees them (interfaces §9)
  policy         the ONNX policy, checked against its own metadata at load
  safety_config  every safety threshold, each tagged measured / vendor / design / MEASURE (interfaces §10)

Pure numpy except `policy` (onnxruntime) and the motion-board adapter (xgolib), which import lazily, so the
PC tests load everything without either.
"""
