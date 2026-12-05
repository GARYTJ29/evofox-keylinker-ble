"""Read-only dump of the EvoFox One X settings over the KeyLinker BLE protocol.

Sends only the read requests the KeyLinker app sends when opening each screen.
No write/apply opcodes (22-55) are ever sent. Also reads every macro slot (0xB5). Output: states/controller_state_<time>.json

Usage: .venv\\Scripts\\python.exe read_state.py [address]
       (address defaults to EVOFOX_ADDRESS from the environment or .env)
"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from bleak import BleakClient

import keylinker_proto as kl
from config import STATES_DIR, controller_address

REPLY_WAIT = 1.5  # seconds to collect notifications after each request

# (label, opcode, payload): the app's read requests, from HostActivity menu handlers
READS = [
    ("device_info", 0x91, []),              # e.L()        -> VID/PID/firmware/model
    ("page1", 0xB0, [0, 1]),                # e.t(1)
    ("page2", 0xB0, [0, 2]),
    ("change_key_mapping", 0xB0, [0, 3]),   # e.m(0,3)     "Change Key" screen
    ("tooble_turbo", 0xB0, [0, 4]),         # e.y(0,4)     turbo/toggle screen
    ("macro", 0xB0, [0, 5]),                # e.s(0,5)     macro screen
    ("page6", 0xB0, [0, 6]),
    ("page7", 0xB0, [0, 7]),
    ("sticks_3d_rock", 0xB1, [0]),          # e.v(0)
    ("triggers", 0xB2, [0]),                # e.z(0)       trigger range/curve/exchange
    ("motor_other", 0xB3, [0]),             # e.u(0)       vibration / other
    ("misc_180", 0xB4, [0]),                # e.w(0)
    ("lighting", 0xB7, [0]),                # e.q(0)
]

# Multi-packet reads: first reply byte = item count; ask for packet idx+1 until complete.
# (label, opcode, payload builder for packet index) - from z1.j (change key) / z1.h
MULTI_READS = [
    ("key_mapping", 0xB6, lambda i: [i]),   # e.l(i): current Change Key targets
]


MACRO_SLOTS = ["M1", "M2", "M3", "M4", "M5", "M6", "ML", "MR"]  # HostActivity: ja 0..7


def macro_slots(page1: list[int]) -> list[int]:
    """HostActivity: page1 payload [5] is a bitmask of present macro slots, bit i = slot i."""
    return [i for i in range(8) if len(page1) > 5 and (page1[5] >> i) & 1]


def parse_device_info(payload: bytes) -> dict:
    """b1.S0(): first byte of the reply is a size prefix, then VID, PID, version, model byte."""
    c = list(payload[1:]) if payload else []
    if len(c) < 6:
        return {}
    info = {
        "vid": f"{c[0]:02x}{c[1]:02x}",
        "pid": f"{c[2]:02x}{c[3]:02x}",
        "firmware": f"{c[4]:x}.{c[5]:02x}",
    }
    if len(c) >= 7:
        bits = f"{c[6]:08b}"
        info.update(model=int(bits[4:], 2), sensor=int(bits[3], 2), protocol_gen=int(bits[:3], 2))
    return info


async def main() -> None:
    address = sys.argv[1] if len(sys.argv) > 1 else controller_address()
    inbox: asyncio.Queue = asyncio.Queue()

    def on_notify(_char, data: bytearray) -> None:
        inbox.put_nowait(bytes(data))

    seq = kl.Sequencer()
    results = {"address": address, "time": datetime.now().isoformat(timespec="seconds"), "reads": {}}

    print(f"Connecting to {address} ...")
    async with BleakClient(address, timeout=20.0) as client:
        await client.start_notify(kl.CHAR_NOTIFY, on_notify)
        await asyncio.sleep(0.5)
        while not inbox.empty():  # anything sent unprompted
            results.setdefault("unsolicited", []).append(inbox.get_nowait().hex(" "))

        async def request(op: int, payload) -> tuple[bytes, list]:
            plain = kl.build(op, payload, seq.next())
            await client.write_gatt_char(kl.CHAR_WRITE, kl.encode(plain), response=True)
            replies = []
            try:
                while True:
                    wire = await asyncio.wait_for(inbox.get(), timeout=REPLY_WAIT)
                    dec = kl.decode(wire)
                    replies.append({
                        "wire": wire.hex(" "),
                        "decoded": dec.hex(" "),
                        "crc_ok": kl.check(dec),
                        "seq_match": len(dec) > 2 and dec[2] == plain[2],
                        "payload": dec[4:-1].hex(" ") if len(dec) > 5 else "",
                    })
            except asyncio.TimeoutError:
                pass
            return plain, replies

        for label, op, build_payload in MULTI_READS:
            packets, items, count = [], [], None
            for idx in range(16):  # safety cap
                plain, replies = await request(op, build_payload(idx))
                packets.append({"request": plain.hex(" "), "replies": replies})
                good = [r for r in replies if r["crc_ok"] and r["seq_match"]]
                if not good:
                    break
                data = list(bytes.fromhex(good[0]["payload"]))
                if count is None:
                    count, data = data[0], data[1:]
                items += data
                if len(items) >= count:
                    break
            results["reads"][label] = {"packets": packets, "count": count, "items": bytes(items).hex(" ")}
            print(f"  {label:<20} {len(packets)} packet(s), {len(items)}/{count} items")

        for label, op, payload in READS:
            plain, replies = await request(op, payload)
            entry = {"request": plain.hex(" "), "replies": replies}
            if label == "device_info" and replies and replies[0]["crc_ok"]:
                entry["parsed"] = parse_device_info(bytes.fromhex(replies[0]["payload"]))
            results["reads"][label] = entry
            ok = sum(r["crc_ok"] for r in replies)
            print(f"  {label:<20} req {plain.hex(' ')}  -> {len(replies)} repl(ies), {ok} valid")

        # Macros: 0xB5 [packet, slot] (b1.D / e.x). After the page6 read above the controller
        # answers in the new-protocol form: [steps, interval_lo, flags|interval_hi, 5 bytes/step...]
        # (steps bit 8 = byte 2 bit 6). Before page6 byte 0 would be the byte count instead.
        page1 = results["reads"]["page1"]["replies"]
        p1 = list(bytes.fromhex(page1[0]["payload"])) if page1 and page1[0]["crc_ok"] else []
        macros = {}
        for slot in macro_slots(p1):
            packets, data, total = [], [], None
            for idx in range(16):
                plain, replies = await request(0xB5, [idx, slot])
                packets.append({"request": plain.hex(" "), "replies": replies})
                good = [r for r in replies if r["crc_ok"] and r["seq_match"]]
                if not good:
                    break
                chunk = list(bytes.fromhex(good[0]["payload"]))
                if total is None:
                    steps = chunk[0] | ((chunk[2] >> 6 & 1) << 8 if len(chunk) > 2 else 0)
                    total, chunk = 2 + 5 * steps, chunk[1:]
                data += chunk
                if len(data) >= total:
                    break
            macros[MACRO_SLOTS[slot]] = {"slot": slot, "packets": packets, "total": total,
                                         "data": bytes(data[:total or 0]).hex(" ")}
            print(f"  macro {MACRO_SLOTS[slot]:<14} {len(packets)} packet(s), {len(data)}/{total} bytes")
        results["macros"] = macros

        await client.stop_notify(kl.CHAR_NOTIFY)

    STATES_DIR.mkdir(exist_ok=True)
    out = STATES_DIR / f"controller_state_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps(results, indent=2))
    print(f"\nSaved {out}")
    info = results["reads"].get("device_info", {}).get("parsed")
    if info:
        print("Device info:", info)
    try:
        import report
        md = report.write_report(out)
        print(f"Report: {md}\n")
        print(md.read_text(encoding="utf-8"))
    except Exception as exc:  # the raw dump is what matters; report is a convenience
        print(f"(report failed: {type(exc).__name__}: {exc})")


if __name__ == "__main__":
    asyncio.run(main())
