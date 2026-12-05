"""Turn a controller_state_*.json dump into a human-readable report laid out like
the KeyLinker app's simplified screens (Change Key, Joystick, Trigger, Motor,
Turbo, Other). Decoding follows z1.i / z1.j / z1.q and the w1.*0 fragments.

Usage: .venv\\Scripts\\python.exe report.py [states/controller_state_*.json]
       (defaults to the newest dump in states/; writes a .md next to it)
"""
import json
import sys
from pathlib import Path

from config import STATES_DIR

# res/mipmap ic_*_code_0xNN_<name>
KEY_NAMES = {
    0x01: "A", 0x02: "B", 0x03: "X", 0x04: "Y", 0x05: "L1", 0x06: "R1", 0x07: "L2", 0x08: "R2",
    0x09: "Select", 0x0A: "Start", 0x0B: "L3", 0x0C: "R3", 0x0D: "D-pad Down", 0x0E: "D-pad Up",
    0x0F: "D-pad Right", 0x10: "D-pad Left", 0x11: "Home", 0x14: "L4", 0x15: "R4", 0x16: "L5",
    0x17: "R5", 0x18: "ML", 0x19: "MR", 0x5D: "− (minus)", 0x5E: "+ (plus)", 0x60: "Turbo", 0x64: "Fn",
    2048: "(empty)",
}
GEAR4 = ["zero", "small", "medium", "large"]
SHUTDOWN = ["small", "medium (中)", "large", "∞"]


def key(code: int) -> str:
    return KEY_NAMES.get(code, f"0x{code:02x}")


def payload(dump: dict, label: str) -> list[int] | None:
    for r in dump["reads"].get(label, {}).get("replies", []):
        if r.get("crc_ok") and r.get("payload"):
            return list(bytes.fromhex(r["payload"]))
    return None


def rle(values: list[int]) -> list[int]:
    """z1.i.w/n/s: a value > 128 means 'continue the run for (v-128-1) more'."""
    out: list[int] = []
    for v in values:
        if v > 128:
            out += [out[-1] + k + 1 for k in range(v - 128 - 1)]
        else:
            out.append(v)
    return out


def gear_band(v: int, small: tuple, medium: tuple, large_from: int) -> str:
    """w1.r0.r / w1.t0.r: 0 -> zero, then small / medium / large bands."""
    if small[0] <= v <= small[1]:
        return GEAR4[1]
    if medium[0] <= v <= medium[1]:
        return GEAR4[2]
    return GEAR4[3] if v >= large_from else GEAR4[0]


def motor_level(v: int) -> int:
    """w1.n0.q: 0, 1-51, 52-102, 103-153, 154-204, 205-255 -> 0..5"""
    for level, hi in enumerate((0, 51, 102, 153, 204, 255)):
        if v <= hi:
            return level
    return 5


def bar(filled: int, total: int) -> str:
    return "▰" * filled + "▱" * (total - filled)


def bits_lsb_first(values: list[int]) -> str:
    return "".join(f"{v:08b}"[::-1] for v in values)


def change_key(dump: dict) -> list[str]:
    p = payload(dump, "change_key_mapping")
    if not p:
        return ["(no data)"]
    items = p[1:1 + p[0]]
    base = rle(items[1:])  # items[0] = number of keys
    lines = []
    km = dump["reads"].get("key_mapping")
    mapping = list(bytes.fromhex(km["items"])) if km and km.get("items") else None
    if km and km.get("count") == 0:
        mapping = [0] * len(base)  # count 0 = no remaps (what the reset write produces)
    if mapping is None:
        lines += ["_Current targets not in this dump (re-run read_state.py); showing keys only._", ""]
    rows = []
    for i, b in enumerate(base):
        if mapping is None or i >= len(mapping):
            target = "?"
        else:
            m = mapping[i]
            # z1.i.v: 0 -> unchanged; equal to source -> 2048 (empty key)
            target = key(b) if m == 0 else key(2048) if m == b else key(m)
        flag = "  ⚠ remapped" if target not in ("?", key(b)) else ""
        rows.append(f"| {key(b)} | {target}{flag} |")
    lines += ["| Button | Acts as |", "|---|---|", *rows]
    return lines


def joystick(dump: dict) -> list[str]:
    p = payload(dump, "sticks_3d_rock")
    if not p:
        return ["(no data)"]
    l = p[1:]
    out = []
    for name, s in (("Left rocker", l[0:7]), ("Right rocker", l[7:14])):
        g = gear_band(s[0], (1, 5), (6, 10), 11)
        out.append(f"- **{name}:** {g} {bar(GEAR4.index(g), 3)}  (deadzone {s[0]}, range {100 - s[1]}, curve {bytes(s[2:6]).hex(' ')})")
    return out


