"""Encode and decode the KeyLinker settings pages (no BLE here, so this is testable offline).

Every write mirrors the decompiled app's apply path (CKAdvancedActivity.v1 -> z1.h -> b1 -> util.e):
  Joystick  0x31  z1.i.k  -> b1.D1 -> e.o0   payload = same 15 bytes as the 0xB1 read
  Trigger   0x32  z1.i.o  -> b1.E1 -> e.q0   payload = same 15 bytes as the 0xB2 read
  Motor/Other 0x33 z1.i.g -> b1.C1 -> e.n0   payload = same 9 bytes as the 0xB3 read
  Turbo     0x34  b1.F1   -> b1.y1 -> e.p0   payload = same 14 bytes as the 0xB4 read
  Macro     0x35  z1.h.e  -> b1.B1 -> e.m0   (new-protocol form, see swap_macros.py)
  ChangeKey 0x36  z1.h.c  -> b1.w1 -> e.k0   (see write_change_key.py)
  Calibrate 29    b1.j1   -> e.d0            payload 03 df ab 10
  Factory   22    b1.b1   -> e.G             payload 03 df a9 02
"""
from __future__ import annotations

from dataclasses import dataclass, field

import keylinker_proto as kl

OP_JOYSTICK, OP_TRIGGER, OP_MOTOR, OP_TURBO, OP_MACRO, OP_CHANGE_KEY = 0x31, 0x32, 0x33, 0x34, 0x35, 0x36
OP_CALIBRATE, OP_FACTORY_RESET = 29, 22
CALIBRATE_PAYLOAD = [3, 0xDF, 0xAB, 0x10]
FACTORY_RESET_PAYLOAD = [3, 0xDF, 0xA9, 2]

EMPTY_KEY = 2048
KEY_NAMES = {
    0x01: "A", 0x02: "B", 0x03: "X", 0x04: "Y", 0x05: "L1", 0x06: "R1", 0x07: "L2", 0x08: "R2",
    0x09: "Select", 0x0A: "Start", 0x0B: "L3", 0x0C: "R3", 0x0D: "Down", 0x0E: "Up",
    0x0F: "Right", 0x10: "Left", 0x11: "Home", 0x12: "Left stick", 0x13: "Right stick",
    0x14: "L4", 0x15: "R4", 0x16: "L5", 0x17: "R5", 0x18: "ML", 0x19: "MR",
    0x5D: "-", 0x5E: "+", 0x60: "Turbo", 0x64: "Fn", EMPTY_KEY: "(empty)",
}
STICK_KEYS = (0x12, 0x13)  # take 4 bits in a macro step (direction), all other keys 1 bit
STICK_DIRS = ["up", "up-right", "right", "down-right", "down", "down-left", "left", "up-left"]
STICK_IDLE = 8
MACRO_SLOTS = ["M1", "M2", "M3", "M4", "M5", "M6", "ML", "MR"]


def key_name(code: int) -> str:
    return KEY_NAMES.get(code, f"0x{code:02x}")


def key_code(name: str) -> int:
    for code, n in KEY_NAMES.items():
        if n == name:
            return code
    return int(name, 16)


# --- lists in the 0xB0 pages ------------------------------------------------------------

def run_lists(page: list[int]) -> list[list[int]]:
    """0xB0 [0,n] reply: [byte count, (key count, run-length keys...)...].
    A value > 128 continues the run with (v - 129) more consecutive codes (z1.i.n/r/s)."""
    items = page[1:1 + page[0]]
    lists, i = [], 0
    while i < len(items):
        count, out = items[i], []
        i += 1
        while len(out) < count and i < len(items):
            v = items[i]
            i += 1
            out += [out[-1] + k + 1 for k in range(v - 129)] if v > 128 else [v]
        lists.append(out)
    return lists


