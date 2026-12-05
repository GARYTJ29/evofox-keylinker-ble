"""BLE connection to the controller: reads every settings page, sends write packets.

Reads are the requests the app sends when it opens each screen. Writes go out only
through send(), which the GUI calls after showing the exact bytes and getting a confirm.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from bleak import BleakClient, BleakScanner

import keylinker_proto as kl
import kl_settings as ks
from config import STATES_DIR

REPLY_WAIT = 1.5


class WriteError(Exception):
    pass


class Device:
    def __init__(self, address: str, log=print) -> None:
        self.address = address
        self.log = log
        self.client: BleakClient | None = None
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.seq = kl.Sequencer()
        self.hdr = kl.MultiHeader()  # one per connection, like the app's util.e singleton

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected

    async def connect(self) -> None:
        if self.connected:
            return
        self.log(f"Connecting to {self.address} ...")
        self.client = BleakClient(self.address, timeout=20.0)
        await self.client.connect()
        self.inbox = asyncio.Queue()
        await self.client.start_notify(kl.CHAR_NOTIFY, lambda _c, d: self.inbox.put_nowait(bytes(d)))
        await asyncio.sleep(0.5)
        self._drain()
        self.log("Connected.")

    async def disconnect(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            finally:
                self.client = None
            self.log("Disconnected.")

    def _drain(self) -> None:
        while not self.inbox.empty():
            self.inbox.get_nowait()

    async def xfer(self, plain: bytes, wait: float = REPLY_WAIT) -> bytes | None:
        """Write one plaintext packet; return the decoded reply whose seq (byte 2) matches."""
        await self.connect()
        self._drain()
        await self.client.write_gatt_char(kl.CHAR_WRITE, kl.encode(plain), response=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while (left := deadline - loop.time()) > 0:
            try:
                dec = kl.decode(await asyncio.wait_for(self.inbox.get(), timeout=left))
            except asyncio.TimeoutError:
                break
            if kl.check(dec) and dec[2] == plain[2]:
                return dec
        return None

    async def read(self, op: int, payload: list[int], retries: int = 1) -> list[int] | None:
        for _ in range(retries + 1):
            dec = await self.xfer(kl.build(op, payload, self.seq.next()))
            if dec is not None:
                return list(dec[4:-1])
        return None

    async def read_key_mapping(self) -> tuple[list[int], int | None]:
        """0xB6 [i]: count-prefixed, multi-packet."""
        items, count = [], None
        for idx in range(16):
            p = await self.read(0xB6, [idx])
            if p is None:
                break
            if count is None:
                count, p = p[0], p[1:]
            items += p
            if len(items) >= count:
                break
        return items[:count or 0], count

    async def read_macro(self, slot: int) -> list[int] | None:
        """0xB5 [packet, slot], new-protocol form (needs the page6 read first)."""
        data, total = [], None
        for idx in range(16):
            p = await self.read(0xB5, [idx, slot])
            if p is None:
                break
            if total is None:
                steps = p[0] | ((p[2] >> 6 & 1) << 8 if len(p) > 2 else 0)
                total, p = 2 + 5 * steps, p[1:]
            data += p
            if len(data) >= total:
                return data[:total]
        return None

    async def read_all(self) -> dict:
        """Every page the app reads; raw payloads as int lists."""
        s: dict = {"time": datetime.now().isoformat(timespec="seconds"), "pages": {}}
        reads = [
            ("device_info", 0x91, []), ("page1", 0xB0, [0, 1]), ("change_key_page", 0xB0, [0, 3]),
            ("turbo_page", 0xB0, [0, 4]), ("macro_page", 0xB0, [0, 5]),
            ("page6", 0xB0, [0, 6]),  # switches macro replies to the new-protocol form
            ("sticks", 0xB1, [0]), ("triggers", 0xB2, [0]), ("motor", 0xB3, [0]), ("turbo", 0xB4, [0]),
        ]
        for label, op, payload in reads:
            s["pages"][label] = await self.read(op, payload)
            self.log(f"  read {label:<16} {_hex(s['pages'][label])}")
        items, count = await self.read_key_mapping()
        s["key_mapping"] = {"items": items, "count": count}
        self.log(f"  read key_mapping      count={count} {_hex(items)}")
        page1 = s["pages"]["page1"] or []
        s["macros"] = {}
        for slot in range(8):
            if len(page1) > 5 and page1[5] >> slot & 1:
                s["macros"][slot] = await self.read_macro(slot)
                self.log(f"  read macro {ks.MACRO_SLOTS[slot]:<11} {_hex(s['macros'][slot])}")
        return s

    async def send(self, packets: list[bytes]) -> list[bytes]:
        acks = []
        for pk in packets:
            self.log(f"  send {pk.hex(' ')}")
            dec = await self.xfer(pk)
            if dec is None:
                raise WriteError(f"No ack for packet {pk.hex(' ')}. Stopped; reload before retrying.")
            self.log(f"  ack  {dec.hex(' ')}")
            acks.append(dec)
        return acks


def _hex(v) -> str:
    return "(no reply)" if v is None else bytes(v).hex(" ")


def save_backup(state: dict, tag: str = "app") -> str:
    STATES_DIR.mkdir(exist_ok=True)
    path = STATES_DIR / f"{tag}_backup_{datetime.now():%Y%m%d_%H%M%S}.json"
    out = {k: v for k, v in state.items()}
    out["pages"] = {k: _hex(v) for k, v in state["pages"].items()}
    out["key_mapping"] = {"count": state["key_mapping"]["count"], "items": _hex(state["key_mapping"]["items"])}
    out["macros"] = {ks.MACRO_SLOTS[k]: _hex(v) for k, v in state["macros"].items()}
    path.write_text(json.dumps(out, indent=2))
    return str(path)


async def scan(seconds: float = 8.0) -> list[tuple[str, str]]:
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    out = []
    for addr, (dev, adv) in found.items():
        name = dev.name or adv.local_name or ""
        if "evofox" in name.lower() or ks_service(adv):
            out.append((addr, name))
    return out


def ks_service(adv) -> bool:
    return kl.SERVICE in [u.lower() for u in adv.service_uuids]
