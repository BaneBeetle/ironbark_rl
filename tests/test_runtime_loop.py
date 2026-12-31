"""pi/ironbark_runtime/messages.py and loop.py: strict S1 parsing, the read schedule, telemetry against the
interfaces.md examples, hello, and whole ticks against the fake board. No GPU, no serial, no sockets."""

import json
import math
import re
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pi"))
sys.path.insert(0, str(ROOT / "tests"))
import fake_xgolib  # noqa: E402
from ironbark_runtime import arbiter as arb  # noqa: E402
from ironbark_runtime import board as bd  # noqa: E402
from ironbark_runtime import loop as lp  # noqa: E402
from ironbark_runtime import messages as msgs  # noqa: E402
from ironbark_runtime import safety_config as cfg  # noqa: E402

BOOT = {11: 19.27, 12: 40.0, 13: -0.61, 21: 18.76, 22: 40.0, 23: -0.61,
        31: 19.78, 32: 46.86, 33: -0.61, 41: 20.29, 42: 45.61, 43: -0.61}
# Through imu_ready (IMU_READY_BLOCKS blocks, one per IMU tick) and adopt, plus a few hold ticks.
BOOT_TICKS = 2 * cfg.IMU_READY_BLOCKS + cfg.ADOPT_WAIT_TICKS
CAL = bd.ImuCalibration(np.eye(3), np.eye(3), math.pi / 180, ("roll", 1), ("pitch", 1))
ALLOWED_VENDOR_CALLS = {"motor", "read_motor", "read_imu", "read_battery", "motor_speed"}


def cmd(kind, **kw):
    body = {"v": 1, "type": kind, "seq": 5, "t_ms": 100}
    body |= {"velocity": {"vx": 0.3, "vy": 0.0, "wz": 0.1, "ttl_ticks": 15, "deadman": True, "src": "pc"},
             "mode": {"request": "POLICY", "src": "pc"}, "estop": {"src": "teleop", "reason": "operator"},
             "clear_estop": {"src": "teleop", "reason": "operator"}, "action": {"request_id": "a1", "name": "sit"},
             "noop": {}}.get(kind, {})
    return [b"cmd", json.dumps(body | kw).encode()]


def doc_example(section):
    """The first ```json block under '## <section>.' in interfaces.md, with the '…' elisions removed."""
    text = (ROOT / "docs/architecture/interfaces.md").read_text(encoding="utf-8")
    body = text.split(f"\n## {section}.", 1)[1]
    block = body.split("```json", 1)[1].split("```", 1)[0]
    return json.loads(re.sub(r",\s*…[^\]]*\]", "]", block))


def keys(obj):
    """The nested key structure: dicts keep their keys, everything else is a leaf."""
    return {k: keys(v) for k, v in obj.items()} if isinstance(obj, dict) else None


# ------------------------------------------------------------------------------------------ S1 parsing


def test_every_command_type_parses():
    for kind in ("velocity", "mode", "estop", "clear_estop", "action", "noop"):
        assert msgs.parse_command(cmd(kind))["type"] == kind


@pytest.mark.parametrize("frames, why", [
    (cmd("velocity", extra=1), "unknown \\['extra'\\]"),
    ([b"cmd", json.dumps({"v": 1, "type": "noop", "seq": 1}).encode()], "missing \\['t_ms'\\]"),
    (cmd("velocity", v=2), "velocity v2 != pi v1"),
    (cmd("teleport"), "unknown type"),
    ([b"state", cmd("noop")[1]], "expected"),
    ([b"cmd", b"{not json"], "not JSON"),
    ([b"cmd", b'{"v":1,"type":"velocity","seq":5,"t_ms":1,"vx":NaN,"vy":0,"wz":0,"ttl_ticks":15,'
              b'"deadman":true,"src":"pc"}'], "finite"),
    (cmd("velocity", ttl_ticks=True), "ttl_ticks"),
    (cmd("velocity", ttl_ticks=0), "ttl_ticks"),
    (cmd("velocity", deadman=1), "deadman"),
    (cmd("velocity", src="hud"), "src"),
    (cmd("mode", request="ACTION"), "request"),
    (cmd("noop", seq=0), "seq"),
])
def test_bad_commands_are_rejected_with_a_reason(frames, why):
    with pytest.raises(msgs.BadMessage, match=why):
        msgs.parse_command(frames)


# ------------------------------------------------------------------------------------------ schedule


def test_read_schedule_alternates_with_battery_on_its_own_tick():
    kinds = [lp.read_kind(t) for t in range(cfg.BATTERY_EVERY_TICKS + 3)]
    assert kinds[:5] == ["battery", "motor", "imu", "motor", "imu"]
    assert kinds[cfg.BATTERY_EVERY_TICKS] == "battery" and kinds.count("battery") == 2
    assert all(k == "motor" for t, k in enumerate(kinds) if t % 2)  # joints every odd tick, never displaced


