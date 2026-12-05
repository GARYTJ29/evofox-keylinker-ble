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
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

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


class StickFrame(ttk.LabelFrame):
    """Shared widgets for one stick or trigger: range, curve."""

    def __init__(self, parent, title, lo_label, hi_label, maxval):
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
        CurveCanvas(self, self.curve).grid(row=11, column=0, columnspan=2, **PAD)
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


class JoystickTab(Tab):
    title = "Joystick"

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

    def packets(self):
        sticks = []
        for f, name in zip(self.frames, ("Left", "Right")):
            lo, hi = ival(f.lo, 0, 100, f"{name} deadzone"), ival(f.hi, 0, 100, f"{name} outer range")
            if lo >= hi:
                raise ValueError(f"{name}: deadzone must be below outer range")
            sticks.append(ks.Stick(lo, hi, f.get_curve(name), f.xr.get(), f.yr.get(), self.exchange.get()))
        return [kl.build_multi(ks.OP_JOYSTICK, ks.sticks_payload(sticks), 0, self.app.device.hdr)]


class TriggerTab(Tab):
    title = "Trigger"

    def __init__(self, app):
        super().__init__(app)
        self.frames = [StickFrame(self.body, n, "Start", "End", 100) for n in ("Left trigger (L2)", "Right trigger (R2)")]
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
        self.root.geometry("1040x940")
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
        self.tabs = [cls(self) for cls in (ChangeKeyTab, JoystickTab, TriggerTab, MotorTab, TurboTab, MacroTab, OtherTab)]
        for t in self.tabs:
            self.notebook.add(t, text=t.title)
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

    def set_disconnected(self):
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
