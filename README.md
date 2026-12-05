# evofox

Reads (and eventually fixes) the settings of an **EvoFox One X** controller from Windows over Bluetooth LE, without the KeyLinker phone app.

The controller is configured through the KeyLinker protocol. This project reimplements it in Python, based on a decompiled copy of KeyLinker 3.73.

## GUI

```powershell
.venv\Scripts\python.exe keylinker_app.py
```

Or double-click `KeyLinker.bat`, which starts the GUI without a console window. For a desktop shortcut, right-click it and choose Send to > Desktop (create shortcut).

Has the KeyLinker app's screens (Change Key, Joystick, Trigger, Motor, Turbo, Macro, Other) plus Factory reset. Connecting reads everything and saves a backup in `states/`. Apply shows the exact packets and writes only after you confirm. Macros can be saved and loaded as JSON presets. Sample presets for a few games are in `macros/`. Joystick and trigger curves are drawn as a plot with draggable points.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` is a `pip freeze` of the working environment (Python 3.13, `bleak` 3.1.0 and its Windows WinRT bindings). It's Windows-only because of the `winrt-*` packages.

The controller must be powered on and paired with the PC over Bluetooth.

### Set the controller's address

The scripts read the controller's BLE address from the `EVOFOX_ADDRESS` environment variable, or from a `.env` file in the project folder. `.env` is gitignored, so your address stays out of the repo.

```powershell
copy .env.example .env
# then edit .env:
# EVOFOX_ADDRESS=98:B6:ED:XX:XX:XX
```

You can also set it just for the current shell (`$env:EVOFOX_ADDRESS = "98:B6:ED:XX:XX:XX"` in PowerShell, `export EVOFOX_ADDRESS=...` in bash), or pass the address as the first argument to a script.

### Find the address

The controller shows up twice. The address you need is the BLE one advertised as **`EvoFox One X-XXXXXX`**, where the last six hex digits match the end of the address. It usually starts with `98:B6:ED:`. Don't use the classic Bluetooth device called "Xbox Wireless Controller" (address starts `98:B6:EA:`). That one is the gamepad input, not the config channel.

**Windows.** Run the probe with no arguments. It scans for 15 seconds and lists every BLE device it hears:

```powershell
.venv\Scripts\python.exe probe.py
```

Find the line with `name=EvoFox One X-XXXXXX` and copy its address. Device Manager and the Bluetooth settings page don't list this BLE address, so the scan is the easiest way to get it.

**Linux.** Use `bluetoothctl`:

```bash
bluetoothctl --timeout 15 scan le      # or: bluetoothctl scan on, then Ctrl+C
bluetoothctl devices | grep -i evofox
```

The output looks like `Device 98:B6:ED:XX:XX:XX EvoFox One X-XXXXXX`. The scripts have only been tested on Windows. On Linux, run `pip install bleak==3.1.0` instead of using `requirements.txt`, which contains Windows-only packages.

## Usage

```powershell
# Find the controller and list its BLE services (also inspects EVOFOX_ADDRESS if set)
.venv\Scripts\python.exe probe.py

# Save all settings to states/controller_state_<time>.json plus a .md report (read-only, changes nothing)
.venv\Scripts\python.exe read_state.py [BLE address]
```

## Files

| File | Purpose |
|---|---|
| `keylinker_proto.py` | Packet format, CRC-8 checksum and XOR scrambling |
| `read_state.py` | Read-only settings dump |
| `report.py` | Turns a dump into a readable report laid out like the app's screens |
| `probe.py` | BLE scan and service listing |
| `config.py` | Reads `EVOFOX_ADDRESS` from the environment or `.env` |
| `.env.example` | Template for `.env` (copy it and fill in your address) |
| `requirements.txt` | Pinned Python dependencies (`pip freeze`) |
| `states/` | Saved settings snapshots (`.json`) and reports (`.md`). Not in git, because they contain the address |
| `keylinker/` | APK and decompiled sources (not in git) |

## Status

- [x] Protocol reimplemented and verified against the controller
- [x] Read-only dump of all settings pages
- [x] Readable report (`report.py`) matching the app's Change Key / Joystick / Trigger / Motor / Turbo / Other screens
- [x] Found the cause of the R2/L2 swap: a Change Key remap (L2→R2, R2→L2). The trigger "Exchange" flag is also set.
- [x] Turbo is currently off on all buttons
- [ ] Write command to turn off trigger Exchange
- [ ] Decode the turbo settings and turn turbo off

See `CLAUDE.md` for the protocol details.

## License

MIT. See `LICENSE`. Not affiliated with EvoFox or the KeyLinker app's developers.