# ------------------------------------------------------------------------------------------ whole ticks


class Clock:
    """Monotonic ns. Every clock() call costs `cost_ns`; sleep() advances by the requested time."""

    def __init__(self, cost_ns=100_000):
        self.ns, self.cost_ns, self.slept = 0, cost_ns, []

    def __call__(self):
        self.ns += self.cost_ns
        return self.ns

    def sleep(self, s):
        self.slept.append(s)
        self.ns += int(s * 1e9)


class Sockets:
    def __init__(self):
        self.inbox, self.sent, self.hellos, self.replies = [], [], [], []

    def recv_commands(self):
        out, self.inbox = self.inbox, []
        return out

    def publish(self, topic, body):
        json.dumps(body)  # must serialise
        self.sent.append((topic, body))

    def poll_hello(self):
        return self.hellos.pop(0) if self.hellos else None

    def reply_hello(self, body):
        self.replies.append(body)

    def of(self, topic):
        return [b for t, b in self.sent if t == topic]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "VELOCITY_TTL_MAX", 25)
    mod = fake_xgolib.make_module(start_deg=BOOT)
    board = bd.Board("/dev/fake", xgolib_dog=mod)
    (dog,) = mod.instances
    dog.imu_blocks = [[0.0, 0.0, 9.8, 0.1, -0.1, 0.5 + 0.01 * k, 0.0, 0.0, 0.3 + 0.001 * k] for k in range(400)]
    clock, socks = Clock(), Sockets()
    loop = lp.Loop(board, arb.Arbiter(imu_cal=CAL), socks, imu_cal=CAL, xgolib_sha256="abc",
                   log_path=tmp_path / "rt.jsonl", clock=clock, sleep=clock.sleep)
    return loop, dog, socks, clock, tmp_path / "rt.jsonl"


def test_boot_reads_only_then_adopts_with_motor_speed_first_and_one_read_per_tick(rig):
    loop, dog, socks, clock, _ = rig
    n = loop.run(max_ticks=BOOT_TICKS)
    assert n == BOOT_TICKS and loop.a.mode == "IDLE_HOLD"
    names = [c[0] for c in dog.calls]
    assert set(names) <= ALLOWED_VENDOR_CALLS
    first_motor = names.index("motor")
    assert names[first_motor - 1] == "motor_speed" and ("motor_speed", cfg.MOTOR_SPEED) in dog.calls
    assert names.count("motor_speed") == 1
    assert sum(names.count(k) for k in ("read_motor", "read_imu", "read_battery")) == BOOT_TICKS
    _, ids, data = dog.calls[first_motor]
    assert np.allclose([data[ids.index(j)] for j in BOOT], list(BOOT.values()), atol=0.6)  # the measured pose


def test_state_and_health_match_the_interfaces_examples_key_for_key(rig):
    loop, dog, socks, clock, _ = rig
    loop.run(max_ticks=cfg.HEALTH_EVERY_TICKS + 1)
    states, health = socks.of("state"), socks.of("health")
    assert len(states) == cfg.HEALTH_EVERY_TICKS + 1 and len(health) == 2
    assert keys(states[-1]) == keys(doc_example("4"))
    assert keys(health[-1]) | {"pi": keys(doc_example("5"))["pi"]} == keys(doc_example("5")) | {
        k: None for k in ("camera", "lidar", "audio", "voice_module")}
    h = health[-1]
    assert h["loop"]["hz"] == pytest.approx(50.0, abs=0.1) and h["imu"]["call_hz"] == pytest.approx(25, abs=1)
    assert [s["seq"] for s in states] == list(range(1, len(states) + 1))  # per topic, from 1
    assert states[-1]["fw"] == "M-4.0.1-Y" and len(states[-1]["joints_deg"]) == 12


def test_noop_is_echoed_and_a_bad_message_raises_one_event(rig):
    loop, dog, socks, clock, _ = rig
    socks.inbox = [cmd("noop", seq=41)]
    loop.run(max_ticks=1)
    assert socks.of("state")[-1]["last_cmd_seq"] == 41
    socks.inbox = [cmd("noop", seq=42, extra=1), cmd("velocity", seq=43, v=9)]
    loop.run(max_ticks=1)
    bad = [e for e in socks.of("event") if e["name"] == "bad_message"]
    assert len(bad) == 1 and bad[0]["detail"]["from"] == "gateway" and loop.cmd_rejected == 2


