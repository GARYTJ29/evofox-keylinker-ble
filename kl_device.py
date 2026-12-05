"""BLE connection to the controller: reads every settings page, sends write packets.

Reads are the requests the app sends when it opens each screen. Writes go out only
through send(), which the GUI calls after showing the exact bytes and getting a confirm.
"""
from __future__ import annotations

import asyncio
import json
import time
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
        self.live: dict[int, dict] = {}   # latest 0x1F record per stick/trigger key (see stream())
        self.live_time = 0.0               # time.monotonic() of the last report
        self.streaming = False
        self.notes_left = 0                # unsolicited notifications still to log (stream diagnostics)
        self.reports_seen = 0
        self.heartbeat = next(iter(ks.HEARTBEATS))  # key of ks.HEARTBEATS, may change while streaming
        self.csv = None                             # recording of every report while streaming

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
        self.streaming = False
        await self.client.start_notify(kl.CHAR_NOTIFY, self._notify)
        await asyncio.sleep(0.5)
        self._drain()
        self.log("Connected.")

    def _notify(self, _char, data) -> None:
        """Live input reports (0x1F) update self.live; everything else goes to the reply queue."""
        raw = bytes(data)
        try:
            dec = kl.decode(raw)
        except Exception:
            dec = b""
        if len(dec) > 5 and dec[0] == ks.OP_INPUT_REPORT and kl.check(dec):
            self.reports_seen += 1
            if self.reports_seen <= 3:
                self.log(f"  report {dec.hex(' ')}")
            recs = ks.parse_input_report(list(dec))
            if self.csv:
                t = f"{time.monotonic() - self.csv_t0:.4f}"
                for k, r in recs.items():
                    fw = r["fw"] if isinstance(r["fw"], tuple) else (r["fw"], "")
                    raw = r["raw"] if isinstance(r["raw"], tuple) else (r["raw"], "")
                    self.csv.write(f"{t},{k:#04x},{fw[0]},{fw[1]},{raw[0]},{raw[1]},{self.heartbeat},{dec.hex(' ')}\n")
            if recs:
                self.live.update(recs)
                self.live_time = time.monotonic()
            return
        if self.streaming and self.notes_left > 0:
            self.notes_left -= 1
            ok = "crc ok" if dec and kl.check(dec) else "bad crc/undecodable"
            self.log(f"  notify {raw.hex(' ')} -> {dec.hex(' ') if dec else '?'} ({ok})")
        self.inbox.put_nowait(raw)

    def stream_packet(self, on: bool) -> bytes:
        op = ks.OP_STREAM_START if on else ks.OP_STREAM_STOP
        return kl.build(op, ks.STREAM_PAYLOAD, self.seq.next())

    async def stream(self, on: bool, packet: bytes | None = None) -> bytes | None:
        """Start/stop the live input reports, as the app's Button Test screen does. Not a settings write."""
        pk = packet or self.stream_packet(on)
        self.log(f"  send {pk.hex(' ')}  (live input {'on' if on else 'off'})")
        if on:
            self.reports_seen, self.notes_left = 0, 20
            if not self.csv:
                STATES_DIR.mkdir(exist_ok=True)
                path = STATES_DIR / f"live_{datetime.now():%Y%m%d_%H%M%S}.csv"
                self.csv = open(path, "w", buffering=1)
                self.csv_t0 = time.monotonic()
                self.csv.write("t,key,fw_x,fw_y,raw_x,raw_y,heartbeat,packet\n")
                self.log(f"  recording reports to {path}")
        else:
            self.streaming = False  # stops the heartbeat
            if self.csv:
                self.csv.close()
                self.csv = None
        dec = await self.xfer(pk)
        self.log(f"  ack  {dec.hex(' ')}" if dec else "  (no ack)")
        if on and not self.streaming:
            self.streaming = True
            asyncio.get_running_loop().create_task(self._heartbeat())
        if not on:
            self.live.clear()
            self.log(f"  live input off; {self.reports_seen} input reports received")
        return dec

    def heartbeat_packet(self) -> bytes | None:
        pl = ks.HEARTBEATS.get(self.heartbeat)
        return kl.build(ks.OP_HEARTBEAT, pl, self.seq.next()) if pl else None

    async def _heartbeat(self) -> None:
        """The app's 750 ms keep-alive, for as long as the stream is on. Also logs the report rate."""
        n, logged, last_kind = 0, 0, None
        loop = asyncio.get_running_loop()
        t_rate, n_rate = loop.time(), self.reports_seen
        while True:
            await asyncio.sleep(ks.HEARTBEAT_EVERY)
            if not (self.streaming and self.connected):
                return
            n += 1
            if loop.time() - t_rate >= 3:
                rate = (self.reports_seen - n_rate) / (loop.time() - t_rate)
                self.log(f"  live input: {rate:.0f} reports/s  (heartbeat: {self.heartbeat})")
                t_rate, n_rate = loop.time(), self.reports_seen
            if n == 8 and not self.reports_seen:
                self.log("  still no input reports after 6 s")
            pk = self.heartbeat_packet()
            if self.heartbeat != last_kind:
                last_kind, logged = self.heartbeat, 0
            if pk is None:
                continue
            logged += 1
            if logged <= 1:
                self.log(f"  send {pk.hex(' ')}  (heartbeat {self.heartbeat}, every {ks.HEARTBEAT_EVERY * 1000:.0f} ms)")
            try:
                await self.client.write_gatt_char(kl.CHAR_WRITE, kl.encode(pk), response=True)
            except Exception as e:
                self.log(f"  heartbeat failed: {type(e).__name__}: {e}")
                return

    async def disconnect(self) -> None:
        if self.client is not None:
            if self.streaming and self.connected:
                try:
                    await self.stream(False)
                except Exception:
                    pass
            try:
                await self.client.disconnect()
            finally:
                self.client = None
                self.streaming = False
                if self.csv:
                    self.csv.close()
                    self.csv = None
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