def trigger(dump: dict) -> list[str]:
    p = payload(dump, "triggers")
    if not p:
        return ["(no data)"]
    l = p[1:]
    out = []
    for name, t in (("Left trigger (L2)", l[0:7]), ("Right trigger (R2)", l[7:14])):
        g = gear_band(t[0], (1, 10), (11, 20), 21)
        exch = "ON ⚠" if (t[6] >> 2) & 1 else "off"
        # Advanced screen shows raw/2 (HostActivity.Md: (v+1)/2), e.g. 20/160 -> 10..80
        out.append(f"- **{name}:** {g} {bar(GEAR4.index(g), 3)}  (range {(t[0] + 1) // 2}..{(200 - t[1] + 1) // 2}, curve {bytes(t[2:6]).hex(' ')})")
    out.append(f"- **Exchange (L2/R2 trigger swap):** {'ON ⚠' if any((t[6] >> 2) & 1 for t in (l[0:7], l[7:14])) else 'off'}")
    return out


def motor_and_other(dump: dict) -> tuple[list[str], list[str]]:
    p = payload(dump, "motor_other")
    if not p:
        return ["(no data)"], ["(no data)"]
    l = p[1:]
    motor = []
    for name, v in (("Left motor", l[0]), ("Right motor", l[1])):
        lv = motor_level(v)
        motor.append(f"- **{name}:** {bar(lv, 5)} level {lv}/5, custom {round(v * 100 / 255)}%  (raw {v})")
    if l[2] or l[3]:
        motor.append(f"- Extra motors: {l[2]}, {l[3]}")
    raw = int.from_bytes(bytes(l[4:8]), "little")
    if raw == 0xFFFFFFFF:
        other = [f"- **No operation shutdown time:** {SHUTDOWN[3]} {bar(4, 4)}"]
    else:
        minutes = raw * 5 // 60000
        idx = 0 if minutes < 10 else 1 if minutes <= 20 else 2 if minutes <= 30 else 3
        other = [f"- **No operation shutdown time:** {SHUTDOWN[idx]} {bar(idx + 1, 4)}  ({minutes} min)"]
    return motor, other


def turbo(dump: dict) -> list[str]:
    page = payload(dump, "tooble_turbo")
    state = payload(dump, "misc_180")
    if not page or not state:
        return ["(no data)"]
    items = page[1:1 + page[0]]
    # z1.i.s: first run-length list (count = items[0]); z1.i.r: the list after it
    count, rest, first, second, seen = items[0], items[1:], [], [], 0
    for v in rest:
        target = first if len(first) < count else second
        if target is second and seen == 0:
            seen = 1  # i.r skips the second list's count byte
            continue
        if v > 128:
            target += [target[-1] + k + 1 for k in range(v - 128 - 1)]
        else:
            target.append(v)
    manual_keys, auto_keys = first, second
    s = state[1:]
    manual_bits = bits_lsb_first(s[3:6])
    auto_bits = bits_lsb_first(s[6:9])
    on_manual = [k for i, k in enumerate(manual_keys) if i < len(manual_bits) and manual_bits[i] == "1"]
    on_auto = [k for i, k in enumerate(auto_keys) if i < len(auto_bits) and auto_bits[i] == "1"]
    out = [f"- **Speed:** {turbo_hz(s[0])}  (period {s[0] * 10} ms)", "", "| Button | Manual turbo | Auto turbo |", "|---|---|---|"]
    for k in manual_keys:
        out.append(f"| {key(k)} | {'ON ⚠' if k in on_manual else 'off'} | {'ON ⚠' if k in on_auto else 'off'} |")
    return out


# z1.r.a: slider index (1-17) -> period in ms; HostActivity.Ac labels index 13-17 specially
TURBO_MS = {1: 1000, 2: 500, 3: 330, 4: 250, 5: 200, 6: 160, 7: 140, 8: 120, 9: 110, 10: 100,
            11: 90, 12: 80, 13: 70, 14: 60, 15: 50, 16: 40, 17: 30}
TURBO_LABEL = {13: "14Hz", 14: "17Hz", 15: "20Hz", 16: "25Hz", 17: "33Hz"}


def turbo_hz(raw: int) -> str:
    idx = next((i for i, ms in TURBO_MS.items() if ms == raw * 10), None)
    return f"raw {raw}" if idx is None else TURBO_LABEL.get(idx, f"{idx}Hz")


