# EvoFox One X: PC-side KeyLinker tool

Goal: fix an EvoFox One X controller (R2/L2 swapped; turbo on for all buttons after reset) from Windows over BLE. The official config app, KeyLinker (`com.pulsenet.inputset`), only runs on phones, so its protocol was reimplemented from the decompiled APK.

## Layout

- `keylinker_proto.py`: protocol (CRC-8, XOR scrambling, packet build, sequence counter). A round-trip self-test runs on import.
- `read_state.py`: read-only dump of all settings pages into `states/controller_state_<time>.json`.
- `report.py`: renders a dump as Markdown laid out like the app's screens (`states/controller_state_<time>.md`). `read_state.py` calls it automatically.
- `write_change_key.py`: writes the Change Key mapping (opcode 0x36). Dry run by default, `--send` writes. Currently it always writes "all default".
- `swap_macros.py <slot> <slot> [--send]`: swaps two macro slots (opcode 0x35). Dry run by default.
- `probe.py`: BLE scan plus GATT service listing.
- `macros/*.json` (gitignored): sample macro presets (SF6, Tekken 8, MK1, Elden Ring, dashes) with name/game/buttons/notes fields. Motions face right; the Macro tab's Mirror button flips them. Step timings are untested on hardware.
- `keylinker_app.py`: Tkinter GUI with every app screen (Change Key, Joystick, Trigger, Motor, Turbo, Macro with JSON presets, Other with calibration) plus Factory reset. BLE runs in a worker thread (`kl_device.py`), and encoding is in `kl_settings.py` (pure, round-trip tested against dumps). Connecting saves `states/app_backup_*.json`. Every Apply shows the packets and waits for a confirm, then re-reads.
- `gamepad.py`: read-only XInput reader (ctypes) for the Joystick/Trigger live views: the "win" value, what Windows receives. Raw positions come from the BLE input stream when it's on (below), else they're estimated by inverting the applied settings (`kl_settings.shape/unshape`: a guessed model with a radial deadzone and straight curve segments). The "edits" preview runs the on-screen settings through that model on the raw value. XInput can't tell which pad is the EvoFox, so with several pads the tab warns and offers Buzz (rumble).
- `config.py`: reads `EVOFOX_ADDRESS` from the environment or `.env`.
- `states/controller_state_*.json`/`.md`: settings backups and reports (the whole folder is gitignored because they contain the address). `states/controller_state_20261206_023248.json` is the first one, taken before any change.
- `keylinker/`: gitignored. `apk/` holds the XAPK and split APKs (v3.73), and `decompiled/` holds jadx 1.5.7 output.
- `x20ctl/`: gitignored local clone of github.com/AmjadAAYD/x20ctl (`git clone https://github.com/AmjadAAYD/x20ctl.git` to get it), a GPL tool for EasySMX pads that speaks the same KeyLinker protocol. See `docs/01-protocol.md` and `x20ctl/protocol.py`. Read only: don't run its code against this controller.
- `.venv/`: Python 3.13 with `bleak` 3.1.0. Run scripts as `.venv\Scripts\python.exe <script>`.

## Device

