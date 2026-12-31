"""The 50 Hz loop (architecture.md §3.1): commands -> arbiter -> write -> one read -> telemetry, paced to 20 ms.

Tick schedule: every tick writes the 12 joints (except in BOOT and before the adopt); then ONE read:
read_battery() on every BATTERY_EVERY_TICKS-th tick, else read_imu() on even ticks and read_motor() on odd ticks.
Pacing: the monotonic clock sleeps to the next 20 ms boundary and does nothing else (Brian, 2026-11-08); an overrun
tick is counted and never caught up. The clock also times each stage for `health` and the --log file: logging only.

Run ON THE PI by Brian (it moves the servos: adopt holds the boot pose in joint mode):
  cd ~/ironbark && .venv/bin/python -m ironbark_runtime --log measurements/runtime_<label>.jsonl
  --model PATH       the ONNX policy (else POLICY is refused); also env ONNX_MODEL
  --time-policy      M-2: run the ONNX forward on a zero obs between write and read every tick (output unused)
  --max-ticks N      stop after N ticks (1500 = 30 s)

Written by Claude (2026-12-30).
"""

import argparse
import json
import os
import subprocess
import sys
import time
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

from . import arbiter as arb
from . import board as bd
from . import messages as msgs
from . import policy_io as io
from . import safety_config as cfg

PERIOD_NS = 20_000_000  # trained: policy step 0.02 s
WINDOW = cfg.HEALTH_EVERY_TICKS  # ticks summarised per health message


def read_kind(tick):
    if tick % cfg.BATTERY_EVERY_TICKS == 0:
        return "battery"
    return "imu" if tick % 2 == 0 else "motor"


def _p(values, q):
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(q * len(s)))], 3)