def test_hello_reply_reports_compatibility(rig):
    loop, dog, socks, clock, _ = rig
    socks.hellos = [{"v": 1, "type": "hello", "seq": 1, "t_ms": 5, "host": "pc", "schema": {"state": 1, "velocity": 1}},
                    {"v": 1, "type": "hello", "seq": 2, "t_ms": 6, "host": "pc", "schema": {"velocity": 2}}]
    loop.run(max_ticks=2)
    ok, bad = socks.replies
    assert ok["compatible"] and ok["reason"] is None and ok["xgolib_sha256"] == "abc" and ok["mode"] == "BOOT"
    assert not bad["compatible"] and bad["reason"] == "velocity v2 != pi v1"


def test_overrun_is_counted_and_never_caught_up(rig):
    loop, dog, socks, clock, _ = rig
    loop.run(max_ticks=3)
    assert loop.overruns == 0 and all(0 < s < 0.02 for s in clock.slept)
    clock.cost_ns = 6_000_000  # every clock read now costs 6 ms: a tick takes well over 20 ms
    before = len(clock.slept)
    loop.run(max_ticks=3)
    assert loop.overruns == 3 and len(clock.slept) == before  # no sleep, no burst of catch-up ticks


def test_the_timing_log_has_one_row_per_tick(rig):
    loop, dog, socks, clock, path = rig
    loop.run(max_ticks=BOOT_TICKS)
    loop.run(max_ticks=8)  # the tick counter carries on across calls
    loop.log.close()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["tick"] for r in rows] == list(range(BOOT_TICKS + 8))
    assert {r["kind"] for r in rows} == {"battery", "motor", "imu"}
    assert all("write_ms" in r for r in rows if r["mode"] == "IDLE_HOLD")
    written = [r for r in rows if "write_ms" in r]
    assert written[0]["src"] == "adopt" and {r["src"] for r in written[1:]} == {"hold"}
    assert all(r["clamp_limit"] == [] and r["clamp_step"] == [] for r in written)  # holding the boot pose
    assert all("src" not in r for r in rows if "write_ms" not in r)
    imu_rows = [r for r in rows if r["kind"] == "imu"]
    assert all(r["a_g"] == pytest.approx(1.0, abs=0.01) and "imu_reject" not in r for r in imu_rows)


def test_a_rejected_imu_block_is_logged_with_its_reason(rig):
    loop, dog, socks, clock, path = rig
    dog.imu_blocks[0] = [-19.6, -19.6, -19.6, -1998.05, -1998.05, -1998.05, 0.0, 0.0, 0.5]  # the dead boot's block
    loop.run(max_ticks=4)
    loop.log.close()
    first_imu = next(r for r in map(json.loads, path.read_text().splitlines()) if r["kind"] == "imu")
    assert first_imu["imu_reject"] == "gyro_max" and first_imu["a_g"] == pytest.approx(3.46, abs=0.01)
    assert loop.a.imu.rejected_by["gyro_max"] == 1


EXP020_ONNX = None
try:
    from ironbark_rl.runs import RUNS_DIR

    EXP020_ONNX = RUNS_DIR / "logs/rsl_rl/ironbark_s2_walk_brian_stale_joints/2026-11-08_14-08-06_EXP-020-s43/policy.onnx"
except ImportError:
    pass


@pytest.mark.skipif(EXP020_ONNX is None or not EXP020_ONNX.exists(), reason="EXP-020 export not on this machine")
def test_the_exported_policy_drives_the_loop_inside_the_clamps(rig):
    pytest.importorskip("onnxruntime")
    from ironbark_runtime import policy as pol
    from ironbark_runtime import policy_io as io

    loop, dog, socks, clock, _ = rig
    loop.a.policy = pol.OnnxPolicy(EXP020_ONNX)
    loop.run(max_ticks=BOOT_TICKS)
    socks.inbox = [cmd("mode", seq=1)]
    loop.run(max_ticks=cfg.ADOPT_RAMP_TICKS)
    assert loop.a.mode == "POLICY" and loop.a.owner == "policy"
    for k in range(100):
        socks.inbox = [cmd("velocity", seq=2 + k, vx=0.3, vy=0.0, wz=0.0)]
        loop.run(max_ticks=1)
    assert loop.a.mode == "POLICY" and loop.a.policy_tick == 100
    writes = np.array([c[2] for c in dog.calls if c[0] == "motor"][-100:])  # (100, 12) deg as sent
    assert np.all(np.isfinite(writes))
    lo = io.LIMIT_LO_XGO + cfg.JOINT_MARGIN_DEG + 0.5 * loop.board.byte_step  # sent = clamped + half a byte
    hi = io.LIMIT_HI_XGO - cfg.JOINT_MARGIN_DEG + 0.5 * loop.board.byte_step
    assert np.all(writes >= lo - 1e-9) and np.all(writes <= hi + 1e-9)
    assert np.all(np.abs(np.diff(writes, axis=0)) <= cfg.JOINT_STEP_MAX_DEG + 1e-9)
    assert socks.of("state")[-1]["cmd"]["vx"] == pytest.approx(0.3)