def bits_lsb(values: list[int], n: int) -> list[bool]:
    return [bool(values[i // 8] >> (i % 8) & 1) for i in range(n)]


def pack_lsb(flags: list[bool], n_bytes: int) -> list[int]:
    out = [0] * n_bytes
    for i, f in enumerate(flags):
        if f:
            out[i // 8] |= 1 << (i % 8)
    return out


# --- Change Key (0xB6 read, 0x36 write) ----------------------------------------------------

def parse_change_key(base: list[int], items: list[int], count: int | None) -> list[int]:
    """Target per base key: slot 0 = unchanged, slot == source = empty key, else the target code."""
    if not count:
        return list(base)
    return [b if m == 0 else EMPTY_KEY if m == b else m for b, m in zip(base, items + [0] * len(base))]


def change_key_packets(base: list[int], targets: list[int], hdr: kl.MultiHeader) -> list[bytes]:
    """b1.w1: no differences -> one packet [0]; else [count, slot...] in 15-byte chunks."""
    if all(t == b for t, b in zip(targets, base)):
        return [kl.build_multi(OP_CHANGE_KEY, [0], 0, hdr)]
    data = [len(targets)] + [0 if t == b else (b if t == EMPTY_KEY else t) for b, t in zip(base, targets)]
    return [kl.build_multi(OP_CHANGE_KEY, data[i:i + 15], n, hdr) for n, i in enumerate(range(0, len(data), 15))]


# --- Joystick (0xB1 / 0x31) and Trigger (0xB2 / 0x32) --------------------------------------

@dataclass
class Stick:
    inner: int          # deadzone, 0..100
    outer: int          # outer range, 0..100 (stored as 100 - outer)
    curve: list[int]    # two curve points x1 y1 x2 y2, 0..255
    x_reverse: bool
    y_reverse: bool
    exchange: bool      # swap left/right stick (the app sets it on both)


def parse_sticks(p: list[int]) -> list[Stick]:
    l = p[1:]
    return [Stick(s[0], 100 - s[1], list(s[2:6]), bool(s[6] & 1), bool(s[6] & 2), bool(s[6] & 4))
            for s in (l[0:7], l[7:14])]


def sticks_payload(sticks: list[Stick]) -> list[int]:
    out = [14]
    for s in sticks:
        out += [s.inner, 100 - s.outer, *s.curve, s.x_reverse | s.y_reverse << 1 | s.exchange << 2]
    return out


@dataclass
class Trigger:
    start: int          # raw 0..200 (the app shows raw / 2)
    end: int            # raw 0..200 (stored as 200 - end)
    curve: list[int]
    exchange: bool      # swap L2/R2 (bit 2 of the flag byte, set on both triggers)


def parse_triggers(p: list[int]) -> list[Trigger]:
    l = p[1:]
    return [Trigger(t[0], 200 - t[1], list(t[2:6]), bool(t[6] & 4)) for t in (l[0:7], l[7:14])]


def triggers_payload(triggers: list[Trigger]) -> list[int]:
    out = [14]
    for t in triggers:
        out += [t.start, 200 - t.end, *t.curve, t.exchange << 2]
    return out


LINEAR_CURVE = [0x55, 0x54, 0xAA, 0xAA]  # factory curve, a straight line
# The app's curve presets (w1.u.D/E: rock_default, rock_fast, rock_slow, rock_smooth, rock_fine),
# as x1 y1 x2 y2 (TableView.h). The same list is used for both sticks and triggers.
CURVE_PRESETS = {
    "Default": [85, 85, 170, 170],
    "Quick": [35, 35, 136, 204],
    "Slow": [35, 35, 219, 145],
    "Smooth": [142, 142, 220, 157],
    "Fine": [67, 67, 72, 106],
}


# --- Response model for the live views -----------------------------------------------------
# A guess at what the firmware does, used only for drawing: below the deadzone the output is 0,
# past the outer range it is full, and in between the input is spread over 0..255 and sent
# through the curve, drawn as straight lines (0,0) → P1 → P2 → (255,255) like the app draws it.
# Nobody has measured how the firmware joins the points (x20ctl docs, section 5), or whether the
# stick deadzone is radial; this treats it as radial (on the stick's distance from centre).

# --- Live input reports over BLE (the app's Button Test screen) ----------------------------
# ButtonTestActivity.onResume → b1.P() → e.g0(): opcode 27 [02 df ab] starts them; onPause →
# e.O(): opcode 28 [02 df ab] stops them. They arrive as opcode 31 (0x1F) notifications
# (b1, `i6 == 31` → b1.l): records from decoded[5:-1], each [state, key, ...]:
#   sticks 0x12/0x13: [state, key, corrX, corrY, origX, origY] (6 bytes in the new protocol,
#     names from w1.u.K "originalX"/"correctedX"; 0..255, 128 = centre, larger y = down)
#   triggers 7/8:     [state, key, a, b] (ButtonTest draws a, the CK trigger screen draws b;
#     a = processed, b = raw, by analogy with the sticks: still to confirm on hardware)
#   other keys:       [state, key], state 1 = pressed
# A report of 20+ bytes with decoded[6] == 92 is motion-sensor data (b1.m), skipped here.
# While a screen is open the app also sends a heartbeat, opcode 29, every 750 ms (b1.g → e.c0(b1.d0)).
# ButtonTest sets d0 = 2, payload 05 df ab 00 06 05; other screens use d0 = 7 (… 00 02 0c). The last
# two bytes look like a speed setting (the app swaps them for some vivo/OPPO/Xiaomi phones).
OP_STREAM_START, OP_STREAM_STOP, OP_INPUT_REPORT, OP_HEARTBEAT = 0x1B, 0x1C, 0x1F, 0x1D
STREAM_PAYLOAD = [0x02, 0xDF, 0xAB]
# The heartbeat forms the app sends (e.c0(d0)), by the screen that sets d0. None = send nothing.
# The first is the default: on hardware (2026-12-06) Settings screens gave the smoothest reports.
HEARTBEATS: dict[str, list[int] | None] = {
    "Settings screens (00 02 0c)": [0x05, 0xDF, 0xAB, 0x00, 0x02, 0x0C],  # d0 = 7, HostActivity (smoothest)
    "Connect (00 0a 02)": [0x05, 0xDF, 0xAB, 0x00, 0x0A, 0x02],           # d0 = 4, ConnectionActivity
    "Button Test (00 06 05)": [0x05, 0xDF, 0xAB, 0x00, 0x06, 0x05],      # d0 = 2, ButtonTestActivity
    "Plain (02 df ab)": [0x02, 0xDF, 0xAB],                               # d0 = 0, default
    "None": None,
}
HEARTBEAT_EVERY = 0.75


def parse_input_report(dec: list[int]) -> dict[int, dict]:
    """Stick/trigger records of one decoded 0x1F packet: {key: {"fw": ..., "raw": ...}}."""
    if len(dec) >= 20 and dec[6] == 92:
        return {}
    r, out, i = dec[5:-1], {}, 0
    while i + 1 < len(r):
        key = r[i + 1]
        if key in (0x12, 0x13):
            if i + 6 > len(r):
                break
            out[key] = {"fw": (r[i + 2], r[i + 3]), "raw": (r[i + 4], r[i + 5])}
            i += 6
        elif key in (7, 8):
            if i + 4 > len(r):
                break
            out[key] = {"fw": r[i + 2], "raw": r[i + 3]}
            i += 4
        else:
            i += 2
    return out


def stick_xy(v: tuple[int, int]) -> tuple[float, float]:
    """Report stick bytes as -1..1 with y up."""
    return max(-1.0, min(1.0, (v[0] - 128) / 127)), max(-1.0, min(1.0, (128 - v[1]) / 127))


def _curve_pts(curve: list[int]) -> list[tuple[int, int]]:
    return [(0, 0), (curve[0], curve[1]), (curve[2], curve[3]), (255, 255)]


def curve_y(curve: list[int], x: float) -> float:
    """Curve output 0..255 for input x 0..255."""
    pts = _curve_pts(curve)
    for (xa, ya), (xb, yb) in zip(pts, pts[1:]):
        if x <= xb:
            return float(yb) if xb == xa else ya + (yb - ya) * (x - xa) / (xb - xa)
    return 255.0


def curve_x(curve: list[int], y: float) -> float:
    """Input 0..255 that gives output y (first match, for curves that aren't strictly rising)."""
    pts = _curve_pts(curve)
    for (xa, ya), (xb, yb) in zip(pts, pts[1:]):
        if min(ya, yb) <= y <= max(ya, yb):
            return float(xa) if yb == ya else xa + (xb - xa) * (y - ya) / (yb - ya)
    return 255.0


def shape(v: float, lo: float, hi: float, curve: list[int]) -> float:
    """Output 0..1 for physical input v 0..1, with deadzone lo and outer range hi as 0..1."""
    if v <= lo:
        return 0.0
    if v >= hi or hi <= lo:
        return 1.0
    return curve_y(curve, (v - lo) / (hi - lo) * 255) / 255


def unshape(out: float, lo: float, hi: float, curve: list[int], eps: float = 0.005) -> tuple[float, str]:
    """Estimate the physical input from an output, inverting shape().
    Returns (v, how): how is "=" for an estimate, "<=" inside the deadzone (v is then lo, an
    upper bound) and ">=" at full output (v is then hi, a lower bound)."""
    if out <= eps:
        return lo, "<="
    if out >= 1 - eps:
        return hi, ">="
    return lo + curve_x(curve, out * 255) / 255 * (hi - lo), "="


# --- Motor and Other (0xB3 / 0x33) ---------------------------------------------------------

MOTOR_LEVELS = [0, 51, 102, 153, 204, 255]  # w1.n0: level 0..5 upper bounds
NEVER = 0xFFFFFFFF


@dataclass
class Motor:
    left: int           # 0..255
    right: int
    extra: list[int]    # two more motor bytes, unused here (0)
    shutdown_raw: int   # u32 LE, units of 5 ms; NEVER = no auto shutdown

    @property
    def shutdown_minutes(self) -> int | None:
        return None if self.shutdown_raw == NEVER else self.shutdown_raw * 5 // 60000

    def set_shutdown_minutes(self, minutes: int | None) -> None:
        # z1.i.g: >= 357913 minutes (u32 overflow) is sent as ff ff ff ff
        self.shutdown_raw = NEVER if minutes is None or minutes >= 357913 else minutes * 60000 // 5


def motor_level(v: int) -> int:
    return next(i for i, hi in enumerate(MOTOR_LEVELS) if v <= hi)


def parse_motor(p: list[int]) -> Motor:
    l = p[1:]
    return Motor(l[0], l[1], list(l[2:4]), int.from_bytes(bytes(l[4:8]), "little"))


def motor_payload(m: Motor) -> list[int]:
    return [8, m.left, m.right, *m.extra, *m.shutdown_raw.to_bytes(4, "little")]


# --- Turbo (0xB4 / 0x34) -------------------------------------------------------------------

# z1.r.a: speed slider index 1..17 -> period in ms; the byte sent is ms / 10
TURBO_MS = [1000, 500, 330, 250, 200, 160, 140, 120, 110, 100, 90, 80, 70, 60, 50, 40, 30]
TURBO_LABEL = {13: "14Hz", 14: "17Hz", 15: "20Hz", 16: "25Hz", 17: "33Hz"}


def turbo_speed_label(byte: int) -> str:
    ms = byte * 10
    if ms in TURBO_MS:
        idx = TURBO_MS.index(ms) + 1
        return f"{TURBO_LABEL.get(idx, f'{idx}Hz')} ({ms} ms)"
    return f"raw {byte} ({ms} ms)"


@dataclass
class Turbo:
    speed: int                  # period / 10 ms
    pre: list[int]              # payload [2..3], passed through
    manual: list[bool]          # one per key of the manual list
    auto: list[bool]            # one per key of the auto list
    post: list[int]             # payload [10..13], passed through


def parse_turbo(p: list[int], n_manual: int, n_auto: int) -> Turbo:
    s = p[1:]
    return Turbo(s[0], list(s[1:3]), bits_lsb(s[3:6], n_manual), bits_lsb(s[6:9], n_auto), list(s[9:13]))


def turbo_payload(t: Turbo) -> list[int]:
    return [13, t.speed, *t.pre, *pack_lsb(t.manual, 3), *pack_lsb(t.auto, 3), *t.post]


# --- Macros (0xB5 / 0x35) ------------------------------------------------------------------

@dataclass
class MacroStep:
    pressed: set[int] = field(default_factory=set)              # 1-bit keys held in this step
    sticks: dict[int, int] = field(default_factory=dict)        # stick key -> direction 0..7
    ms: int = 0                                                 # 0 = firmware default (app shows 20 ms)


@dataclass
class Macro:
    interval_ms: int = 0        # Circle: repeat interval, 0 = off (12 bits x 5 ms, max 20475)
    flag: int = 0               # bit 7 of byte 2, passed through
    steps: list[MacroStep] = field(default_factory=list)


def parse_macro(data: list[int], keys: list[int]) -> Macro:
    """data = read reply after the step-count byte: [interval_lo, flag|hi, 5 bytes per step...]."""
    m = Macro(((data[1] & 0x0F) << 8 | data[0]) * 5, data[1] >> 7 & 1)
    for i in range(2, len(data) - 4, 5):
        st, step, pos = data[i:i + 5], MacroStep(), 0
        bits = bits_lsb(st[:3], 24)
        for k in keys:
            if k in STICK_KEYS:
                v = sum(bits[pos + b] << b for b in range(4))
                if v < STICK_IDLE:
                    step.sticks[k] = v
                pos += 4
            else:
                if bits[pos]:
                    step.pressed.add(k)
                pos += 1
        step.ms = (st[3] | st[4] << 8) * 5
        m.steps.append(step)
    return m


def macro_payload(m: Macro, keys: list[int]) -> list[int]:
    n = len(m.steps)
    if n == 0:
        return [0, 0, 0]
    iv = min(m.interval_ms // 5, 0xFFF)
    out = [n & 0xFF, iv & 0xFF, m.flag << 7 | (n >> 8 & 1) << 6 | iv >> 8]
    for st in m.steps:
        flags, pos = [False] * 24, 0
        for k in keys:
            if k in STICK_KEYS:
                v = st.sticks.get(k, STICK_IDLE)
                for b in range(4):
                    flags[pos + b] = bool(v >> b & 1)
                pos += 4
            else:
                flags[pos] = k in st.pressed
                pos += 1
        t = min(st.ms // 5, 0xFFFF)
        out += [*pack_lsb(flags, 3), t & 0xFF, t >> 8]
    return out


def macro_packets(slot: int, m: Macro, keys: list[int], hdr: kl.MultiHeader) -> list[bytes]:
    pl = macro_payload(m, keys)
    return [kl.build_macro(pl[i:i + 15], n, slot, hdr) for n, i in enumerate(range(0, len(pl), 15))]


def macro_to_json(m: Macro) -> dict:
    return {
        "interval_ms": m.interval_ms, "flag": m.flag,
        "steps": [{"keys": [key_name(k) for k in sorted(s.pressed)],
                   "sticks": {key_name(k): STICK_DIRS[v] for k, v in s.sticks.items()},
                   "ms": s.ms} for s in m.steps],
    }


def macro_from_json(d: dict) -> Macro:
    steps = [MacroStep({key_code(k) for k in s.get("keys", [])},
                       {key_code(k): STICK_DIRS.index(v) for k, v in s.get("sticks", {}).items()},
                       int(s.get("ms", 0))) for s in d.get("steps", [])]
    return Macro(int(d.get("interval_ms", 0)), int(d.get("flag", 0)), steps)


# --- device info ---------------------------------------------------------------------------

def parse_device_info(payload: list[int]) -> dict:
    """b1.S0: size prefix, then VID, PID, version, model byte."""
    c = payload[1:]
    if len(c) < 6:
        return {}
    info = {"vid": f"{c[0]:02x}{c[1]:02x}", "pid": f"{c[2]:02x}{c[3]:02x}", "firmware": f"{c[4]:x}.{c[5]:02x}"}
    if len(c) >= 7:
        info.update(model=c[6] & 0x0F, protocol_gen=c[6] >> 5)
    return info
