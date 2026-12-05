"""KeyLinker for PC: a small Tkinter app with the KeyLinker phone app's settings screens
(Change Key, Joystick, Trigger, Motor, Turbo, Macro, Other) plus Factory reset.

Connecting reads every page and saves a backup to states/app_backup_<time>.json.
Every Apply shows the exact packets and sends nothing until you confirm, then
re-reads the page to check that the controller took the change.

Usage: .venv\\Scripts\\python.exe keylinker_app.py
"""
from __future__ import annotations

import asyncio
import json
import math
import queue
import threading
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk

import gamepad
import keylinker_proto as kl
import kl_settings as ks
from config import env_address
from kl_device import Device, save_backup, scan

PAD = {"padx": 6, "pady": 3}


class AsyncRunner:
    """Runs bleak on its own asyncio loop in a worker thread (keeps WinRT out of Tk's STA thread)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)


def spin(parent, lo, hi, var, width=5, inc=1):
    return ttk.Spinbox(parent, from_=lo, to=hi, increment=inc, textvariable=var, width=width)


def ival(var: tk.Variable, lo: int, hi: int, what: str) -> int:
    try:
        v = int(float(var.get()))
    except (ValueError, tk.TclError):
        raise ValueError(f"{what}: not a number")
    if not lo <= v <= hi:
        raise ValueError(f"{what}: must be {lo}..{hi}")
    return v


class Tab(ttk.Frame):
    title = ""

    def __init__(self, app: "App") -> None:
        super().__init__(app.notebook)
        self.app = app
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True, padx=10, pady=8)
        bar = ttk.Frame(self)
        bar.pack(fill="x", side="bottom", padx=10, pady=6)
        ttk.Button(bar, text="Revoke (reload)", command=app.reload).pack(side="left")
        ttk.Button(bar, text="Apply", command=self.apply).pack(side="right")

    def load(self, state: dict) -> None: ...

    def packets(self) -> list[bytes]:
        raise NotImplementedError

    def apply(self) -> None:
        if not self.app.state:
            messagebox.showinfo("Not connected", "Connect first.")
            return
        try:
            pks = self.packets()
        except ValueError as e:
            messagebox.showerror("Invalid value", str(e))
            return
        self.app.confirm_and_send(self.title, pks)


class LiveTab(Tab):
    """A tab with stick/trigger frames and a live gamepad view."""
    note = ""

    def __init__(self, app):
        super().__init__(app)
        self.applied: list[Shape | None] = [None, None]
        bar = PadBar(self, app)
        bar.pack(fill="x", padx=10, pady=(8, 0), before=self.body)
        ttk.Label(self, text=self.note, foreground="gray", wraplength=980, justify="left").pack(
            fill="x", padx=10, before=self.body)
        app.pad.bars.append(bar)


class ChangeKeyTab(Tab):
    title = "Change Key"

    def load(self, s):
        for w in self.body.winfo_children():
            w.destroy()
        page = s["pages"]["change_key_page"]
        if not page:
            ttk.Label(self.body, text="(no data)").pack()
            return
        self.base = ks.run_lists(page)[0]
        targets = ks.parse_change_key(self.base, s["key_mapping"]["items"], s["key_mapping"]["count"])
        choices = [ks.key_name(k) for k in self.base] + [ks.key_name(ks.EMPTY_KEY)]
        self.vars = []
        for i, (b, t) in enumerate(zip(self.base, targets)):
            r, c = divmod(i, 2)
            ttk.Label(self.body, text=f"{ks.key_name(b)}  →", width=10, anchor="e").grid(row=r, column=c * 2, **PAD)
            v = tk.StringVar(value=ks.key_name(t))
            ttk.Combobox(self.body, textvariable=v, values=choices, state="readonly", width=10).grid(
                row=r, column=c * 2 + 1, **PAD)
            self.vars.append(v)
        ttk.Button(self.body, text="All default", command=self.defaults).grid(
            row=len(self.base) // 2 + 1, column=0, columnspan=4, pady=10)
        ttk.Label(self.body, text="(empty) disables the button.", foreground="gray").grid(
            row=len(self.base) // 2 + 2, column=0, columnspan=4)

    def defaults(self):
        for v, b in zip(self.vars, self.base):
            v.set(ks.key_name(b))

    def packets(self):
        targets = [ks.key_code(v.get()) for v in self.vars]
        return ks.change_key_packets(self.base, targets, self.app.device.hdr)


class CurveCanvas(tk.Canvas):
    """Plot of a 2-point sensitivity curve: (0,0) → P1 → P2 → (255,255), input on x, output on y.
    The two points can be dragged; they stay in step with the four x1 y1 x2 y2 variables."""
    SIZE, M = 200, 14  # plot size and margin in pixels

    def __init__(self, parent, vars_):
        full = self.SIZE + 2 * self.M
        super().__init__(parent, width=full, height=full, bg="#1e2430", highlightthickness=0)
        self.vars = vars_
        self.drag: int | None = None
        self.marker: tuple[float, float] | None = None  # live input on the curve, 0..255 each
        for v in vars_:
            v.trace_add("write", lambda *_: self.redraw())
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<B1-Motion>", self.motion)
        self.bind("<ButtonRelease-1>", lambda _e: setattr(self, "drag", None))
        self.redraw()

    def to_px(self, x, y):
        s = self.SIZE / 255
        return self.M + x * s, self.M + self.SIZE - y * s

    def from_px(self, px, py):
        s = 255 / self.SIZE
        clamp = lambda v: max(0, min(255, round(v)))
        return clamp((px - self.M) * s), clamp((self.M + self.SIZE - py) * s)

    def points(self):
        try:
            v = [max(0, min(255, int(float(x.get())))) for x in self.vars]
        except (ValueError, tk.TclError):
            return None
        return [(v[0], v[1]), (v[2], v[3])]

    def redraw(self):
        self.delete("all")
        m, s = self.M, self.SIZE
        for i in range(9):  # grid
            p = m + i * s / 8
            self.create_line(p, m, p, m + s, fill="#2f3848")
            self.create_line(m, p, m + s, p, fill="#2f3848")
        self.create_rectangle(m, m, m + s, m + s, outline="#4a5568")
        self.create_line(*self.to_px(0, 0), *self.to_px(255, 255), fill="#4a5568", dash=(3, 3))
        self.create_text(m + s / 2, m + s + 8, text="input →", fill="#8a94a6", font=("Segoe UI", 7))
        self.create_text(m - 7, m + s / 2, text="out", fill="#8a94a6", font=("Segoe UI", 7), angle=90)
        pts = self.points()
        if not pts:
            return
        line = [self.to_px(0, 0), self.to_px(*pts[0]), self.to_px(*pts[1]), self.to_px(255, 255)]
        self.create_line(*[c for p in line for c in p], fill="#19c2b0", width=2)
        for i, p in enumerate(pts):
            x, y = self.to_px(*p)
            r = 6 if self.drag != i else 8
            self.create_oval(x - r, y - r, x + r, y + r, fill="white", outline="#19c2b0", width=2)
            self.create_oval(x - 2, y - 2, x + 2, y + 2, fill="#19c2b0", outline="")
        self.draw_marker()

    def set_marker(self, pt: tuple[float, float] | None) -> None:
        if pt != self.marker:
            self.marker = pt
            self.draw_marker()

    def draw_marker(self):
        self.delete("marker")
        if self.marker is None:
            return
        x, y = self.to_px(*self.marker)
        x0, y0 = self.to_px(0, 0)
        kw = {"fill": LIVE_NEW, "dash": (2, 2), "tags": "marker"}
        self.create_line(x, y0, x, y, **kw)
        self.create_line(x0, y, x, y, **kw)
        self.create_oval(x - 4, y - 4, x + 4, y + 4, fill=LIVE_NEW, outline="", tags="marker")

    def press(self, e):
        pts = self.points()
        if not pts:
            return
        d = [((e.x - self.to_px(*p)[0]) ** 2 + (e.y - self.to_px(*p)[1]) ** 2, i) for i, p in enumerate(pts)]
        dist, i = min(d)
        self.drag = i if dist <= 15 ** 2 else None
        self.redraw()

    def motion(self, e):
        if self.drag is None:
            return
        x, y = self.from_px(e.x, e.y)
        pts = self.points()
        if self.drag == 0:  # keep P1 left of P2 so the curve stays a function of the input
            x = min(x, pts[1][0])
        else:
            x = max(x, pts[0][0])
        self.vars[self.drag * 2].set(x)
        self.vars[self.drag * 2 + 1].set(y)


# --- live gamepad view ---------------------------------------------------------------------
# Three sources: the controller's own reports over BLE (exact raw position plus the controller's
# processed value, while "BLE input" is on), XInput (what Windows receives), and the settings on
# screen. Without BLE the raw position is estimated by inverting the applied settings.
LIVE_BG, LIVE_GRID, LIVE_TEXT = "#1e2430", "#2f3848", "#8a94a6"
LIVE_OUT, LIVE_RAW, LIVE_NEW, LIVE_DEAD, LIVE_CTRL = "#19c2b0", "#c8d0dc", "#f5a524", "#5a2a33", "#a78bfa"
Shape = tuple[float, float, list[int]]  # deadzone 0..1, outer range 0..1, curve x1 y1 x2 y2


@dataclass
class Live:
    """One stick or trigger as magnitudes 0..1."""
    raw: float          # physical position: measured over BLE, or estimated
    how: str            # "ble" measured; "=" estimate; "<=" inside the deadzone; ">=" at full output
    ctrl: float | None  # controller's processed value (BLE)
    win: float | None   # what Windows gets (XInput)
    new: float | None   # settings on screen run on raw: what Apply would give
    marker: tuple[float, float] | None  # where raw lands on the curve on screen


def live_calc(win: float | None, ctrl: float | None, raw: float | None,
              applied: Shape | None, ui: Shape | None) -> Live | None:
    base = applied or ui
    if raw is not None:
        how = "ble"
    else:
        out = ctrl if ctrl is not None else win
        if out is None:
            return None
        raw, how = ks.unshape(out, *base) if base else (out, "=")
    new = ks.shape(raw, *ui) if ui and (how == "ble" or ui != applied) else None
    marker = None
    if ui:
        lo, hi, c = ui
        t = max(0.0, min(1.0, (raw - lo) / (hi - lo))) * 255
        marker = (t, ks.curve_y(c, t))
    return Live(raw, how, ctrl, win, new, marker)


def fmt_pct(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:.0f}%"


def fmt_raw(lv: Live) -> str:
    return {"ble": "", "<=": "≤", ">=": "≥"}.get(lv.how, "≈") + f"{lv.raw * 100:.0f}%"


class LiveStick(tk.Canvas):
    """Stick position: hollow ring = physical stick (BLE, or estimated), violet = controller output
    (BLE), teal = what Windows gets, orange = what the settings on screen would send.
    Red disc = deadzone, dashed ring = outer range."""
    W, H = 170, 228

    def __init__(self, parent):
        super().__init__(parent, width=self.W, height=self.H, bg=LIVE_BG, highlightthickness=0)
        self.cx, self.cy, self.r = self.W / 2, 14 + 71, 71

    def dot(self, xy, rad, **kw):
        px, py = self.cx + xy[0] * self.r, self.cy - xy[1] * self.r
        self.create_oval(px - rad, py - rad, px + rad, py + rad, **kw)

    def show(self, win_xy, raw_xy, ctrl_xy, lv: Live | None, zone: Shape | None):
        self.delete("all")
        cx, cy, r = self.cx, self.cy, self.r
        self.create_text(cx, 7, text="live stick", fill=LIVE_TEXT, font=("Segoe UI", 7))
        self.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#4a5568")
        if zone:
            lo, hi, _ = zone
            in_dead = lv is not None and lv.raw <= lo and lv.how in ("ble", "<=")
            self.create_oval(cx - lo * r, cy - lo * r, cx + lo * r, cy + lo * r,
                             fill="#8a3442" if in_dead else LIVE_DEAD, outline="")
            self.create_oval(cx - hi * r, cy - hi * r, cx + hi * r, cy + hi * r, outline="#6b7a90", dash=(3, 3))
        self.create_line(cx - r, cy, cx + r, cy, fill=LIVE_GRID)
        self.create_line(cx, cy - r, cx, cy + r, fill=LIVE_GRID)
        ty = cy + r + 14
        if lv is None:
            self.create_text(cx, ty + 14, text="no input", fill=LIVE_TEXT, font=("Segoe UI", 8))
            return
        # direction for the magnitudes: the measured stick if there is one, else what we received
        d = raw_xy or ctrl_xy or win_xy or (0.0, 0.0)
        m = math.hypot(*d)
        u = (d[0] / m, d[1] / m) if m > 1e-3 else None
        if raw_xy:
            self.dot(raw_xy, 6, outline=LIVE_RAW, width=2)
        elif u and lv.how != "<=":
            self.dot((u[0] * lv.raw, u[1] * lv.raw), 6, outline=LIVE_RAW, width=2, dash=(2, 2))
        if lv.new is not None and u:
            self.dot((u[0] * lv.new, u[1] * lv.new), 4, fill=LIVE_NEW, outline="")
        if ctrl_xy:
            self.dot(ctrl_xy, 4, fill=LIVE_CTRL, outline="")
        if win_xy:
            self.dot(win_xy, 3, fill=LIVE_OUT, outline="")
        f = ("Consolas", 8)
        src = "BLE" if lv.how == "ble" else "est."
        self.create_text(cx, ty, text=f"raw {fmt_raw(lv)} ({src})", fill=LIVE_RAW, font=f)
        self.create_text(cx - 4, ty + 13, text=f"ctrl {fmt_pct(lv.ctrl)}", fill=LIVE_CTRL, font=f, anchor="e")
        self.create_text(cx + 4, ty + 13, text=f"win {fmt_pct(lv.win)}", fill=LIVE_OUT, font=f, anchor="w")
        if lv.new is not None:
            self.create_text(cx, ty + 26, text=f"edits {fmt_pct(lv.new)}", fill=LIVE_NEW, font=f)


class LiveTrigger(tk.Canvas):
    """Bars: physical pull (BLE, or estimated) with start/end marks, the controller's output (BLE),
    what Windows gets (XInput), and what the settings on screen would send."""
    W, H = 170, 228

    def __init__(self, parent):
        super().__init__(parent, width=self.W, height=self.H, bg=LIVE_BG, highlightthickness=0)

    def show(self, lv: Live | None, zone: Shape | None):
        self.delete("all")
        top, bot = 22, self.H - 34
        h = bot - top
        self.create_text(self.W / 2, 7, text="live trigger", fill=LIVE_TEXT, font=("Segoe UI", 7))
        bars = [("raw", LIVE_RAW, lv.raw if lv else None), ("ctrl", LIVE_CTRL, lv.ctrl if lv else None),
                ("win", LIVE_OUT, lv.win if lv else None), ("edits", LIVE_NEW, lv.new if lv else None)]
        for i, (name, color, v) in enumerate(bars):
            x0 = 32 + i * 35
            x1 = x0 + 22
            self.create_rectangle(x0, top, x1, bot, outline="#4a5568")
            if i == 0 and zone:
                lo, hi, _ = zone
                self.create_rectangle(x0 + 1, bot - lo * h, x1 - 1, bot - 1, fill=LIVE_DEAD, outline="")
                for frac, lab in ((lo, "start"), (hi, "end")):
                    y = bot - frac * h
                    self.create_line(x0 - 3, y, x1 + 3, y, fill="#6b7a90", dash=(3, 3))
                    self.create_text(x0 - 5, y, text=lab, anchor="e", fill=LIVE_TEXT, font=("Segoe UI", 6))
            if v is not None:
                fill = color if i or lv.how == "ble" else "#7d8594"  # estimated raw drawn dimmer
                self.create_rectangle(x0 + 1, bot - v * h, x1 - 1, bot - 1, fill=fill, outline="")
            label = fmt_raw(lv) if i == 0 and lv else fmt_pct(v)
            self.create_text((x0 + x1) / 2, bot + 10, text=name, fill=LIVE_TEXT, font=("Segoe UI", 7))
            self.create_text((x0 + x1) / 2, bot + 23, text=label, fill=color, font=("Consolas", 8))
        if lv is None:
            self.create_text(self.W / 2, top + h / 2, text="no input", fill=LIVE_TEXT, font=("Segoe UI", 8))


class PadBar(ttk.Frame):
    """Input sources, shown at the top of the Joystick and Trigger tabs."""

    def __init__(self, parent, app: "App"):
        super().__init__(parent)
        poller = app.pad
        ttk.Checkbutton(self, text="BLE input (exact raw)", variable=app.ble_var,
                        command=app.toggle_stream).pack(side="left")
        ttk.Label(self, text="heartbeat").pack(side="left", padx=(8, 2))
        hb = ttk.Combobox(self, textvariable=app.hb_var, values=list(ks.HEARTBEATS), state="readonly", width=24)
        hb.pack(side="left")
        hb.bind("<<ComboboxSelected>>", lambda _e: app.set_heartbeat())
        ttk.Separator(self, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(self, text="Windows gamepad").pack(side="left")
        self.box = ttk.Combobox(self, textvariable=poller.choice, state="readonly", width=9)
        self.box.pack(side="left", padx=4)
        ttk.Button(self, text="Buzz", width=6, command=poller.buzz).pack(side="left", padx=2)
        self.msg = ttk.Label(self, text="", wraplength=560, justify="left")
        self.msg.pack(side="left", padx=8)

    def refresh(self, slots: list[int], cur: int | None):
        self.box.configure(values=[f"Slot {i + 1}" for i in slots])
        if not gamepad.available:
            text, color = "XInput is not available on this PC.", "gray"
        elif not slots:
            text, color = "No Windows gamepad found (pair the EvoFox; it shows up as Xbox Wireless Controller).", "gray"
        elif len(slots) > 1:
            text, color = (f"⚠ Detected multiple gamepads. Using slot {cur + 1}, which may not be the EvoFox: "
                           "press Buzz to check, or connect only the EvoFox while tuning."), "#c0392b"
        else:
            text, color = f"Reading slot {cur + 1}.", "gray"
        self.msg.configure(text=text, foreground=color)


class PadPoller:
    """Polls XInput (and picks up the latest BLE reports) while the Joystick or Trigger tab is showing."""
    TICK_MS, SCAN_EVERY = 30, 33  # ~33 fps; look for pads coming and going about once a second

    def __init__(self, app: "App"):
        self.app = app
        self.choice = tk.StringVar()
        self.slots: list[int] = []
        self.bars: list[PadBar] = []
        self.n = 0
        app.root.after(self.TICK_MS, self.tick)

    def slot(self) -> int | None:
        v = self.choice.get()
        return int(v.split()[-1]) - 1 if v else None

    def scan(self):
        slots = gamepad.connected()
        if slots != self.slots or self.slot() not in slots:
            self.slots = slots
            if self.slot() not in slots:
                self.choice.set(f"Slot {slots[0] + 1}" if slots else "")
        for b in self.bars:
            b.refresh(self.slots, self.slot())

    def tick(self):
        try:
            tab = self.app.root.nametowidget(self.app.notebook.select())
        except (KeyError, tk.TclError):
            tab = None
        if hasattr(tab, "on_pad"):
            if self.n % self.SCAN_EVERY == 0:
                self.scan()
            self.n += 1
            s = self.slot()
            dev = self.app.device
            streaming = bool(dev and dev.connected and dev.streaming)
            if self.app.ble_var.get() and not (dev and dev.connected):
                self.app.ble_var.set(False)  # the connection dropped
            ble = dict(dev.live) if streaming else None
            tab.on_pad(gamepad.read(s) if s is not None else None, ble)
        else:
            self.n = 0  # rescan straight away when one of the live tabs is opened
        self.app.root.after(self.TICK_MS, self.tick)

    def buzz(self):
        s = self.slot()
        if s is None:
            return
        gamepad.rumble(s, 0.6)
        self.app.root.after(400, lambda: gamepad.rumble(s, 0))


class StickFrame(ttk.LabelFrame):
    """Shared widgets for one stick or trigger: range, curve, live view."""

    def __init__(self, parent, title, lo_label, hi_label, maxval, live_cls=LiveStick):
        super().__init__(parent, text=title)
        self.lo, self.hi = tk.StringVar(), tk.StringVar()
        self.maxval = maxval
        ttk.Label(self, text=lo_label).grid(row=0, column=0, sticky="w", **PAD)
        spin(self, 0, maxval, self.lo).grid(row=0, column=1, **PAD)
        ttk.Label(self, text=hi_label).grid(row=1, column=0, sticky="w", **PAD)
        spin(self, 0, maxval, self.hi).grid(row=1, column=1, **PAD)
        self.curve = [tk.StringVar() for _ in range(4)]
        ttk.Label(self, text="Sensitivity curve (drag the points)").grid(
            row=10, column=0, columnspan=2, sticky="w", **PAD)
        self.curve_canvas = CurveCanvas(self, self.curve)
        self.curve_canvas.grid(row=11, column=0, columnspan=2, **PAD)
        self.live = live_cls(self)
        self.live.grid(row=10, column=2, rowspan=4, sticky="n", **PAD)
        cf = ttk.Frame(self)
        cf.grid(row=12, column=0, columnspan=2, sticky="w", **PAD)
        for i, v in enumerate(self.curve):
            ttk.Label(cf, text=("x1", "y1", "x2", "y2")[i]).pack(side="left")
            spin(cf, 0, 255, v, width=4).pack(side="left", padx=(1, 4))
        pf = ttk.Frame(self)
        pf.grid(row=13, column=0, columnspan=2, sticky="w", **PAD)
        ttk.Label(pf, text="Preset").pack(side="left")
        self.preset = tk.StringVar(value="Custom")
        box = ttk.Combobox(pf, textvariable=self.preset, values=list(ks.CURVE_PRESETS) + ["Custom"],
                           state="readonly", width=10)
        box.pack(side="left", padx=4)
        box.bind("<<ComboboxSelected>>", lambda _e: self.pick_preset())
        for v in self.curve:
            v.trace_add("write", lambda *_: self.preset.set(self.preset_name()))

    def pick_preset(self):
        c = ks.CURVE_PRESETS.get(self.preset.get())
        if c:
            self.set_curve(c)

    def preset_name(self) -> str:
        try:
            cur = [int(float(v.get())) for v in self.curve]
        except (ValueError, tk.TclError):
            return "Custom"
        for name, c in ks.CURVE_PRESETS.items():  # firmware may store y1 one lower (85,84 for 85,85)
            if all(abs(a - b) <= 1 for a, b in zip(cur, c)):
                return name
        return "Custom"

    def set_curve(self, c):
        for v, x in zip(self.curve, c):
            v.set(x)

    def get_curve(self, name):
        return [ival(v, 0, 255, f"{name} curve") for v in self.curve]

    def shape(self) -> Shape | None:
        """The settings on screen as fractions (both screens use 0..100), or None if not valid."""
        try:
            lo, hi = float(self.lo.get()) / 100, float(self.hi.get()) / 100
            c = [max(0, min(255, int(float(v.get())))) for v in self.curve]
        except (ValueError, tk.TclError):
            return None
        return (lo, hi, c) if 0 <= lo < hi <= 1 else None

    def show_live(self, lv: Live | None, zone: Shape | None, *xy):
        self.live.show(*xy, lv, zone)
        self.curve_canvas.set_marker(lv.marker if lv else None)


class JoystickTab(LiveTab):
    title = "Joystick"
    note = ("Live view: hollow ring = physical stick (exact with BLE input on, else estimated by undoing the "
            "applied settings), violet = controller output (BLE), teal = what Windows gets, orange = what the values "
            "on screen would send (worked out from the raw position; the firmware's exact math is unknown, so this "
            "assumes a round deadzone and straight lines between curve points). "
            "With Exchange on, the left Windows view shows the right stick.")

    def __init__(self, app):
        super().__init__(app)
        self.frames = []
        for i, name in enumerate(("Left rocker", "Right rocker")):
            f = StickFrame(self.body, name, "Deadzone (inner)", "Outer range", 100)
            f.grid(row=0, column=i * 2, sticky="n", padx=8)
            f.xr, f.yr = tk.BooleanVar(), tk.BooleanVar()
            ttk.Checkbutton(f, text="X Reverse", variable=f.xr).grid(row=2, column=0, sticky="w", **PAD)
            ttk.Checkbutton(f, text="Y Reverse", variable=f.yr).grid(row=3, column=0, sticky="w", **PAD)
            self.frames.append(f)
        self.exchange = tk.BooleanVar()
        ttk.Checkbutton(self.body, text="Exchange\n(swap sticks)", variable=self.exchange).grid(row=0, column=1, padx=8)

    def load(self, s):
        p = s["pages"]["sticks"]
        if not p:
            return
        sticks = ks.parse_sticks(p)
        for f, st in zip(self.frames, sticks):
            f.lo.set(st.inner), f.hi.set(st.outer), f.set_curve(st.curve)
            f.xr.set(st.x_reverse), f.yr.set(st.y_reverse)
        self.exchange.set(any(st.exchange for st in sticks))
        self.applied = [(st.inner / 100, st.outer / 100, list(st.curve)) for st in sticks]

    def on_pad(self, pad, ble):
        mag = lambda v: None if v is None else min(1.0, math.hypot(*v))
        for i, (f, ap) in enumerate(zip(self.frames, self.applied)):
            win = None if pad is None else ((pad.lx, pad.ly) if i == 0 else (pad.rx, pad.ry))
            rec = (ble or {}).get(0x12 + i)
            raw = ks.stick_xy(rec["raw"]) if rec else None
            ctrl = ks.stick_xy(rec["fw"]) if rec else None
            ui = f.shape()
            f.show_live(live_calc(mag(win), mag(ctrl), mag(raw), ap, ui), ui or ap, win, raw, ctrl)

    def packets(self):
        sticks = []
        for f, name in zip(self.frames, ("Left", "Right")):
            lo, hi = ival(f.lo, 0, 100, f"{name} deadzone"), ival(f.hi, 0, 100, f"{name} outer range")
            if lo >= hi:
                raise ValueError(f"{name}: deadzone must be below outer range")
            sticks.append(ks.Stick(lo, hi, f.get_curve(name), f.xr.get(), f.yr.get(), self.exchange.get()))
        return [kl.build_multi(ks.OP_JOYSTICK, ks.sticks_payload(sticks), 0, self.app.device.hdr)]


class TriggerTab(LiveTab):
    title = "Trigger"
    note = ("Live view: raw = physical pull (exact with BLE input on, else estimated), ctrl = controller output "
            "(BLE), win = what Windows gets, edits = what the values on screen would give for that raw pull "
            "(assumes straight lines between curve points). With Exchange on, pulling L2 moves the R2 win bar.")

    def __init__(self, app):
        super().__init__(app)
        self.frames = [StickFrame(self.body, n, "Start", "End", 100, LiveTrigger)
                       for n in ("Left trigger (L2)", "Right trigger (R2)")]
        for i, f in enumerate(self.frames):
            f.grid(row=0, column=i * 2, sticky="n", padx=8)
        self.exchange = tk.BooleanVar()
        ttk.Checkbutton(self.body, text="Exchange\n(swap L2/R2)", variable=self.exchange).grid(row=0, column=1, padx=8)
        ttk.Label(self.body, text="Values as the app shows them (raw / 2).", foreground="gray").grid(
            row=1, column=0, columnspan=3, pady=8)

    def load(self, s):
        p = s["pages"]["triggers"]
        if not p:
            return
        self.orig = ks.parse_triggers(p)
        for f, t in zip(self.frames, self.orig):
            f.lo.set((t.start + 1) // 2), f.hi.set((t.end + 1) // 2), f.set_curve(t.curve)
        self.exchange.set(any(t.exchange for t in self.orig))
        self.applied = [(t.start / 200, t.end / 200, list(t.curve)) for t in self.orig]

    def on_pad(self, pad, ble):
        for i, (f, ap) in enumerate(zip(self.frames, self.applied)):
            win = None if pad is None else (pad.lt, pad.rt)[i]
            rec = (ble or {}).get(7 + i)
            ui = f.shape()
            f.show_live(live_calc(win, rec["fw"] / 255 if rec else None, rec["raw"] / 255 if rec else None, ap, ui),
                        ui or ap)

    def packets(self):
        out = []
        for f, o, name in zip(self.frames, self.orig, ("Left", "Right")):
            lo, hi = ival(f.lo, 0, 100, f"{name} start"), ival(f.hi, 0, 100, f"{name} end")
            if lo >= hi:
                raise ValueError(f"{name}: start must be below end")
            # keep the exact raw value when the displayed value was not changed
            start = o.start if lo == (o.start + 1) // 2 else lo * 2
            end = o.end if hi == (o.end + 1) // 2 else hi * 2
            out.append(ks.Trigger(start, end, f.get_curve(name), self.exchange.get()))
        return [kl.build_multi(ks.OP_TRIGGER, ks.triggers_payload(out), 0, self.app.device.hdr)]


def pct(raw: int) -> int:
    return round(raw * 100 / 255)


class MotorTab(Tab):
    title = "Motor"

    def __init__(self, app):
        super().__init__(app)
        self.vars, self.labels = [], []
        for i, name in enumerate(("Left motor", "Right motor")):
            f = ttk.LabelFrame(self.body, text=f"Vibration intensity of {name.lower()}")
            f.pack(fill="x", pady=6)
            v = tk.IntVar()
            lab = ttk.Label(f, width=22)
            ttk.Button(f, text="−", width=3, command=lambda v=v: self.step(v, -1)).pack(side="left", **PAD)
            ttk.Scale(f, from_=0, to=100, variable=v, length=260,
                      command=lambda _x, v=v, lab=lab: self.show(v, lab)).pack(side="left", **PAD)
            ttk.Button(f, text="+", width=3, command=lambda v=v: self.step(v, 1)).pack(side="left", **PAD)
            lab.pack(side="left", **PAD)
            self.vars.append(v)
            self.labels.append(lab)
        ttk.Label(self.body, text="Apply here also writes the Other tab's shutdown time (same page).",
                  foreground="gray").pack(pady=6)

    def show(self, v, lab):
        v.set(round(float(v.get())))
        lab.config(text=f"{v.get()}%  (level {ks.motor_level(round(v.get() * 255 / 100))}/5)")

    def step(self, v, d):
        lvl = max(0, min(5, ks.motor_level(round(v.get() * 255 / 100)) + d))
        v.set(pct(ks.MOTOR_LEVELS[lvl]))
        self.show(v, self.labels[self.vars.index(v)])

    def load(self, s):
        p = s["pages"]["motor"]
        if not p:
            return
        m = ks.parse_motor(p)
        for v, lab, raw in zip(self.vars, self.labels, (m.left, m.right)):
            v.set(pct(raw))
            self.show(v, lab)

    def packets(self):
        return self.app.motor_packets()


class TurboTab(Tab):
    title = "Turbo"
    MODES = ["Off", "Manual", "Auto", "Manual + Auto"]

    def load(self, s):
        for w in self.body.winfo_children():
            w.destroy()
        page, p = s["pages"]["turbo_page"], s["pages"]["turbo"]
        if not page or not p:
            ttk.Label(self.body, text="(no data)").pack()
            return
        lists = ks.run_lists(page)
        self.manual_keys, self.auto_keys = lists[0], lists[1] if len(lists) > 1 else []
        self.turbo = ks.parse_turbo(p, len(self.manual_keys), len(self.auto_keys))
        self.keys = list(dict.fromkeys(self.manual_keys + self.auto_keys))
        self.vars = {}
        for i, k in enumerate(self.keys):
            m = k in self.manual_keys and self.turbo.manual[self.manual_keys.index(k)]
            a = k in self.auto_keys and self.turbo.auto[self.auto_keys.index(k)]
            r, c = divmod(i, 2)
            ttk.Label(self.body, text=ks.key_name(k), width=6, anchor="e").grid(row=r, column=c * 2, **PAD)
            v = tk.StringVar(value=self.MODES[m + 2 * a])
            ttk.Combobox(self.body, textvariable=v, values=self.MODES, state="readonly", width=14).grid(
                row=r, column=c * 2 + 1, **PAD)
            self.vars[k] = v
        row = len(self.keys) // 2 + 1
        ttk.Button(self.body, text="All off", command=lambda: [v.set("Off") for v in self.vars.values()]).grid(
            row=row, column=0, columnspan=4, pady=8)
        speeds = [ks.turbo_speed_label(ms // 10) for ms in ks.TURBO_MS]
        self.speed = tk.StringVar(value=ks.turbo_speed_label(self.turbo.speed))
        if self.speed.get() not in speeds:
            speeds.append(self.speed.get())
        ttk.Label(self.body, text="Speed").grid(row=row + 1, column=0, **PAD)
        ttk.Combobox(self.body, textvariable=self.speed, values=speeds, state="readonly", width=16).grid(
            row=row + 1, column=1, columnspan=2, sticky="w", **PAD)

    def packets(self):
        t = self.turbo
        label = self.speed.get()
        speed = next((ms // 10 for ms in ks.TURBO_MS if ks.turbo_speed_label(ms // 10) == label), t.speed)
        manual = [self.vars[k].get() in ("Manual", "Manual + Auto") for k in self.manual_keys]
        auto = [self.vars[k].get() in ("Auto", "Manual + Auto") for k in self.auto_keys]
        new = ks.Turbo(speed, t.pre, manual, auto, t.post)
        return [kl.build_multi(ks.OP_TURBO, ks.turbo_payload(new), 0, self.app.device.hdr)]


class MacroTab(Tab):
    title = "Macro"
    STICK_CHOICES = ["—"] + ks.STICK_DIRS

    def __init__(self, app):
        super().__init__(app)
        top = ttk.Frame(self.body)
        top.pack(fill="x")
        ttk.Label(top, text="Slot").pack(side="left")
        self.slot = tk.StringVar()
        self.slot_box = ttk.Combobox(top, textvariable=self.slot, state="readonly", width=5)
        self.slot_box.pack(side="left", padx=4)
        self.slot_box.bind("<<ComboboxSelected>>", lambda _e: self.switch_slot())
        self.shown: int | None = None
        for text, cmd in (("Add step", self.add_step), ("Remove last", self.remove_step),
                          ("Clear", self.clear), ("Mirror ⇄", self.mirror),
                          ("Load preset…", self.load_preset), ("Save preset…", self.save_preset)):
            ttk.Button(top, text=text, command=cmd).pack(side="left", padx=2)
        circ = ttk.Frame(self.body)
        circ.pack(fill="x", pady=4)
        self.circle = tk.BooleanVar()
        self.interval = tk.StringVar(value="500")
        ttk.Checkbutton(circ, text="Circle (repeat)", variable=self.circle).pack(side="left")
        ttk.Label(circ, text="interval ms").pack(side="left", padx=(10, 2))
        spin(circ, 5, 20475, self.interval, width=6, inc=5).pack(side="left")
        ttk.Label(circ, text="Step time 0 = firmware default (app shows 20 ms).", foreground="gray").pack(
            side="left", padx=10)
        # scrollable grid
        outer = ttk.Frame(self.body)
        outer.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(outer, highlightthickness=0, height=420)
        xs = ttk.Scrollbar(outer, orient="horizontal", command=self.canvas.xview)
        ys = ttk.Scrollbar(outer, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.macros: dict[int, ks.Macro] = {}
        self.keys: list[int] = []
        self.meta: dict = {}

    def load(self, s):
        page = s["pages"]["macro_page"]
        self.keys = ks.run_lists(page)[0] if page else []
        self.shown = None
        self.macros = {slot: ks.parse_macro(d, self.keys) if d else ks.Macro()
                       for slot, d in s["macros"].items()}
        names = [ks.MACRO_SLOTS[i] for i in self.macros]
        self.slot_box["values"] = names
        if self.slot.get() not in names:
            self.slot.set(names[0] if names else "")
        self.show_slot()

    def cur_slot(self) -> int | None:
        return ks.MACRO_SLOTS.index(self.slot.get()) if self.slot.get() else None

    def switch_slot(self):
        if self.shown is not None and self.shown in self.macros:
            try:
                self.collect(self.shown)  # keep unsaved edits of the slot we leave
            except ValueError:
                pass
        self.show_slot()

    def show_slot(self):
        slot = self.cur_slot()
        if slot is None:
            return
        self.shown = slot
        m = self.macros[slot]
        self.circle.set(m.interval_ms > 0)
        if m.interval_ms:
            self.interval.set(m.interval_ms)
        self.draw(m)

    def draw(self, m: ks.Macro):
        for w in self.grid_frame.winfo_children():
            w.destroy()
        self.cells = []  # per step: (ms var, {key: var})
        for r, k in enumerate(self.keys):
            ttk.Label(self.grid_frame, text=ks.key_name(k), width=10).grid(row=r + 1, column=0, sticky="w")
        for c, st in enumerate(m.steps):
            ms = tk.StringVar(value=st.ms)
            hf = ttk.Frame(self.grid_frame)
            hf.grid(row=0, column=c + 1, padx=2)
            ttk.Label(hf, text=f"Step {c + 1}").pack()
            spin(hf, 0, 327675, ms, width=6, inc=5).pack()
            vars_ = {}
            for r, k in enumerate(self.keys):
                if k in ks.STICK_KEYS:
                    v = tk.StringVar(value=ks.STICK_DIRS[st.sticks[k]] if k in st.sticks else "—")
                    ttk.Combobox(self.grid_frame, textvariable=v, values=self.STICK_CHOICES, state="readonly",
                                 width=9).grid(row=r + 1, column=c + 1, padx=2)
                else:
                    v = tk.BooleanVar(value=k in st.pressed)
                    ttk.Checkbutton(self.grid_frame, variable=v).grid(row=r + 1, column=c + 1)
                vars_[k] = v
            self.cells.append((ms, vars_))
        if not m.steps:
            ttk.Label(self.grid_frame, text="(empty: Add step to start)", foreground="gray").grid(
                row=1, column=1, padx=20)

    def collect(self, slot: int | None = None) -> ks.Macro:
        """Current widgets -> Macro (also stored back, so slot switches keep edits)."""
        steps = []
        for i, (ms, vars_) in enumerate(self.cells):
            st = ks.MacroStep(ms=ival(ms, 0, 327675, f"Step {i + 1} time"))
            for k, v in vars_.items():
                if k in ks.STICK_KEYS:
                    if v.get() != "—":
                        st.sticks[k] = ks.STICK_DIRS.index(v.get())
                elif v.get():
                    st.pressed.add(k)
            steps.append(st)
        iv = ival(self.interval, 5, 20475, "Circle interval") if self.circle.get() else 0
        slot = self.cur_slot() if slot is None else slot
        m = ks.Macro(iv, self.macros[slot].flag, steps)
        self.macros[slot] = m
        return m

    def edit(self, fn):
        if self.cur_slot() is None:
            return
        try:
            m = self.collect()
        except ValueError as e:
            messagebox.showerror("Invalid value", str(e))
            return
        fn(m)
        self.draw(m)

    def add_step(self):
        self.edit(lambda m: m.steps.append(ks.MacroStep()))

    def remove_step(self):
        self.edit(lambda m: m.steps and m.steps.pop())

    def clear(self):
        self.edit(lambda m: m.steps.clear())

    def mirror(self):
        """Swap left and right (fighting-game motions written for facing right, used facing left)."""
        swap_dir = {d: ks.STICK_DIRS[(8 - i) % 8] for i, d in enumerate(ks.STICK_DIRS)}
        swap_key = {0x0F: 0x10, 0x10: 0x0F}  # D-pad Right <-> Left

        def flip(m):
            for st in m.steps:
                st.sticks = {k: ks.STICK_DIRS.index(swap_dir[ks.STICK_DIRS[v]]) for k, v in st.sticks.items()}
                st.pressed = {swap_key.get(k, k) for k in st.pressed}
        self.edit(flip)

    def save_preset(self):
        if self.cur_slot() is None:
            return
        try:
            m = self.collect()
        except ValueError as e:
            messagebox.showerror("Invalid value", str(e))
            return
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("Macro preset", "*.json")],
                                            initialdir="macros")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({**self.meta, **ks.macro_to_json(m)}, f, indent=2)
            self.app.log(f"Saved macro preset {path}")

    def load_preset(self):
        slot = self.cur_slot()
        if slot is None:
            return
        path = filedialog.askopenfilename(filetypes=[("Macro preset", "*.json")], initialdir="macros")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            m = ks.macro_from_json(d)
        except (OSError, ValueError, KeyError) as e:
            messagebox.showerror("Preset", f"Could not load {path}:\n{e}")
            return
        self.macros[slot] = m
        self.meta = {k: d[k] for k in ("name", "game", "buttons", "notes") if k in d}
        self.show_slot()
        self.app.log(f"Loaded preset {path} into {self.slot.get()} (not written yet; press Apply)")
        if self.meta:
            info = [f"{k.capitalize()}: {self.meta[k]}" for k in ("game", "buttons", "notes") if k in self.meta]
            info.append(f"Loaded into {self.slot.get()}. Press Apply to write it.")
            messagebox.showinfo(self.meta.get("name", "Preset"), "\n\n".join(info))

    def packets(self):
        slot = self.cur_slot()
        if slot is None:
            raise ValueError("No macro slot")
        m = self.collect()
        if len(m.steps) > 511:
            raise ValueError("At most 511 steps")
        return ks.macro_packets(slot, m, self.keys, self.app.device.hdr)


class OtherTab(Tab):
    title = "Other"

    def __init__(self, app):
        super().__init__(app)
        f = ttk.LabelFrame(self.body, text="No operation shutdown time")
        f.pack(fill="x", pady=6)
        self.minutes = tk.StringVar(value="15")
        self.never = tk.BooleanVar()
        spin(f, 1, 120, self.minutes).pack(side="left", **PAD)
        ttk.Label(f, text="minutes").pack(side="left")
        ttk.Checkbutton(f, text="Never (∞)", variable=self.never).pack(side="left", padx=16)
        ttk.Label(self.body, text="Apply here also writes the Motor tab's vibration (same page).",
                  foreground="gray").pack(pady=4)
        c = ttk.LabelFrame(self.body, text="Sensor calibration")
        c.pack(fill="x", pady=12)
        ttk.Label(c, text="The indicator light flashes. Put the gamepad flat and press + on it;\n"
                          "calibration is done when the light stops flashing.").pack(side="left", **PAD)
        ttk.Button(c, text="Calibration", command=self.calibrate).pack(side="right", **PAD)

    def load(self, s):
        p = s["pages"]["motor"]
        if not p:
            return
        mins = ks.parse_motor(p).shutdown_minutes
        self.never.set(mins is None)
        if mins is not None:
            self.minutes.set(mins)

    def shutdown(self) -> int | None:
        return None if self.never.get() else ival(self.minutes, 1, 120, "Shutdown time")

    def packets(self):
        return self.app.motor_packets()

    def calibrate(self):
        if not self.app.state:
            messagebox.showinfo("Not connected", "Connect first.")
            return
        pk = kl.build(ks.OP_CALIBRATE, ks.CALIBRATE_PAYLOAD, self.app.device.seq.next())
        self.app.confirm_and_send("Sensor calibration", [pk], reread=False)


class App:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("KeyLinker for PC: EvoFox One X")
        self.root.geometry("1120x960")
        self.runner = AsyncRunner()
        self.ui_queue: queue.Queue = queue.Queue()
        self.device: Device | None = None
        self.state: dict | None = None
        self.busy = False

        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Label(top, text="BLE address").pack(side="left")
        self.address = tk.StringVar(value=env_address() or "")
        ttk.Entry(top, textvariable=self.address, width=20).pack(side="left", padx=4)
        ttk.Button(top, text="Scan", command=self.scan).pack(side="left", padx=2)
        self.connect_btn = ttk.Button(top, text="Connect", command=self.toggle_connect)
        self.connect_btn.pack(side="left", padx=2)
        ttk.Button(top, text="Reload all", command=self.reload).pack(side="left", padx=2)
        ttk.Button(top, text="Factory reset…", command=self.factory_reset).pack(side="right", padx=2)
        self.status = tk.StringVar(value="Not connected")
        ttk.Label(self.root, textvariable=self.status, anchor="w").pack(fill="x", padx=10)

        pane = ttk.PanedWindow(self.root, orient="vertical")
        pane.pack(fill="both", expand=True, padx=8, pady=4)
        self.notebook = ttk.Notebook(pane)
        self.pad = PadPoller(self)
        self.ble_var = tk.BooleanVar(value=False)
        self.hb_var = tk.StringVar(value=next(iter(ks.HEARTBEATS)))
        self.stream_confirmed = False
        self.tabs = [cls(self) for cls in (ChangeKeyTab, JoystickTab, TriggerTab, MotorTab, TurboTab, MacroTab, OtherTab)]
        for t in self.tabs:
            self.notebook.add(t, text=t.title)
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self.sync_stream())
        pane.add(self.notebook, weight=4)
        logf = ttk.Frame(pane)
        self.logbox = tk.Text(logf, height=9, font=("Consolas", 9), state="disabled", wrap="none")
        sb = ttk.Scrollbar(logf, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logbox.pack(fill="both", expand=True)
        pane.add(logf, weight=1)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(50, self.pump)

    # --- threading plumbing -------------------------------------------------------------
    def pump(self):
        while not self.ui_queue.empty():
            self.ui_queue.get_nowait()()
        self.root.after(50, self.pump)

    def log(self, text: str) -> None:
        def add():
            self.logbox.configure(state="normal")
            self.logbox.insert("end", text + "\n")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
        self.ui_queue.put(add)

    def run(self, coro, done=None, what="Working"):
        if self.busy:
            coro.close()
            messagebox.showinfo("Busy", "Wait for the current operation to finish.")
            return
        self.busy = True
        self.status.set(f"{what}…")
        fut = self.runner.submit(coro)

        def finished(f):
            def ui():
                self.busy = False
                try:
                    result = f.result()
                except Exception as e:  # show every BLE/protocol failure to the user
                    self.status.set(f"{what} failed")
                    self.log(f"ERROR: {type(e).__name__}: {e}")
                    messagebox.showerror(what, f"{type(e).__name__}: {e}")
                    return
                if done:
                    done(result)
            self.ui_queue.put(ui)
        fut.add_done_callback(finished)

    # --- actions ----------------------------------------------------------------------------
    def scan(self):
        def done(found):
            if not found:
                messagebox.showinfo("Scan", "No EvoFox controller found. Is it on and paired?")
                return
            self.address.set(found[0][0])
            self.status.set("Found: " + ", ".join(f"{n} ({a})" for a, n in found))
        self.run(scan(), done, "Scanning")

    def toggle_connect(self):
        if self.device and self.device.connected:
            self.run(self.device.disconnect(), lambda _r: self.set_disconnected(), "Disconnecting")
            return
        addr = self.address.get().strip()
        if not addr:
            messagebox.showinfo("Address", "Enter the controller's BLE address or press Scan.")
            return
        self.device = Device(addr, self.log)

        async def go():
            await self.device.connect()
            s = await self.device.read_all()
            return s, save_backup(s)

        def done(r):
            s, path = r
            self.log(f"Backup saved: {path}")
            self.connect_btn.config(text="Disconnect")
            self.show_state(s)
        self.run(go(), done, "Connecting and reading")

    def set_heartbeat(self):
        if self.device:
            self.device.heartbeat = self.hb_var.get()
            self.log(f"Heartbeat: {self.hb_var.get()}")

    def toggle_stream(self):
        want = self.ble_var.get()
        if not (self.device and self.device.connected):
            self.ble_var.set(False)
            messagebox.showinfo("Not connected", "Connect over BLE first.")
            return
        if self.busy:
            self.ble_var.set(not want)
            messagebox.showinfo("Busy", "Wait for the current operation to finish.")
            return
        self.device.heartbeat = self.hb_var.get()
        pk = self.device.stream_packet(want)
        if want and not self.stream_confirmed:
            if not messagebox.askokcancel("Start live input", (
                    f"Send this packet?\n\n{pk.hex(' ')}\n\n"
                    "Opcode 0x1B [02 df ab]: the KeyLinker app's Button Test screen sends it to get live "
                    "stick/trigger reports (opcode 0x1F). Then, like the app, a heartbeat (opcode 0x1D) every "
                    "750 ms, in the form picked next to the checkbox. The choices are the forms the app sends: "
                    + ", ".join(k for k in ks.HEARTBEATS if k != "None") + ". None of these changes a setting. "
                    "Unticking, leaving the Joystick/Trigger tabs or disconnecting sends 0x1C [02 df ab] to stop; "
                    "coming back to these tabs with the box ticked starts it again without asking.")):
                self.ble_var.set(False)
                return
            self.stream_confirmed = True
        self.start_stop_stream(want, pk)

    def on_live_tab(self) -> bool:
        try:
            return hasattr(self.root.nametowidget(self.notebook.select()), "on_pad")
        except (KeyError, tk.TclError):
            return False

    def start_stop_stream(self, on: bool, pk: bytes | None = None, why: str = ""):
        dev = self.device

        async def go():
            try:
                return await dev.stream(on, pk)
            except Exception:
                if on:
                    self.ui_queue.put(lambda: self.ble_var.set(False))  # don't keep retrying a failed start
                raise

        def done(_r):
            self.status.set(f"Connected to {dev.address}   live input {'on' if dev.streaming else 'off'}{why}")
        if why:
            self.log(f"Live input {'resumed' if on else 'paused'}{why}")
        self.run(go(), done, "Starting live input" if on else "Stopping live input")

    def sync_stream(self):
        """Stream only while the box is ticked and the Joystick or Trigger tab is showing, to save the
        controller's battery. Coming back restarts it without asking again (it was confirmed once)."""
        dev = self.device
        if not (dev and dev.connected):
            return
        want = self.ble_var.get() and self.on_live_tab()
        if want == dev.streaming:
            return
        if self.busy:
            self.root.after(300, self.sync_stream)  # try again when the current operation is done
            return
        self.start_stop_stream(want, why=" (back on the Joystick/Trigger tabs)" if want else " (left the Joystick/Trigger tabs)")

    def set_disconnected(self):
        self.ble_var.set(False)
        self.connect_btn.config(text="Connect")
        self.status.set("Not connected")

    def reload(self):
        if not self.device:
            messagebox.showinfo("Not connected", "Connect first.")
            return
        self.run(self.device.read_all(), self.show_state, "Reading")

    def show_state(self, s: dict):
        self.state = s
        info = ks.parse_device_info(s["pages"]["device_info"] or [])
        for t in self.tabs:
            t.load(s)
        self.status.set(f"Connected to {self.device.address}   firmware {info.get('firmware', '?')}  "
                        f"VID {info.get('vid', '?')} PID {info.get('pid', '?')}   (read {s['time']})")

    def motor_packets(self) -> list[bytes]:
        p = self.state["pages"]["motor"]
        if not p:
            raise ValueError("Motor page was not read")
        m = ks.parse_motor(p)
        mt, ot = self.tabs[3], self.tabs[6]
        for attr, v in zip(("left", "right"), mt.vars):
            if v.get() != pct(getattr(m, attr)):  # keep the exact raw byte when unchanged
                setattr(m, attr, round(v.get() * 255 / 100))
        mins = ot.shutdown()
        if mins != m.shutdown_minutes:
            m.set_shutdown_minutes(mins)
        return [kl.build_multi(ks.OP_MOTOR, ks.motor_payload(m), 0, self.device.hdr)]

    def confirm_and_send(self, what: str, packets: list[bytes], reread: bool = True, extra: str = "",
                         backup_tag: str | None = None) -> None:
        text = "\n".join(f"plain  {pk.hex(' ')}\non air {kl.encode(pk).hex(' ')}" for pk in packets)
        dlg = tk.Toplevel(self.root)
        dlg.title(f"Write {what}?")
        dlg.transient(self.root)
        dlg.grab_set()
        ttk.Label(dlg, text=f"{extra}These {len(packets)} packet(s) will be written to the controller:",
                  justify="left").pack(anchor="w", padx=10, pady=6)
        box = tk.Text(dlg, height=min(16, 2 * len(packets) + 1), width=78, font=("Consolas", 9))
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(padx=10)
        bar = ttk.Frame(dlg)
        bar.pack(fill="x", padx=10, pady=8)

        def send():
            dlg.destroy()
            self.log(f"Writing {what}:")

            async def go():
                acks = await self.device.send(packets)
                if not reread:
                    return acks, None
                await asyncio.sleep(0.5 if backup_tag is None else 2.0)
                s = await self.device.read_all()
                if backup_tag:
                    self.log(f"Backup after write: {save_backup(s, backup_tag)}")
                return acks, s

            def done(r):
                acks, s = r
                self.log(f"{what}: {len(acks)} ack(s).")
                if s is not None:
                    self.show_state(s)
                    self.log(f"{what}: re-read done; the screens now show what the controller reports.")
                self.status.set(f"{what} written.")
            self.run(go(), done, f"Writing {what}")

        ttk.Button(bar, text="Cancel", command=dlg.destroy).pack(side="right", padx=4)
        ttk.Button(bar, text="Write", command=send).pack(side="right", padx=4)

    def factory_reset(self):
        if not self.state:
            messagebox.showinfo("Not connected", "Connect first.")
            return
        if not messagebox.askyesno(
                "Factory reset", "Restore the controller to factory settings?\n\n"
                "All button mappings, sticks, triggers, motor, turbo and macros go back to defaults. "
                "A backup of the current settings is saved first.", icon="warning"):
            return

        async def backup():
            s = await self.device.read_all()
            return s, save_backup(s, "before_reset")

        def backed_up(r):
            s, path = r
            self.log(f"Backup before reset: {path}")
            self.show_state(s)
            pk = kl.build(ks.OP_FACTORY_RESET, ks.FACTORY_RESET_PAYLOAD, self.device.seq.next())
            self.confirm_and_send("Factory reset", [pk], backup_tag="after_reset",
                                  extra="Backup saved. The settings are re-read and saved again afterwards.\n")
        self.run(backup(), backed_up, "Backing up")

    def close(self):
        if self.device and self.device.connected:
            fut = self.runner.submit(self.device.disconnect())
            try:
                fut.result(timeout=5)
            except Exception:
                pass
        self.root.destroy()


if __name__ == "__main__":
    App().root.mainloop()
