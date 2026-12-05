"""Swap the contents of two macro slots (opcode 0x35, z1.h.e -> b1.B1 -> e.m0).

Reads both slots in the app's new-protocol mode (after a 0xB0 [0,6] read, like the
app's connect handshake z1.k), builds each slot's write from the other slot's data,
prints the exact bytes, and writes only with --send. Re-reads both slots afterwards.

This controller runs in new-protocol mode (page1 [8] bit 1 -> j0.f2777j), where the app
writes macros via z1.h.e -> b1.B1, not HostActivity.P9. B1's new-protocol payload:
[steps & 0xFF, interval_lo, flag<<7 | (steps>>8)<<6 | interval_hi, 5 bytes/step...],
15-byte chunks; empty macro = [0, 0, 0]. (P9's [5*steps+2, ...] form is acked but ignored.)

Usage: .venv\\Scripts\\python.exe swap_macros.py M3 M4          (dry run)
       .venv\\Scripts\\python.exe swap_macros.py M3 M4 --send   (write)
"""
import asyncio
import sys

from bleak import BleakClient

import keylinker_proto as kl
from config import controller_address
from read_state import MACRO_SLOTS

REPLY_WAIT = 1.5


def write_payload(data: list[int]) -> list[int]:
    """data = read reply after the step-count byte: [lo, flags|hi, step bytes...]."""
    steps = (len(data) - 2) // 5
    if steps == 0:
        return [0, 0, 0]  # b1.B1 with j0.f2777j
    hi = (data[1] & ~0x40) | ((steps >> 8) & 1) << 6
    return [steps & 0xFF, data[0], hi, *data[2:]]


def packets_for(slot: int, data: list[int], hdr: kl.MultiHeader) -> list[bytes]:
    pl = write_payload(data)
    return [kl.build_macro(pl[i:i + 15], n, slot, hdr) for n, i in enumerate(range(0, len(pl), 15))]


async def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    send = "--send" in sys.argv
    if len(args) != 2 or any(a.upper() not in MACRO_SLOTS for a in args):
        sys.exit(f"usage: swap_macros.py <slot> <slot> [--send]   slots: {' '.join(MACRO_SLOTS)}")
    a, b = (MACRO_SLOTS.index(x.upper()) for x in args)

    inbox: asyncio.Queue = asyncio.Queue()
    seq = kl.Sequencer()
    async with BleakClient(controller_address(), timeout=20.0) as client:
        await client.start_notify(kl.CHAR_NOTIFY, lambda _c, d: inbox.put_nowait(bytes(d)))
        await asyncio.sleep(0.5)
        while not inbox.empty():
            inbox.get_nowait()

        async def xfer(plain: bytes) -> list[bytes]:
            await client.write_gatt_char(kl.CHAR_WRITE, kl.encode(plain), response=True)
            out = []
            try:
                while True:
                    dec = kl.decode(await asyncio.wait_for(inbox.get(), timeout=REPLY_WAIT))
                    if kl.check(dec) and dec[2] == plain[2]:
                        out.append(dec)
            except asyncio.TimeoutError:
                pass
            return out

        async def read_macro(slot: int) -> list[int]:
            data, total = [], None
            for idx in range(16):
                replies = await xfer(kl.build(0xB5, [idx, slot], seq.next()))
                if not replies:
                    break
                chunk = list(replies[0][4:-1])
                if total is None:
                    steps = chunk[0] | ((chunk[2] >> 6 & 1) << 8 if len(chunk) > 2 else 0)
                    total, chunk = 2 + 5 * steps, chunk[1:]
                data += chunk
                if len(data) >= total:
                    break
            if total is None or len(data) < total:
                raise SystemExit(f"Could not read {MACRO_SLOTS[slot]} completely: {bytes(data).hex(' ')}")
            return data[:total]

        await xfer(kl.build(0xB0, [0, 6], seq.next()))  # new-protocol mode, as the app does
        da, db = await read_macro(a), await read_macro(b)
        print(f"{MACRO_SLOTS[a]} now: {bytes(da).hex(' ')}")
        print(f"{MACRO_SLOTS[b]} now: {bytes(db).hex(' ')}")
        if da == db:
            print("Slots are identical; nothing to swap.")
            return

        hdr = kl.MultiHeader()
        plan = [(a, packets_for(a, db, hdr)), (b, packets_for(b, da, hdr))]
        for slot, pks in plan:
            for pk in pks:
                print(f"Write {MACRO_SLOTS[slot]}: plain {pk.hex(' ')}   on air {kl.encode(pk).hex(' ')}")
        if not send:
            print("\nDry run. Re-run with --send to write.")
            return

        for slot, pks in plan:
            for pk in pks:
                replies = await xfer(pk)
                print(f"  {MACRO_SLOTS[slot]} reply:", [r.hex(" ") for r in replies] or "none")
                if not replies:
                    raise SystemExit("No ack (matching seq). Stopping; re-read before retrying.")
        await asyncio.sleep(0.5)
        na, nb = await read_macro(a), await read_macro(b)
        print(f"{MACRO_SLOTS[a]} after: {bytes(na).hex(' ')}")
        print(f"{MACRO_SLOTS[b]} after: {bytes(nb).hex(' ')}")
        print("Swapped." if (na, nb) == (db, da) else "Not as expected; check the dump.")
        await client.stop_notify(kl.CHAR_NOTIFY)


if __name__ == "__main__":
    asyncio.run(main())
