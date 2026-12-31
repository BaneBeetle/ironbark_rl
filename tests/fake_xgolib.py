"""A stand-in for xgolib's xgolib_dog module, for the Pi runtime's PC tests. No serial port, nothing moves.

Mirrors what the runtime relies on (pi/joint_control_probe.py's verified block): XGO_DOG(port, baud, version=,
verbose=); motor(ids, deg) truncates to a byte over MOTOR_LIMIT and stores it in XGOorder["MOTOR_ANGLE"];
read_motor() returns 15 byte-quantized angles from a sample-and-hold that refreshes every `refresh_reads` reads;
read_imu() returns 9 values; read_battery(), motor_speed(), stop(), read_firmware(). Every call is recorded.
"""

import types

LIMITS = [[-73, 57], [-66, 93], [-31, 31], [-65, 65], [-85, 50], [-75, 90]]  # legs (rows 0-2), then the arm
MOTOR_ID = [11, 12, 13, 21, 22, 23, 31, 32, 33, 41, 42, 43, 51, 52, 53]


def make_module(start_deg=None, limits=None):
    """A fresh module object (module globals are per-test, like xgolib's)."""
    mod = types.ModuleType("fake_xgolib_dog")
    mod.XGOparam = {"MOTOR_LIMIT": [list(r) for r in (limits or LIMITS)]}
    mod.XGOorder = {"MOTOR_ANGLE": [0x50] + [128] * 15}
    mod.start_deg = dict(start_deg or {})
    mod.instances = []

    class XGO_DOG:  # noqa: N801 (vendor name)
        def __init__(self, port, baud, version="auto", verbose=True):
            self.port, self.baud, self.version = port, baud, version
            self.calls = []
            self.pos = {j: float(mod.start_deg.get(j, 0.0)) for j in MOTOR_ID}  # true servo angle, deg
            self.setpoint = None  # joint mode starts on the first motor() call
            self.shown = [self._quantize(j, self.pos[j]) for j in MOTOR_ID]
            self.n_reads, self.refresh_reads = 0, 1
            self.fail_next_reads = 0
            self.imu_blocks = []  # queue of blocks for read_imu(); the last one repeats
            self.battery = 80
            self.slew_deg_per_read = 5.0
            mod.instances.append(self)

        def _limit(self, jid):
            return mod.XGOparam["MOTOR_LIMIT"][(jid % 10) - 1] if jid < 50 else mod.XGOparam["MOTOR_LIMIT"][3]

        def _u8(self, jid, deg):
            lo, hi = self._limit(jid)
            deg = min(max(deg, lo), hi)
            return min(255, int(255 / (hi - lo) * (deg - lo)))  # conver2u8: truncates

        def _quantize(self, jid, deg):
            lo, hi = self._limit(jid)
            return round(lo + self._u8(jid, deg) * (hi - lo) / 255, 3)

        def motor(self, ids, data):
            self.calls.append(("motor", list(ids), list(data)))
            self.setpoint = dict(self.setpoint or {j: self.pos[j] for j in MOTOR_ID})
            for j, d in zip(ids, data):
                u8 = self._u8(j, d)
                mod.XGOorder["MOTOR_ANGLE"][MOTOR_ID.index(j) + 1] = u8
                lo, hi = self._limit(j)
                self.setpoint[j] = lo + u8 * (hi - lo) / 255

        def read_motor(self):
            self.calls.append(("read_motor",))
            if self.fail_next_reads:
                self.fail_next_reads -= 1
                return []
            if self.setpoint:
                for j in MOTOR_ID:
                    err = self.setpoint[j] - self.pos[j]
                    self.pos[j] += max(-self.slew_deg_per_read, min(self.slew_deg_per_read, err))
            if self.n_reads % self.refresh_reads == 0:
                self.shown = [self._quantize(j, self.pos[j]) for j in MOTOR_ID]
            self.n_reads += 1
            return list(self.shown)

        def read_imu(self):
            self.calls.append(("read_imu",))
            if not self.imu_blocks:
                return []
            return list(self.imu_blocks.pop(0) if len(self.imu_blocks) > 1 else self.imu_blocks[0])

        def read_battery(self):
            self.calls.append(("read_battery",))
            return self.battery

        def motor_speed(self, v):
            self.calls.append(("motor_speed", v))

        def stop(self):
            self.calls.append(("stop",))

        def read_firmware(self):
            return "M-4.0.1-Y"

        def __getattr__(self, name):  # any other vendor call is recorded, so tests can assert it never happened
            def call(*a):
                self.calls.append((name, *a))
            return call

    mod.XGO_DOG = XGO_DOG
    return mod