class Loop:
    def __init__(self, board, arbiter, sockets, imu_cal=None, versions=None, xgolib_sha256=None, log_path=None,
                 time_policy=None, clock=time.monotonic_ns, sleep=time.sleep):
        self.board, self.a, self.sockets = board, arbiter, sockets
        self.imu_cal = imu_cal
        self.versions = versions or {"runtime": None, "xgolib": None, "onnx_model": None}  # interfaces §5 keys
        self.xgolib_sha256 = xgolib_sha256
        self.time_policy = time_policy  # callable(obs) or None
        self.clock, self.sleep = clock, sleep
        self.seq = defaultdict(int)  # per topic (interfaces §1)
        self.t0_ns = clock()
        self.next_tick = 0
        self.overruns = 0
        self.bad_reads = 0
        self.cmd_rx = deque(maxlen=WINDOW)  # S1 messages per tick
        self.cmd_rejected, self.cmd_rejected_reason = 0, None
        self.bad_sender_seq = None  # bad_message fires once until the sender's seq resets
        self.last_rx_seq = 0
        self.stream_lost_count = 0
        self.timing = defaultdict(lambda: deque(maxlen=WINDOW))  # stage -> recent ms
        self.imu_calls = deque(maxlen=WINDOW)  # per tick: 1 if read_imu() ran
        self.imu_fresh = deque(maxlen=WINDOW)  # per tick: 1 if the block changed (LESSONS A3: not the call rate)
        self.tick_start_ns = deque(maxlen=WINDOW)
        self.longest_freeze = 0
        self.log = open(log_path, "w", encoding="utf-8", buffering=1) if log_path else None

    def t_ms(self):
        return (self.clock() - self.t0_ns) // 1_000_000

    def publish(self, topic, body):
        self.sockets.publish(topic, body)

    def next_seq(self, topic):
        self.seq[topic] += 1
        return self.seq[topic]

    def commands(self, tick):
        n = 0
        for frames in self.sockets.recv_commands():
            n += 1
            try:
                m = msgs.parse_command(frames)
            except msgs.BadMessage as e:
                self.cmd_rejected += 1
                self.cmd_rejected_reason = e.reason
                if self.bad_sender_seq is None:  # once per sender until its seq resets
                    self.bad_sender_seq = self.last_rx_seq
                    self.a.event("bad_message", **{"from": "gateway", "type": e.kind, "reason": e.reason})
                continue
            if m["seq"] < self.last_rx_seq:  # the sender restarted
                self.bad_sender_seq = None
            self.last_rx_seq = m["seq"]
            self.a.on_message(tick, m)
        self.cmd_rx.append(n)

    def tick(self, tick):
        start = self.clock()
        self.tick_start_ns.append(start)
        self.commands(tick)
        out = self.a.step(tick)
        if self.a.set_motor_speed:
            self.board.set_motor_speed(cfg.MOTOR_SPEED)
            self.a.set_motor_speed = False
        row = {"tick": tick, "mode": self.a.mode}
        if out is not None:
            w0 = self.clock()
            self.board.write_joints(out)
            row["write_ms"] = (self.clock() - w0) / 1e6
            # which joints each clamp moved this tick, as xgolib ids (11..43): the air test's clamp question
            row["src"] = self.a.write_source
            row["clamp_limit"] = [io.XGO_IDS[k] for k in np.flatnonzero(self.a.clamp.last_limit)]
            row["clamp_step"] = [io.XGO_IDS[k] for k in np.flatnonzero(self.a.clamp.last_step)]
        if self.time_policy is not None and self.a.mode != "POLICY":
            p0 = self.clock()
            self.time_policy(np.zeros(35, dtype=np.float32))
            row["policy_ms"] = (self.clock() - p0) / 1e6
        kind = read_kind(tick)
        fresh = 0
        r0 = self.clock()
        if kind == "battery":
            value = self.board.read_battery()
            self.a.on_battery(value)
        elif kind == "imu":
            value = self.board.read_imu()
            was_live = self.a.imu.last_live_tick
            self.a.on_imu(tick, value)
            fresh = int(self.a.imu.last_live_tick != was_live)
            if value is not None:  # |a| in g: the floor walk's footstrike peaks decide IMU_ACCEL_MAX_G (MEASURE)
                row["a_g"] = float(np.linalg.norm(value[0:3])) / cfg.XGOLIB_ACCEL_G
            if self.a.imu.last_reason is not None:
                row["imu_reject"] = self.a.imu.last_reason
        else:
            value = self.board.read_joints()
            self.a.on_joints(tick, value)
        self.imu_calls.append(int(kind == "imu"))
        self.imu_fresh.append(fresh)
        self.bad_reads += value is None
        row["kind"], row["read_ms"], row["read_ok"] = kind, (self.clock() - r0) / 1e6, value is not None
        self.longest_freeze = max(self.longest_freeze, self.a.imu.frozen_ticks(tick))
        if "cmd_stream_lost" in [e[0] for e in self.a.events]:
            self.stream_lost_count += 1
        self.telemetry(tick)
        self.hello(tick)
        row["tick_ms"] = (self.clock() - start) / 1e6
        row["imu"] = self.a.imu.status
        for key in ("write_ms", "read_ms", "tick_ms", "policy_ms"):
            if key in row:
                self.timing[f"{kind}_{key}" if key == "read_ms" else key].append(row[key])
        if self.log:
            self.log.write(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()}) + "\n")
        return row

    def telemetry(self, tick):
        t_ms = self.t_ms()
        for name, detail in self.a.events:
            self.publish("event", msgs.event(name, detail, tick, self.next_seq("event"), t_ms))
        self.a.events = []
        self.publish("state", msgs.state(self.a, tick, self.next_seq("state"), t_ms, self.board.firmware, self.imu_cal))
        if tick % cfg.HEALTH_EVERY_TICKS == 0:
            self.publish("health", self.health(tick, t_ms))

    def health(self, tick, t_ms):
        tm = self.timing
        s_per_tick = self.seconds_per_tick()
        loop = {"hz": None if s_per_tick is None else round(1 / s_per_tick, 1),
                "tick_ms_p50": _p(tm["tick_ms"], 0.5), "tick_ms_p99": _p(tm["tick_ms"], 0.99), "overruns": self.overruns}
        serial = {"write_ms_p50": _p(tm["write_ms"], 0.5), "read_motor_ms_p50": _p(tm["motor_read_ms"], 0.5),
                  "read_imu_ms_p50": _p(tm["imu_read_ms"], 0.5), "bad_reads": self.bad_reads}
        imu = {"fresh_value_hz": self.per_second(self.imu_fresh, s_per_tick),
               "call_hz": self.per_second(self.imu_calls, s_per_tick), "rejected": self.a.imu.rejected,
               "freezes": self.a.imu.freezes, "longest_freeze_ticks": self.longest_freeze}
        cmd = {"rx_hz": self.per_second(self.cmd_rx, s_per_tick), "rejected": self.cmd_rejected,
               "rejected_reason": self.cmd_rejected_reason or self.a.rejected_reason,
               "stream_lost_count": self.stream_lost_count}
        return msgs.health(tick, self.next_seq("health"), t_ms, loop, serial, imu, msgs.pi_health(), cmd,
                           self.versions)

    def seconds_per_tick(self):
        """Measured over the health window from the tick start times (logging only, never a decision)."""
        st = self.tick_start_ns
        if len(st) < 2 or st[-1] <= st[0]:
            return None
        return (st[-1] - st[0]) / 1e9 / (len(st) - 1)

    @staticmethod
    def per_second(per_tick, s_per_tick):
        """Events per second from a per-tick count window."""
        if s_per_tick is None or not per_tick:
            return None
        return round(sum(per_tick) / len(per_tick) / s_per_tick, 1)

    def hello(self, tick):
        req = self.sockets.poll_hello()
        if req is not None:
            self.sockets.reply_hello(msgs.hello_reply(self.next_seq("hello_reply"), self.t_ms(), tick, self.a.mode,
                                                      self.board.firmware, self.xgolib_sha256,
                                                      self.versions["runtime"], req))

    def run(self, max_ticks=None, stop=lambda: False):
        """Run up to max_ticks more ticks or until stop(); returns the ticks run. The tick counter carries on
        across calls. Sleeps to each 20 ms boundary; an overrun restarts the schedule from now."""
        deadline = self.clock() + PERIOD_NS
        ran = 0
        while (max_ticks is None or ran < max_ticks) and not stop():
            self.tick(self.next_tick)
            now = self.clock()
            if now > deadline:
                self.overruns += 1
                deadline = now  # never caught up
            else:
                self.sleep((deadline - now) / 1e9)
            deadline += PERIOD_NS
            self.next_tick += 1
            ran += 1
        return ran


