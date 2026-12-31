"""Wire messages (interfaces.md §1-§7): parse S1 commands strictly, build S2 state / health / event and S3 hello.

Unknown fields and types are errors, not tolerated extras (LESSONS B1); optional fields are null, never omitted.
`t_ms` is the Pi's monotonic clock, intra-host only; `tick` is the runtime's tick counter.

Gap (docs/runtime/oracle-questions.md, 6): interfaces §7 shows no schema for clear_estop or noop. Here clear_estop carries
{src, reason} like estop, and noop is the bare envelope.

Written by Claude (2026-12-30).
"""

import json
import math

from .board import XGOLIB_RPY_PER_DEG

SCHEMA = {"state": 1, "health": 1, "event": 1, "velocity": 1, "action": 1, "mode": 1, "estop": 1, "clear_estop": 1,
          "noop": 1, "hello": 1}
ENVELOPE = ("v", "type", "seq", "t_ms")
COMMAND_FIELDS = {
    "velocity": ("vx", "vy", "wz", "ttl_ticks", "deadman", "src"),
    "action": ("request_id", "name"),
    "mode": ("request", "src"),
    "estop": ("src", "reason"),
    "clear_estop": ("src", "reason"),
    "noop": (),
}
VELOCITY_SRC = ("pc", "teleop", "brain")
MODE_REQUESTS = ("IDLE_HOLD", "POLICY", "REST")
CMD_TOPIC = b"cmd"


class BadMessage(ValueError):
    def __init__(self, reason, kind=None):
        super().__init__(reason)
        self.reason, self.kind = reason, kind


