"""Read-only XInput gamepad reader (Windows) for the live stick/trigger views.

Over Bluetooth the EvoFox shows up as an "Xbox Wireless Controller", so XInput
sees it. XInput has four player slots and cannot say which physical pad is in
which slot, so with more than one pad connected the caller has to pick (rumble()
helps find out which pad is which).

The values are what Windows receives, so the controller's own deadzone, range and
curve are already applied to them.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass

ERROR_SUCCESS = 0


class _GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class _STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", _GAMEPAD)]


class _VIBRATION(ctypes.Structure):
    _fields_ = [("wLeftMotorSpeed", wintypes.WORD), ("wRightMotorSpeed", wintypes.WORD)]


def _load():
    for name in ("XInput1_4.dll", "XInput1_3.dll", "XInput9_1_0.dll"):
        try:
            return ctypes.WinDLL(name)
        except OSError:
            continue
    return None


_dll = _load() if hasattr(ctypes, "WinDLL") else None
available = _dll is not None


@dataclass
class Pad:
    lx: float   # sticks -1..1, y up positive
    ly: float
    rx: float
    ry: float
    lt: float   # triggers 0..1
    rt: float
    buttons: int


def _axis(v: int) -> float:
    return max(-1.0, v / 32767)


def read(slot: int) -> Pad | None:
    """State of the pad in slot 0..3, or None if no pad is there."""
    if not _dll:
        return None
    st = _STATE()
    if _dll.XInputGetState(slot, ctypes.byref(st)) != ERROR_SUCCESS:
        return None
    g = st.Gamepad
    return Pad(_axis(g.sThumbLX), _axis(g.sThumbLY), _axis(g.sThumbRX), _axis(g.sThumbRY),
               g.bLeftTrigger / 255, g.bRightTrigger / 255, g.wButtons)


def connected() -> list[int]:
    """Slots that have a pad. Probing empty slots is slow-ish, so don't call this every frame."""
    return [i for i in range(4) if read(i) is not None]


def rumble(slot: int, strength: float) -> None:
    """Set both motors (0..1). Harmless: XInput vibration, not a settings write."""
    if _dll:
        v = int(max(0.0, min(1.0, strength)) * 65535)
        _dll.XInputSetState(slot, ctypes.byref(_VIBRATION(v, v)))
