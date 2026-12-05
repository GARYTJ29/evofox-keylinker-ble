"""Read-only probe: look for controllers exposing the KeyLinker BLE service.

Sends nothing to any device except standard GATT service discovery.
Usage: .venv\\Scripts\\python.exe probe.py [address ...]
       (with no address, inspects EVOFOX_ADDRESS if set; otherwise scans only)
"""
import asyncio
import sys

from bleak import BleakClient, BleakScanner

from config import env_address

KEYLINKER_SERVICE = "d7f010e0-660d-46e9-96c3-19c4148bdab5"


async def scan(seconds: float = 15.0) -> None:
    print(f"Scanning BLE advertisements for {seconds:.0f}s...")
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    for addr, (dev, adv) in sorted(found.items(), key=lambda kv: -kv[1][1].rssi):
        uuids = [u.lower() for u in adv.service_uuids]
        flag = "  <-- KEYLINKER SERVICE" if KEYLINKER_SERVICE in uuids else ""
        print(f"  {addr}  rssi={adv.rssi:>4}  name={dev.name or adv.local_name or '?'}{flag}")
        if uuids:
            print(f"      services: {', '.join(uuids)}")


async def inspect(address: str) -> None:
    print(f"\nTrying GATT connection to {address} ...")
    try:
        async with BleakClient(address, timeout=20.0) as client:
            print(f"  connected: {client.is_connected}")
            for svc in client.services:
                flag = "  <-- KEYLINKER SERVICE" if svc.uuid.lower() == KEYLINKER_SERVICE else ""
                print(f"  service {svc.uuid}{flag}")
                for ch in svc.characteristics:
                    print(f"      char {ch.uuid}  [{', '.join(ch.properties)}]")
    except Exception as exc:  # report and move on; this is a probe
        print(f"  failed: {type(exc).__name__}: {exc}")


async def main() -> None:
    await scan()
    targets = sys.argv[1:] or [a for a in [env_address()] if a]
    if not targets:
        print("\nNo address given and EVOFOX_ADDRESS is not set: scan only.")
    for address in targets:
        await inspect(address)


if __name__ == "__main__":
    asyncio.run(main())