- BLE address is in `.env` as `EVOFOX_ADDRESS` (gitignored; never hard-code it), advertised as `EvoFox One X-<last 6 hex>`. It's reachable while paired to the PC, with no pairing mode needed. The app special-cases the `98:B6:ED:` prefix.
- Windows also lists the same controller as a classic-BT "Xbox Wireless Controller" at `98:B6:EA:…`. That's the gamepad side, not the config channel.
- Device info: VID `1039`, PID `2001`, firmware 0.01, model 2, protocol gen 2 (the app's "host" UI, `HostActivity`).

## Protocol (from `decompiled/sources/com/pulsenet/inputset/util/{e,b,b1}.java`)

- Service `d7f010e0-660d-46e9-96c3-19c4148bdab5`. Write to `…e1` (write with response) and get notifications on `…e2`.
- **Do not touch** service `0000ff12-…` (ff13/ff14/ff15). It's probably OTA/firmware.
- Plaintext packet: `[opcode, len=payload+5, seq, random, payload…, crc8]`. CRC-8 uses poly 0x79 with init 0, over all prior bytes (`e.k`).
- Scrambling: `e.h()` encodes and `e.g()` decodes, using fixed tables `KEY_G` (15 bytes) and `KEY_H` (40 bytes). Packets are at most 20 bytes.
- Seq (`e.K()`): counter n. Odd n gives `n%128` and even n gives `n%128+128`. The reply echoes seq at byte 2, and the reply payload is `decoded[4:-1]`.
- Opcodes ≥128 are reads. Opcodes 22–55 are writes/apply (`0x31`–`0x37` are the host settings writers `e.n0/o0/q0/p0/k0/l0/m0`). 29 is a periodic heartbeat (`b1.g`). 30 is sent on disconnect.

| Read | Opcode/payload | Screen (HostActivity menu flag) |
|---|---|---|
| device info | `0x91` | handshake (`b1.S0`) |
| change key | `0xB0 [0,3]` | `isHasChangeKey` |
| tooble/turbo | `0xB0 [0,4]` | `isHasTooble` |
| macro | `0xB0 [0,5]` | macro M1–MR |
| sticks | `0xB1 [0]` | `isHas3DRock` |
| triggers | `0xB2 [0]` | `isHasTrigger` |
| motor/other | `0xB3 [0]` | `isHasMotor` / `isHasOther` |
| lighting | `0xB7 [0]` | `isHasLighting` |
| macro slot | `0xB5 [packet, slot]` | macro M1–M6/ML/MR = slot 0–7 |

Page `0xB0 [0,7]` gets no reply on this controller.

## Findings

- **The L2/R2 Change Key remap was the user's own workaround** for the real swap. Resetting it (below) brought the swap back. The root cause is most likely the trigger **Exchange** bit (ON on both triggers; Trigger screen "Exchange" toggle).
- **Change Key mapping.** Base key list comes from `0xB0 [i,3]` (count-prefixed, run-length encoded: a value >128 continues the run). Current targets come from `0xB6 [i]` (multi-packet, count-prefixed; packet i+1 until complete). Per slot: `0` = unchanged, equal to source = empty key (2048), anything else = target key code (`z1.i.v`). Read on 2026-12-06: `00 00 00 00 00 00 08 07 00…`, so L2→R2 and R2→L2, everything else default. This matches the phone app's Change Key screen.
- Key codes come from the `ic_*_code_0xNN_<name>` icons: 01 A, 02 B, 03 X, 04 Y, 05 L1, 06 R1, 07 L2, 08 R2, 0b L3, 0c R3, 0d down, 0e up, 0f right, 10 left. This controller's base list is `1–8, 13–16, 11, 12, 0x5d, 0x5e`.
- **Turbo is currently OFF on all buttons.** The turbo key list (`0xB0 [0,4]`) is A, B, X, Y, L1, R1, L2, R2. State comes from `0xB4` (`z1.q.k`, `z1.i.u/t`): manual-turbo bits are LSB-first in bytes [3..5] and auto bits in [6..8] (of the payload minus its first byte). All are zero.
- The simplified screens (`CKSimplifiedActivity`, `w1.r0/t0/n0/p0`) define these gear bands. Joystick deadzone: 1–5 small, 6–10 medium, ≥11 large. Trigger start: 1–10 small, 11–20 medium, ≥21 large. Motor: 0, ≤51, ≤102, ≤153, ≤204, ≤255 → level 0–5. Shutdown is a little-endian u32 at motor payload [4..7] (×5/60000 = minutes): <10 small, ≤20 中, ≤30 large, else ∞.
- **Change Key write (done 2026-12-06).** `HostActivity.N9` → `b1.w1(base, targets)` → `e.k0(chunk, idx)`, opcode `0x36`. If nothing differs from base, it sends one packet with payload `[0]`. Otherwise it sends `[count, slot…]` in 15-byte chunks, slot coding as in the `0xB6` read. Multi-packet header (`kl.MultiHeader`): byte1 = `(d%8)<<5 | len`, where d counts down 7, 6…; byte2 = `(c%2)<<7 | idx<<3 | c%8`, where c counts up. The controller answered `19 08 81 … 02 df aa`, with opcode 0x19, not 0x36. The app matches replies by **seq (byte 2)**, not opcode (`b1.e1`). Afterwards `0xB6` returns count 0, so no remaps. The first read right after the write came back empty; a reconnect read worked.
- Advanced screens (user screenshots, 2026-12-06) confirm: triggers are shown as raw/2 (20/160 → 10..80), motor custom % = raw/255 (204 → 80%), turbo speed byte ×10 = period in ms, mapped by `z1.r.a` (8 → 80 ms → "12Hz"). Key codes 0x5d/0x5e are the −/+ buttons. Macro M4 has R3 in step 1, cycle on, 500 ms (macro contents not read by our tool yet).
- **Protocol mode.** page1 payload [8] bit 1 (`0x02`) sets the app's `j0.f2777j` (new protocol), so the app uses the `z1.k` handshake and CK* screens, not HostActivity, for writes. Reading **page6 `0xB0 [0,6]`** (the handshake's `b1.A(i,6)`) switches the firmware's macro replies from `[byte count, …]` to `[step count, …]`. It stays that way for the connection.
- **Macros.** Present slots come from page1 [5] (bitmask, bit i = slot i; `0xcc` = M3, M4, ML, MR). Read `0xB5 [packet, slot]`. In new mode the payload is `[steps, interval_lo, flag<<7 | steps_bit8<<6 | interval_hi, 5 bytes per step]`. interval ×5 ms; Circle ON means interval > 0. Step = 24-bit key mask (each byte LSB first, keys in the order of the `0xB0 [0,5]` list: 0x12/0x13 left/right stick take 4 bits each, ≥8 = idle, else direction 1–8 = up, up-right … up-left; every other key takes 1 bit), then u16 LE ×5 ms (0 here; the app shows 20 ms).
- **Macro write** (`z1.h.e` → `b1.B1` → `e.m0`, opcode `0x35`): the same payload as the new-mode read, in 15-byte chunks. Header byte1 = `slot<<5 | len` (`e.r`), byte2 = `e.D()` = `(c%2)<<7 | (idx&15)<<3 | idx>>4`. Empty = `[0,0,0]`. HostActivity.P9's form, byte 0 = `5*steps+2`, gets **acked but ignored** by this firmware. Write acks are always opcode `0x19`, payload `02 df aa`, matched by seq.
- Factory macros: M3 = L3, M4 = R3 (one step, Circle 500 ms); ML/MR are empty. **2026-12-06: swapped M3↔M4** at the user's request (the manual's L3/R3 assignment was reversed). Now M3 = R3 and M4 = L3. To undo: `swap_macros.py M3 M4 --send`.
- `report.py` renders a dump like the app's screens. It was verified against the user's phone screenshots (joystick small/small, triggers medium/medium, motors 4/5, turbo all off, shutdown 中).