class ZmqSockets:
    """S1 SUB, S2 PUB, S3 REP, all bound on the Pi (interfaces §2). LINGER=0 everywhere."""

    def __init__(self):
        import zmq

        self.zmq = zmq
        self.ctx = zmq.Context.instance()
        self.cmd = self.ctx.socket(zmq.SUB)
        self.cmd.setsockopt(zmq.LINGER, 0)
        self.cmd.setsockopt(zmq.SUBSCRIBE, msgs.CMD_TOPIC)
        self.cmd.bind("tcp://*:5556")
        self.pub = self.ctx.socket(zmq.PUB)
        self.pub.setsockopt(zmq.LINGER, 0)
        self.pub.bind("tcp://*:5558")
        self.rep = self.ctx.socket(zmq.REP)
        self.rep.setsockopt(zmq.LINGER, 0)
        self.rep.bind("tcp://*:5557")

    def recv_commands(self):
        out = []
        while True:  # drain: every message is handled in order; the newest velocity wins
            try:
                out.append(self.cmd.recv_multipart(self.zmq.NOBLOCK))
            except self.zmq.Again:
                return out

    def publish(self, topic, body):
        self.pub.send_multipart([topic.encode(), json.dumps(body).encode()])

    def poll_hello(self):
        try:
            raw = self.rep.recv(self.zmq.NOBLOCK)
        except self.zmq.Again:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def reply_hello(self, body):
        self.rep.send(json.dumps(body).encode())

    def close(self):
        for s in (self.cmd, self.pub, self.rep):
            s.close(0)


def motor_controller_running():
    try:
        out = subprocess.run(["pgrep", "-f", "motor_controller"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        return None
    return [int(p) for p in out.split() if int(p) != os.getpid()]


def version_info(policy):
    """interfaces §5 `versions`. VERSION is written by the deploy script (the git sha it copied)."""
    from importlib import metadata

    here = Path(__file__).resolve().parent
    try:
        xgolib = metadata.version("xgolib")
    except metadata.PackageNotFoundError:
        xgolib = None
    return {"runtime": (here / "VERSION").read_text().strip() if (here / "VERSION").exists() else None,
            "xgolib": xgolib,
            "onnx_model": None if policy is None else f"{policy.path.parent.name}/{policy.path.name}:{policy.sha256[:12]}"}


def main(argv=None):
    p = argparse.ArgumentParser(description="IronBark Pi runtime (Brian runs it; it moves the servos).")
    p.add_argument("--port", default=os.environ.get("MOTION_PORT", "/dev/ttyAMA0"))
    p.add_argument("--model", default=os.environ.get("ONNX_MODEL"))
    p.add_argument("--log", type=Path, default=None, help="per-tick JSONL: timing (M-2), which joints each clamp moved (air test), |a| and IMU rejects")
    p.add_argument("--time-policy", action="store_true", help="M-2: ONNX forward on a zero obs every tick")
    p.add_argument("--max-ticks", type=int, default=None)
    args = p.parse_args(argv)
    cfg.check()
    running = motor_controller_running()
    if running:
        sys.exit(f"motor_controller is running (pids {running}): it owns the servo UART. Stop it first.")
    from . import policy as pol

    policy = pol.OnnxPolicy(args.model) if args.model else None
    if args.time_policy and policy is None:
        sys.exit("--time-policy needs --model")
    try:
        imu_cal = bd.ImuCalibration.from_config()
    except bd.MeasureMissing as e:
        imu_cal = None
        print(f"POLICY refused this session: {e}")
    print("SAFETY: dog on a stand, all four feet off the ground; hand on the power switch.")
    print("The runtime holds the boot pose in joint mode once the IMU is ready (adopt).")
    if input("Type 'yes' to open the servo port and start: ").strip().lower() != "yes":
        sys.exit("aborted")
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
    board = bd.Board(args.port)
    sockets = ZmqSockets()
    loop = Loop(board, arb.Arbiter(policy=policy, imu_cal=imu_cal), sockets, imu_cal=imu_cal,
                versions=version_info(policy), xgolib_sha256=bd.xgolib_dog_sha256(), log_path=args.log, time_policy=policy if args.time_policy else None)
    ticks = 0
    try:
        ticks = loop.run(max_ticks=args.max_ticks)
    except KeyboardInterrupt:
        pass
    finally:
        sockets.close()
        summary = {"ticks": ticks, "overruns": loop.overruns, "bad_reads": loop.bad_reads, "mode": loop.a.mode,
                   "tick_ms_p50": _p(loop.timing["tick_ms"], 0.5), "tick_ms_p99": _p(loop.timing["tick_ms"], 0.99),
                   "clamps": loop.a.clamp_summary(), "imu_rejected_by": loop.a.imu.rejected_by}
        print(json.dumps(summary))
        print("Stopped. In joint mode the board should hold the last pose (M-1 checks that); power off to release.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
