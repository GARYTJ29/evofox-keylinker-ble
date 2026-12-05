"""Write the Change Key mapping (opcode 0x36, util.e.k0 via b1.w1).

Default action: reset every button to itself (the app sends the one-packet
"no changes" form, payload [0]). Without --send it only prints the exact bytes.

Flow: connect, read base keys (0xB0 [0,3]) and current targets (0xB6),
print the packet(s), send if --send, wait for the 0x36 ack, re-read 0xB6.

Usage: .venv\\Scripts\\python.exe write_change_key.py           (dry run)
       .venv\\Scripts\\python.exe write_change_key.py --send    (write)
"""
import asyncio
import sys

from bleak import BleakClient

import keylinker_proto as kl
from config import controller_address
from report import key, rle

OP_CHANGE_KEY = 0x36
REPLY_WAIT = 1.5


def build_packets(base: list[int], targets: list[int], hdr: kl.MultiHeader) -> list[bytes]:
    """b1.w1(): no differences -> k0([0], 0); otherwise [count, per-slot...] in 15-byte chunks.
    Per slot: 0 = unchanged, base key = empty key (2048 in the UI), else target code."""
    if all(t == b for t, b in zip(targets, base)):
        return [kl.build_multi(OP_CHANGE_KEY, [0], 0, hdr)]
    data = [len(targets)] + [0 if t == b else (b if t == 2048 else t) for b, t in zip(base, targets)]
    return [kl.build_multi(OP_CHANGE_KEY, data[i:i + 15], n, hdr) for n, i in enumerate(range(0, len(data), 15))]


async def main() -> None:
    send = "--send" in sys.argv
    address = controller_address()
    inbox: asyncio.Queue = asyncio.Queue()
    seq = kl.Sequencer()

    async with BleakClient(address, timeout=20.0) as client:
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
                    if kl.check(dec):
                        out.append(dec)
            except asyncio.TimeoutError:
                pass
            return out

        async def read_targets() -> list[int]:
            items, count = [], None
            for idx in range(16):
                replies = await xfer(kl.build(0xB6, [idx], seq.next()))
                if not replies:
                    break
                data = list(replies[0][4:-1])
                if count is None:
                    count, data = data[0], data[1:]
                items += data
                if len(items) >= count:
                    break
            return items[:count or 0]

        page = await xfer(kl.build(0xB0, [0, 3], seq.next()))
        p = list(page[0][4:-1])
        base = rle(p[1:1 + p[0]][1:])
        current = await read_targets()
        print("Base keys:      ", " ".join(f"{b:02x}" for b in base))
        print("Current (0xB6): ", " ".join(f"{b:02x}" for b in current))
        for b, m in zip(base, current):
            if m:
                print(f"  {key(b)} -> {key(b) if m == b else key(m)}")

        targets = list(base)  # every button acts as itself
        packets = build_packets(base, targets, kl.MultiHeader())
        for pk in packets:
            print(f"Packet plain:   {pk.hex(' ')}")
            print(f"Packet on air:  {kl.encode(pk).hex(' ')}")
        if not send:
            print("\nDry run. Re-run with --send to write.")
            return

        for pk in packets:
            replies = await xfer(pk)
            print("Reply:", [r.hex(" ") for r in replies] or "none")
            # b1.e1 matches replies by seq (byte 2), not opcode; this firmware answers 0x19
            if not any(r[2] == pk[2] for r in replies):
                print("No ack with matching seq. Stopping.")
                break
        after = await read_targets()
        print("After (0xB6):   ", " ".join(f"{b:02x}" for b in after))
        print("All default (count 0 = no remaps)." if not any(after) else "Still remapped.")
        await client.stop_notify(kl.CHAR_NOTIFY)


if __name__ == "__main__":
    asyncio.run(main())