def raw_pages(dump: dict) -> list[str]:
    out = ["Pages read but not decoded yet:", ""]
    for label in ("page2", "page6", "page7", "lighting"):
        p = payload(dump, label)
        out.append(f"- `{label}`: {bytes(p).hex(' ') if p else '(no reply)'}")
    return out


STICK_DIR = ["up", "up-right", "right", "down-right", "down", "down-left", "left", "up-left"]
STICK_ROWS = {0x12: "Left stick", 0x13: "Right stick"}  # red / blue rows on the macro screen
DPAD = {0x0D, 0x0E, 0x0F, 0x10}


def macro_keys(dump: dict) -> list[int]:
    """0xB0 [0,5]: [n, count, run-length key list]; row order of the macro screen."""
    p = payload(dump, "macro")
    if not p:
        return []
    items = p[1:1 + p[0]]
    return rle(items[1:])


def decode_macro_step(step: list[int], keys: list[int]) -> tuple[list[str], int]:
    """HostActivity.m(): 3 mask bytes, each read LSB first; sticks take 4 bits
    (value >= 8 = idle, else direction 1..8), every other key 1 bit. Then u16 LE x5 ms."""
    bits = bits_lsb_first(step[:3])
    pressed, pos = [], 0
    for k in keys:
        if k in STICK_ROWS:
            v = int(bits[pos:pos + 4][::-1], 2)
            if v < 8:
                pressed.append(f"{STICK_ROWS[k]} {STICK_DIR[v]}")
            pos += 4
        else:
            if bits[pos] == "1":
                pressed.append(key(k))
            pos += 1
    return pressed, (step[3] | step[4] << 8) * 5


def macros(dump: dict) -> list[str]:
    m = dump.get("macros")
    if not m:
        return ["_Macros not in this dump (re-run read_state.py)._"]
    keys = macro_keys(dump)
    out = []
    for name, entry in m.items():
        data = list(bytes.fromhex(entry["data"])) if entry.get("data") else []
        if len(data) < 2:
            out += [f"### Macro {name}", "", "- (no data)", ""]
            continue
        interval = ((data[1] & 0x0F) << 8 | data[0]) * 5
        steps = [data[i:i + 5] for i in range(2, len(data) - 4, 5)]
        out += [f"### Macro {name}", "",
                f"- **Circle:** {'ON' if interval else 'off'}, {interval} ms  (flag nibble {data[1] >> 4:x})",
                f"- **Steps:** {len(steps) or 'none (empty)'}  (raw `{entry['data']}`)", ""]
        if not steps:
            continue
        out += ["| Step | Keys | Time |", "|---|---|---|"]
        for i, st in enumerate(steps, 1):
            pressed, ms = decode_macro_step(st, keys)
            out.append(f"| {i} | {', '.join(pressed) or '(none)'} | {ms} ms |")
        out.append("")
    return out


def device(dump: dict) -> list[str]:
    info = dump["reads"].get("device_info", {}).get("parsed", {})
    return [f"- {k}: {v}" for k, v in info.items()] or ["(no data)"]


def render(dump: dict) -> str:
    motor, other = motor_and_other(dump)
    sections = [
        ("Device", device(dump)),
        ("Change Key", change_key(dump)),
        ("Joystick", joystick(dump)),
        ("Trigger", trigger(dump)),
        ("Motor", motor),
        ("Turbo", turbo(dump)),
        ("Macros", macros(dump)),
        ("Other", other),
        ("Raw", raw_pages(dump)),
    ]
    out = [f"# EvoFox One X settings: {dump.get('time', '')}", "", f"Controller `{dump.get('address', '')}`", ""]
    for title, lines in sections:
        out += [f"## {title}", "", *lines, ""]
    return "\n".join(out)


def write_report(json_path: Path) -> Path:
    dump = json.loads(Path(json_path).read_text())
    md = Path(json_path).with_suffix(".md")
    md.write_text(render(dump), encoding="utf-8")
    return md


if __name__ == "__main__":
    if len(sys.argv) > 1:
        path = Path(sys.argv[1])
    else:
        dumps = list(STATES_DIR.glob("controller_state_*.json"))
        if not dumps:
            sys.exit(f"No dumps in {STATES_DIR}. Run read_state.py first.")
        path = max(dumps, key=lambda p: p.stat().st_mtime)
    md = write_report(path)
    sys.stdout.reconfigure(encoding="utf-8")
    print(md.read_text(encoding="utf-8"))