def _num(m, key):
    v = m[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise BadMessage(f"{key} must be a finite number", m["type"])
    return float(v)


def parse_command(frames):
    """[topic, json] from S1 -> validated dict. Raises BadMessage."""
    if len(frames) != 2 or frames[0] != CMD_TOPIC:
        raise BadMessage("expected [b'cmd', json]")
    try:
        m = json.loads(frames[1])
    except (ValueError, UnicodeDecodeError) as e:
        raise BadMessage(f"not JSON: {e}") from None
    if not isinstance(m, dict):
        raise BadMessage("not a JSON object")
    kind = m.get("type")
    if kind not in COMMAND_FIELDS:
        raise BadMessage(f"unknown type {kind!r}", kind)
    if m.get("v") != SCHEMA[kind]:
        raise BadMessage(f"{kind} v{m.get('v')} != pi v{SCHEMA[kind]}", kind)
    want = set(ENVELOPE) | set(COMMAND_FIELDS[kind])
    if set(m) != want:
        extra, missing = sorted(set(m) - want), sorted(want - set(m))
        raise BadMessage(f"fields: unknown {extra}, missing {missing}", kind)
    if not isinstance(m["seq"], int) or isinstance(m["seq"], bool) or m["seq"] < 1:
        raise BadMessage("seq must be a positive int", kind)
    if kind == "velocity":
        for key in ("vx", "vy", "wz"):
            m[key] = _num(m, key)
        if not isinstance(m["ttl_ticks"], int) or isinstance(m["ttl_ticks"], bool) or m["ttl_ticks"] < 1:
            raise BadMessage("ttl_ticks must be an int >= 1", kind)
        if not isinstance(m["deadman"], bool):
            raise BadMessage("deadman must be a bool", kind)
        if m["src"] not in VELOCITY_SRC:
            raise BadMessage(f"src {m['src']!r} not in {VELOCITY_SRC}", kind)
    elif kind == "mode" and m["request"] not in MODE_REQUESTS:
        raise BadMessage(f"request {m['request']!r} not in {MODE_REQUESTS}", kind)
    elif kind in ("estop", "clear_estop", "mode") and not isinstance(m["src"], str):
        raise BadMessage("src must be a string", kind)
    elif kind == "action" and not (isinstance(m["name"], str) and isinstance(m["request_id"], str)):
        raise BadMessage("action needs string request_id and name", kind)
    return m


def _r(x, nd=4):
    return None if x is None else round(float(x), nd)


def state(a, tick, seq, t_ms, fw, imu_cal=None):
    """The 50 Hz state message from the arbiter's view of this tick (interfaces §4)."""
    held = a.imu.held
    gyro = accel = rpy = None
    if held is not None:
        rpy = [_r(x / XGOLIB_RPY_PER_DEG, 2) for x in held[6:9]]  # board's own angles, display only
        if imu_cal is not None:  # body frame needs M-3; null until then rather than a board-frame vector
            accel = [_r(x) for x in imu_cal.accel_body_mps2(held)]
            gyro = [_r(x) for x in imu_cal.gyro_body_rps(held)]
    vx, vy, wz, src, deadman, ttl_left, clamped = a.cmd
    return {
        "v": SCHEMA["state"], "type": "state", "seq": seq, "t_ms": t_ms, "tick": tick,
        "mode": a.mode, "owner": a.owner,
        "imu": {"ready": a.imu.ready, "status": a.imu.status, "frozen_ticks": a.imu.frozen_ticks(tick),
                "age_ticks": a.imu.age_ticks(tick), "gyro_rps": gyro, "accel_mps2": accel, "rpy_deg": rpy},
        "joints_deg": None if a.joints is None else [_r(x, 3) for x in a.joints],
        "joints_cmd_deg": None if a.last_written is None else [_r(x, 3) for x in a.last_written],
        "joints_changed_tick": list(a.joints_changed_tick),
        "cmd": {"vx": _r(vx), "vy": _r(vy), "wz": _r(wz), "ttl_left": ttl_left, "src": src, "deadman": deadman},
        "last_cmd_seq": a.last_cmd_seq,
        "action": None,
        "battery_pct": a.battery.pct,
        "lidar": {"front_min_mm": None, "age_scans": None},
        "safety": {"velocity_clamped": bool(clamped), "joints_clamped": a.joints_clamped, "degraded": a.degraded()},
        "active": a.active(),
        "fw": fw,
    }


def event(name, detail, tick, seq, t_ms):
    return {"v": SCHEMA["event"], "type": "event", "seq": seq, "t_ms": t_ms, "tick": tick, "name": name,
            "source": "pi", "detail": detail}


def health(tick, seq, t_ms, loop, serial, imu, pi, cmd, versions):
    """1 Hz health (interfaces §5). Streams from other Pi processes (camera, lidar, audio) are null until built."""
    return {"v": SCHEMA["health"], "type": "health", "seq": seq, "t_ms": t_ms, "tick": tick,
            "loop": loop, "serial": serial, "imu": imu, "pi": pi, "camera": None, "lidar": None, "audio": None,
            "voice_module": None, "cmd": cmd, "versions": versions}


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def pi_health():
    """Cheap file reads only (no subprocess in the 50 Hz loop): null where the file isn't there."""
    temp, up, wifi = _read("/sys/class/thermal/thermal_zone0/temp"), _read("/proc/uptime"), _read("/proc/net/wireless")
    rssi = None
    for line in (wifi or "").splitlines()[2:]:  # 'wlan0: 0000   70.  -40.  -256 ...'
        parts = line.split()
        if len(parts) > 3:
            rssi = int(float(parts[3]))
    thr = _read("/sys/devices/platform/soc/soc:firmware/get_throttled")
    return {"throttled_hex": None if thr is None else hex(int(thr.strip() or "0", 16)),
            "cpu_temp_c": None if temp is None else round(int(temp) / 1000, 1),
            "wifi_rssi_dbm": rssi, "wifi_power_save": None,
            "uptime_s": None if up is None else int(float(up.split()[0]))}


def hello_reply(seq, t_ms, tick, mode, fw, xgolib_sha256, git, request):
    """S3 reply. compatible=False with a reason when the PC's versions differ from the Pi's (interfaces §3, §11)."""
    reason = None
    theirs = request.get("schema") if isinstance(request, dict) else None
    if not isinstance(theirs, dict):
        reason = "hello without a schema table"
    else:
        diff = [f"{k} v{theirs[k]} != pi v{SCHEMA[k]}" for k in sorted(theirs) if k in SCHEMA and theirs[k] != SCHEMA[k]]
        reason = "; ".join(diff) or None
    return {"v": SCHEMA["hello"], "type": "hello_reply", "seq": seq, "t_ms": t_ms, "tick": tick, "host": "pi",
            "schema": SCHEMA, "git": git, "fw": fw, "xgolib_sha256": xgolib_sha256, "mode": mode,
            "sockets": [{"id": "S1", "bind": "tcp://*:5556"}, {"id": "S2", "bind": "tcp://*:5558"},
                        {"id": "S3", "bind": "tcp://*:5557"}],
            "compatible": reason is None, "reason": reason}