- Trigger reply payload: `0e | 14 28 55 54 aa aa 04 | 14 28 55 54 aa aa 04`. The app indexes the payload including the leading `0e`. `[1],[2]`/`[8],[9]` are the ranges, `[3..6]`/`[10..13]` are the curves, and `[7]` bit 2 (`0x04`) drives `trigger_exchange_checkbox` (HostActivity `r0`, around line 2793). It's set on both triggers. The simplified UI doesn't show this flag, and it's unclear whether it swaps anything on top of the Change Key remap. Fix the Change Key remap first, then re-test.
- **Factory reset ("Restore factory").** App path: ⋮ menu → Restore factory (`l2.a0` `btn_restore_factory`) → confirm (`CKSimplifiedActivity.e.a`) → `b1.b1()` → `e.G()`, which sends opcode 22 (`0x16`) with payload `03 df a9 02` (plaintext `16 09 <seq> <rand> 03 df a9 02 <crc>`). The sibling `e.F()` sends the same thing with last byte `01`, purpose unknown. Don't send that. On success the controller notifies and the app shows "Restore factory success" (`BlueToothService.o`). The `confirm_factory` string is unused. Not yet tested, and the factory defaults themselves are unknown (the user's report says a reset left turbo on), so dump state before and after any reset.

- **All screen writers (traced 2026-12-06, CKAdvancedActivity.v1 → z1.h → b1 → e).** Joystick `0x31` (`z1.i.k`→`b1.D1`→`e.o0`), Trigger `0x32` (`z1.i.o`→`E1`→`q0`), Motor+Other `0x33` (`z1.i.g`→`C1`→`n0`), Turbo `0x34` (`b1.F1`→`y1`→`p0`), lighting `0x37` (`z1`→`l0`, not on this pad). Each payload has the same layout as its read reply, sent as one multi-header packet (index 0). Stick flag byte: bit0 X reverse, bit1 Y reverse, bit2 Exchange (`w1.u`). Trigger flag: only bit2. Turbo `[13, speed, 2 kept, manual×3, auto×3, 4 kept]`. Calibration button (`w1.p` → `b1.j1` → `e.d0`): opcode 29, payload `03 df ab 10`. Macro presets ("Macro Sequence") are downloaded from `gpcloud.smart-one.cn` and not bundled. Macro recording isn't traced. Curve = two points `x1 y1 x2 y2` (`TableView.h`, 0–255). The app's presets (`w1.u.D/E`, `w1.z`, the same for sticks and triggers) are Default 85,85,170,170 · Quick 35,35,136,204 · Slow 35,35,219,145 · Smooth 142,142,220,157 · Fine 67,67,72,106. The firmware reads back Default as 85,84,….

- **Live input stream (traced 2026-12-06; works on hardware with the heartbeat).** Without heartbeats (opcode 29 = `0x1D`, every 750 ms, `b1.g` → `e.c0(d0)`) no reports came. With the Button Test form `05 df ab 00 06 05` they came, but less smoothly than in the app, and XInput read 0 while streaming (the gamepad output seems paused). The GUI can pick other heartbeat forms the app sends (`ks.HEARTBEATS`); the Settings-screens form `05 df ab 00 02 0c` (HostActivity's d0 = 7) was smoothest and is the default, and records every report to `states/live_*.csv`. Trigger raw 81% vs ctrl 100% with end 85 doesn't fit the model; use the CSV to fit the real math. The app's Button Test screen (`ButtonTestActivity.onResume` → `b1.P()` → `e.g0()`) sends opcode 27 (`0x1B`) `02 df ab` to start, and `onPause` → `e.O()` sends opcode 28 (`0x1C`) `02 df ab` to stop. Reports arrive as opcode 31 (`0x1F`) notifications (`b1.l`). Records start at decoded[5] as `[state, key, …]`. Sticks `0x12`/`0x13` take 6 bytes in the new protocol: `corrX corrY origX origY` (names from `w1.u.K`; 0..255, 128 = centre, larger y = down). Triggers 7/8 take 4 bytes `a b`: ButtonTest draws a, the CK trigger screen draws b (a = processed, b = raw is inferred). Other keys take 2 bytes. A packet of 20+ bytes with decoded[6] == 92 is sensor data (`b1.m`). Unknown: whether reports carry only changed keys, and whether a heartbeat is needed. `kl_device.Device` routes 0x1F into `Device.live` and keeps it out of the reply queue. The GUI's "BLE input" checkbox sends start/stop after a confirm, and disconnecting sends stop. To save the controller's battery the stream also stops when you leave the Joystick/Trigger tabs and restarts when you return with the box still ticked (`App.sync_stream`).

## Rules

- Read and back up first (`read_state.py`), then show the exact bytes to the user before any write. Keep writes minimal.
- Next step: turn off trigger Exchange (`0xB2` byte [7] bit 2 on both triggers). In new-protocol mode, trace the CK* trigger apply path (`z1.h` → `b1` → `e.n0/o0/p0/q0`) first, then write only that bit. Alternatively the user can switch it off in the app. Turbo needs no change.
