"""PvP Helper — dedicated OCR regions + click-through matchup overlay.

Intentionally separate from farm automation. Does not walk, throw, or flee.
"""

from __future__ import annotations

import ctypes
import random
import re
import threading
import tkinter as tk
from typing import Callable, Optional

import customtkinter as ctk

from pvp_speeds import lookup_speed
from pvp_types import _mult, format_matchup, format_your_matchup, lookup_types


def _set_clickthrough(window) -> None:
    """Make a Tk/CTk window ignore mouse (Windows)."""
    try:
        window.update_idletasks()
        hwnd = int(window.winfo_id())
        parent = ctypes.windll.user32.GetParent(hwnd)
        if parent:
            hwnd = int(parent)
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW,
        )
    except Exception as e:
        print(f"PvP overlay click-through failed: {e}")


def _looks_like_name_junk(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    if re.fullmatch(r"[-+]?\d*\.?\d+(e[-+]?\d+)?", t, flags=re.I):
        return True
    if re.fullmatch(r"\d+(\.\d+)?%?", t):
        return True
    letters = sum(1 for ch in t if ch.isalpha())
    if letters < 3:
        return True
    return False


def _clean_pvp_name(raw: str) -> str:
    cleaned = (raw or "").replace("♀", "").replace("♂", "").replace("|", "I")
    cleaned = re.sub(r"\bshiny\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\blv\.?\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\blevel\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\d+", " ", cleaned)
    kept = [ch for ch in cleaned if ch.isalpha() or ch in (" ", "-", "'", ".")]
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def _extract_wild_name(blob: str) -> str:
    if not blob:
        return ""
    m = re.search(
        r"\bwild\s+([A-Za-z][A-Za-z .']{1,28})",
        blob,
        flags=re.IGNORECASE,
    )
    if not m:
        return ""
    return _clean_pvp_name(m.group(1))


def best_attack_mult(attacker_types: tuple[str, ...], defender_types: tuple[str, ...]) -> float:
    """Best type-effectiveness if attacker uses one of its types as the move type."""
    if not attacker_types or not defender_types:
        return 1.0
    best = 0.0
    for atk in attacker_types:
        m = 1.0
        for d in defender_types:
            m *= _mult(atk, d)
        if m > best:
            best = m
    return best


def matchup_verdict(
    my_types: tuple[str, ...], their_types: tuple[str, ...]
) -> tuple[str, str]:
    """Return (FIGHT|NEUTRAL|SWAP, color_hex).

    FIGHT  — you hit them hard (x2+) and they don't hit you harder
    SWAP   — they hit you hard (x2+) and you don't hit them harder
    NEUTRAL — everything else
    """
    if not my_types or not their_types:
        return "—", "#94A3B8"
    you_to_them = best_attack_mult(my_types, their_types)
    them_to_you = best_attack_mult(their_types, my_types)

    if you_to_them >= 2.0 and them_to_you <= 1.0:
        return "FIGHT", "#22C55E"
    if them_to_you >= 2.0 and you_to_them <= 1.0:
        return "SWAP", "#EF4444"
    if you_to_them >= 2.0 and them_to_you >= 2.0:
        # Both sides threaten — lean SWAP if they hit harder, else NEUTRAL
        if them_to_you > you_to_them:
            return "SWAP", "#EF4444"
        if you_to_them > them_to_you:
            return "FIGHT", "#22C55E"
        return "NEUTRAL", "#F8FAFC"
    return "NEUTRAL", "#F8FAFC"


def speed_verdict(my_spe: int | None, their_spe: int | None) -> tuple[str, str]:
    """Return (Faster|Slower|TIE|—, color). Always from your mon's POV."""
    if my_spe is None or their_spe is None:
        return "—", "#94A3B8"
    if my_spe > their_spe:
        return "Faster", "#22C55E"
    if my_spe < their_spe:
        return "Slower", "#EF4444"
    return "TIE", "#F8FAFC"


class PvpOverlay:
    """Always-on-top: THEM | YOU | SPEED | MATCHUP. F2 triggers matrix gag."""

    def __init__(self, master):
        self.master = master
        self.win: Optional[ctk.CTkToplevel] = None
        self._frame: Optional[ctk.CTkFrame] = None
        self._title_label: Optional[ctk.CTkLabel] = None
        self._body_label: Optional[ctk.CTkLabel] = None
        self._you_body_label: Optional[ctk.CTkLabel] = None
        self._speed_label: Optional[ctk.CTkLabel] = None
        self._verdict_label: Optional[ctk.CTkLabel] = None
        self._dot: Optional[ctk.CTkLabel] = None
        self._text = "Waiting for opponent name…"
        self._you_text = "YOU: —\nWaiting for your Pokémon…"
        self._speed = "—"
        self._speed_color = "#94A3B8"
        self._verdict = "—"
        self._verdict_color = "#94A3B8"
        self._keep_job = None
        self._visible = False
        self._gag_running = False
        self._gag_job = None
        self._gag_canvas: Optional[tk.Canvas] = None
        self._gag_hide_after = False

    def show(self) -> None:
        self._visible = True
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self._place_top_center()
                    self.win.deiconify()
                    self._assert_front()
                    self.set_content(
                        self._text,
                        self._you_text,
                        self._speed,
                        self._speed_color,
                        self._verdict,
                        self._verdict_color,
                    )
                    self._schedule_keep_front()
                    return
            except Exception:
                self.win = None

        win = ctk.CTkToplevel(self.master)
        win.title("")
        try:
            win.overrideredirect(True)
        except Exception:
            pass
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.configure(fg_color="#0B1020")

        frame = ctk.CTkFrame(
            win,
            fg_color="#121A2E",
            corner_radius=12,
            border_width=2,
            border_color="#3B82F6",
        )
        frame.pack(fill="both", expand=True, padx=2, pady=2)
        self._frame = frame

        header = ctk.CTkFrame(frame, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(10, 2))
        self._dot = ctk.CTkLabel(
            header, text="●", text_color="#22C55E", font=ctk.CTkFont(size=16)
        )
        self._dot.pack(side="left", padx=(0, 8))
        self._title_label = ctk.CTkLabel(
            header,
            text="PVP HELPER ON",
            text_color="#22C55E",
            font=ctk.CTkFont(size=15, weight="bold"),
        )
        self._title_label.pack(side="left")

        body = ctk.CTkFrame(frame, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=10, pady=(2, 10))

        # Far-right panels first (MATCHUP then SPEED → SPEED left of MATCHUP).
        right = ctk.CTkFrame(
            body, fg_color="#0B1220", corner_radius=10,
            border_width=1, border_color="#334155", width=160,
        )
        right.pack(side="right", fill="y", padx=(4, 4))
        right.pack_propagate(False)

        speed_box = ctk.CTkFrame(
            body, fg_color="#0B1220", corner_radius=10,
            border_width=1, border_color="#334155", width=150,
        )
        speed_box.pack(side="right", fill="y", padx=(4, 0))
        speed_box.pack_propagate(False)

        ctk.CTkLabel(
            right,
            text="MATCHUP",
            text_color="#64748B",
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(pady=(16, 0))
        self._verdict_label = ctk.CTkLabel(
            right,
            text=self._verdict,
            text_color=self._verdict_color,
            font=ctk.CTkFont(size=28, weight="bold"),
        )
        self._verdict_label.pack(expand=True, pady=(4, 16))

        ctk.CTkLabel(
            speed_box,
            text="SPEED",
            text_color="#64748B",
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(pady=(16, 0))
        self._speed_label = ctk.CTkLabel(
            speed_box,
            text=self._speed,
            text_color=self._speed_color,
            font=ctk.CTkFont(size=26, weight="bold"),
        )
        self._speed_label.pack(expand=True, pady=(4, 16))

        # THEM (left) + YOU (middle) — same style panels.
        them = ctk.CTkFrame(body, fg_color="transparent")
        them.pack(side="left", fill="both", expand=True)
        ctk.CTkLabel(
            them,
            text="THEM",
            text_color="#64748B",
            font=ctk.CTkFont(size=11, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=(4, 8))
        self._body_label = ctk.CTkLabel(
            them,
            text=self._text,
            text_color="#E2E8F0",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
            justify="left",
            anchor="nw",
        )
        self._body_label.pack(fill="both", expand=True, padx=(4, 8))

        you = ctk.CTkFrame(body, fg_color="transparent")
        you.pack(side="left", fill="both", expand=True)
        ctk.CTkLabel(
            you,
            text="YOU",
            text_color="#64748B",
            font=ctk.CTkFont(size=11, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=(4, 8))
        self._you_body_label = ctk.CTkLabel(
            you,
            text=self._you_text,
            text_color="#93C5FD",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
            justify="left",
            anchor="nw",
        )
        self._you_body_label.pack(fill="both", expand=True, padx=(4, 8))

        self.win = win
        self._place_top_center()
        win.update_idletasks()
        self._assert_front()
        _set_clickthrough(win)
        self._schedule_keep_front()

    def _place_top_center(self) -> None:
        win = self.win
        if win is None:
            return
        try:
            sw = int(win.winfo_screenwidth())
            sh = int(win.winfo_screenheight())
        except Exception:
            sw, sh = 1280, 720
        width = min(1480, max(1100, sw - 40))
        height = 170
        x = max(10, (sw - width) // 2)
        y = max(8, min(28, sh // 80))
        try:
            win.geometry(f"{width}x{height}+{x}+{y}")
        except Exception:
            pass

    def _assert_front(self) -> None:
        win = self.win
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
            win.attributes("-topmost", True)
            win.lift()
            win.deiconify()
        except Exception:
            pass

    def _schedule_keep_front(self) -> None:
        if self._keep_job is not None:
            try:
                self.master.after_cancel(self._keep_job)
            except Exception:
                pass
            self._keep_job = None
        if not self._visible:
            return

        def _tick():
            self._keep_job = None
            if not self._visible:
                return
            self._assert_front()
            if self._dot is not None and not self._gag_running:
                try:
                    cur = str(self._dot.cget("text_color")).lower()
                    nxt = "#86EFAC" if cur == "#22c55e" else "#22C55E"
                    self._dot.configure(text_color=nxt)
                except Exception:
                    pass
            self._keep_job = self.master.after(800, _tick)

        self._keep_job = self.master.after(800, _tick)

    def set_content(
        self,
        body: str,
        you_body: str,
        speed: str,
        speed_color: str,
        verdict: str,
        verdict_color: str,
    ) -> None:
        if self._gag_running:
            # Cache latest OCR while gag plays; don't fight the canvas.
            self._text = (body or "—").strip()
            self._you_text = (you_body or "YOU: —").strip()
            self._speed = (speed or "—").strip()
            self._speed_color = speed_color or "#94A3B8"
            self._verdict = (verdict or "—").strip()
            self._verdict_color = verdict_color or "#94A3B8"
            return
        self._text = (body or "—").strip()
        self._you_text = (you_body or "YOU: —").strip()
        self._speed = (speed or "—").strip()
        self._speed_color = speed_color or "#94A3B8"
        self._verdict = (verdict or "—").strip()
        self._verdict_color = verdict_color or "#94A3B8"
        if self._body_label is not None:
            try:
                self._body_label.configure(text=self._text)
            except Exception:
                pass
        if self._you_body_label is not None:
            try:
                self._you_body_label.configure(text=self._you_text)
            except Exception:
                pass
        if self._speed_label is not None:
            try:
                self._speed_label.configure(
                    text=self._speed, text_color=self._speed_color
                )
            except Exception:
                pass
        if self._verdict_label is not None:
            try:
                self._verdict_label.configure(
                    text=self._verdict, text_color=self._verdict_color
                )
            except Exception:
                pass
        lines = max(
            1,
            self._text.count("\n") + 1,
            self._you_text.count("\n") + 1,
        )
        if self.win is not None:
            try:
                sw = int(self.win.winfo_screenwidth())
            except Exception:
                sw = 1280
            width = min(1480, max(1100, sw - 40))
            height = max(160, 70 + lines * 18)
            try:
                geo = self.win.geometry()
                parts = geo.split("+")
                xy = parts[1:] if len(parts) >= 3 else ["0", "12"]
                self.win.geometry(f"{width}x{height}+{xy[0]}+{xy[1]}")
            except Exception:
                self._place_top_center()

    def set_text(self, text: str) -> None:
        self.set_content(
            text,
            self._you_text,
            self._speed,
            self._speed_color,
            self._verdict,
            self._verdict_color,
        )

    def hide(self) -> None:
        self._visible = False
        self._stop_gag(clear_only=True)
        if self._keep_job is not None:
            try:
                self.master.after_cancel(self._keep_job)
            except Exception:
                pass
            self._keep_job = None
        win = self.win
        self.win = None
        self._frame = None
        self._title_label = None
        self._body_label = None
        self._you_body_label = None
        self._speed_label = None
        self._verdict_label = None
        self._dot = None
        if win is None:
            return
        try:
            if win.winfo_exists():
                win.destroy()
        except Exception:
            pass

    # ── F2 matrix easter egg ───────────────────────────────────────────

    def play_matrix_gag(self) -> None:
        """Matrix rain on the top overlay: Dayton… then reverse… Taylor…"""
        if self._gag_running:
            return
        was_visible = self._visible and self.win is not None
        self._gag_hide_after = not was_visible
        if not was_visible:
            self.show()
        win = self.win
        if win is None:
            return
        self._gag_running = True
        try:
            sw = int(win.winfo_screenwidth())
        except Exception:
            sw = 1280
        width = min(1480, max(1100, sw - 40))
        height = 220
        try:
            geo = win.geometry()
            parts = geo.split("+")
            xy = parts[1:] if len(parts) >= 3 else ["0", "12"]
            win.geometry(f"{width}x{height}+{xy[0]}+{xy[1]}")
        except Exception:
            pass

        canvas = tk.Canvas(
            win, bg="#050A12", highlightthickness=0, bd=0
        )
        canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._gag_canvas = canvas
        try:
            canvas.lift()
        except Exception:
            pass

        state = {
            "phase": "down1",  # down1 -> hold1 -> up1 -> down2 -> hold2 -> done
            "tick": 0,
            "hold_left": 0,
            "reveal": 0,
            "cols": [],
            "msg": "Dayton is gay",
            "w": width,
            "h": height,
        }
        gap = 22
        count = max(8, width // gap)
        pool = list("01ABCDEFGHIJKLMNOPQRSTUVWXYZ#$%&*+=<>")
        for i in range(count):
            if random.random() < 0.18:
                continue
            state["cols"].append(
                {
                    "x": i * gap + 8,
                    "y": random.uniform(-height, height * 0.2),
                    "speed": random.uniform(3.0, 6.5),
                    "trail": random.randint(5, 10),
                    "chars": [random.choice(pool) for _ in range(6)],
                }
            )

        def _draw_message(msg: str, reveal: int, color: str = "#86EFAC") -> None:
            shown = msg[: max(0, reveal)]
            if not shown:
                return
            canvas.create_text(
                width // 2,
                height // 2,
                text=shown,
                fill=color,
                font=("Consolas", 28, "bold"),
                anchor="center",
                tags="msg",
            )

        def _tick():
            self._gag_job = None
            if not self._gag_running or self._gag_canvas is None:
                return
            try:
                if not win.winfo_exists():
                    self._stop_gag(clear_only=True)
                    return
            except Exception:
                self._stop_gag(clear_only=True)
                return

            canvas = self._gag_canvas
            state["tick"] += 1
            phase = state["phase"]
            going_up = phase == "up1"
            holding = phase in ("hold1", "hold2")
            msg = state["msg"]
            canvas.delete("all")

            if phase in ("down1", "down2"):
                if state["tick"] % 3 == 0 and state["reveal"] < len(msg):
                    state["reveal"] += 1
                if state["reveal"] >= len(msg) and state["tick"] > len(msg) * 4:
                    state["phase"] = "hold1" if phase == "down1" else "hold2"
                    state["hold_left"] = 32
            elif holding:
                state["hold_left"] -= 1
                if state["hold_left"] <= 0:
                    if phase == "hold1":
                        state["phase"] = "up1"
                        state["reveal"] = len(msg)
                        state["tick"] = 0
                    else:
                        state["phase"] = "done"
            elif phase == "up1":
                if state["tick"] % 2 == 0 and state["reveal"] > 0:
                    state["reveal"] -= 1
                if state["tick"] > 45:
                    state["phase"] = "down2"
                    state["msg"] = "Taylor is Gay too"
                    state["reveal"] = 0
                    state["tick"] = 0
                    for col in state["cols"]:
                        col["y"] = random.uniform(-height, -20)
                        col["speed"] = random.uniform(3.0, 6.5)

            if state["phase"] == "done":
                self._finish_gag()
                return

            for col in state["cols"]:
                if not holding:
                    dy = -col["speed"] if going_up else col["speed"]
                    col["y"] += dy
                    if phase in ("down1", "down2") and state["reveal"] >= len(msg):
                        col["speed"] = max(0.35, col["speed"] * 0.985)

                    col["chars"].insert(0, random.choice(pool))
                    if len(col["chars"]) > col["trail"]:
                        col["chars"].pop()

                    if not going_up and col["y"] - col["trail"] * 14 > height + 30:
                        col["y"] = -random.randint(40, 180)
                        col["speed"] = random.uniform(3.0, 6.5)
                    if going_up and col["y"] + col["trail"] * 14 < -30:
                        col["y"] = height + random.randint(40, 160)
                        col["speed"] = random.uniform(3.0, 6.5)

                for i, ch in enumerate(col["chars"]):
                    yy = col["y"] - i * 14
                    if yy < -24 or yy > height + 24:
                        continue
                    if i == 0:
                        color = "#BBF7D0"
                    elif i < 3:
                        color = "#4ADE80"
                    else:
                        color = "#166534"
                    canvas.create_text(
                        col["x"], yy, text=ch, fill=color,
                        font=("Consolas", 12, "bold"), anchor="nw",
                    )

            _draw_message(msg, state["reveal"])
            self._gag_job = self.master.after(55, _tick)

        self._gag_job = self.master.after(40, _tick)

    def _finish_gag(self) -> None:
        hide_after = self._gag_hide_after
        self._stop_gag(clear_only=True)
        self._gag_running = False
        if hide_after:
            self.hide()
        else:
            # Restore normal content sizing
            self.set_content(
                self._text,
                self._you_text,
                self._speed,
                self._speed_color,
                self._verdict,
                self._verdict_color,
            )
            self._assert_front()
            _set_clickthrough(self.win)

    def _stop_gag(self, *, clear_only: bool = False) -> None:
        if self._gag_job is not None:
            try:
                self.master.after_cancel(self._gag_job)
            except Exception:
                pass
            self._gag_job = None
        if self._gag_canvas is not None:
            try:
                self._gag_canvas.destroy()
            except Exception:
                pass
            self._gag_canvas = None
        if not clear_only:
            self._gag_running = False


class PvpNameReader:
    """PvP-only name OCR for a dedicated region (not farm name_region)."""

    def __init__(
        self,
        vision,
        name_region,
        identify: Callable[[str], tuple[str, int]],
        *,
        use_wild_hud: bool = False,
        label: str = "name",
    ):
        self.vision = vision
        self.name_region = name_region
        self.identify = identify
        self.use_wild_hud = use_wild_hud
        self.label = label

    def _region_cls(self):
        return type(self.name_region)

    def _wide_hud(self):
        r = self.name_region
        Region = self._region_cls()
        return Region(
            max(0, int(r.x) - 80),
            max(0, int(r.y) - 40),
            int(r.w) + 200,
            int(r.h) + 80,
        )

    def _ocr_region(self, region, *, slim: bool = True) -> list[str]:
        texts: list[str] = []
        try:
            cands = self.vision.read_name_candidates(region, quick=False, slim=slim)
            texts.extend(cands or [])
        except Exception:
            pass
        try:
            blob = self.vision.read_text(region, use_det=True, retry=False)
            if blob:
                texts.append(blob)
        except Exception:
            pass
        seen = set()
        out = []
        for t in texts:
            key = (t or "").casefold().strip()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(t.strip())
        return out

    def read(self) -> tuple[str, str, int]:
        if not self.name_region.valid():
            return "", "", 0

        plate_texts = self._ocr_region(self.name_region, slim=True)
        for raw in plate_texts:
            if _looks_like_name_junk(raw):
                continue
            cleaned = _clean_pvp_name(raw)
            if _looks_like_name_junk(cleaned):
                continue
            species, conf = self.identify(cleaned)
            if species and conf >= 70 and lookup_types(species):
                return cleaned or raw, species, conf

        # Optional wider pass (opponent titles / slightly off calibration)
        wide = self._wide_hud()
        hud_texts = self._ocr_region(wide, slim=False)
        joined = " ".join(hud_texts)

        if self.use_wild_hud:
            wild = _extract_wild_name(joined)
            if wild and not _looks_like_name_junk(wild):
                species, conf = self.identify(wild)
                if species and conf >= 65 and lookup_types(species):
                    return f"Wild {wild}", species, max(conf, 90)

        for raw in hud_texts + plate_texts:
            if _looks_like_name_junk(raw):
                continue
            candidates = []
            if self.use_wild_hud:
                w = _extract_wild_name(raw)
                if w:
                    candidates.append(w)
            cleaned = _clean_pvp_name(raw)
            if cleaned:
                candidates.append(cleaned)
            for word in re.findall(r"[A-Za-z][A-Za-z']{2,20}", cleaned or raw):
                candidates.append(word)
            for cand in candidates:
                if not cand or _looks_like_name_junk(cand):
                    continue
                species, conf = self.identify(cand)
                if species and conf >= 78 and lookup_types(species):
                    return cand, species, conf

        display = ""
        for raw in plate_texts + hud_texts:
            if raw and not _looks_like_name_junk(raw):
                display = _clean_pvp_name(raw) or raw
                break
        if not display and (plate_texts or hud_texts):
            display = f"({self.label} OCR junk — recalibrate)"
        return display, "", 0


class PvpScanner:
    """OCR opponent + your mon; drive overlay matchup + FIGHT/NEUTRAL/SWAP."""

    def __init__(
        self,
        *,
        opponent_reader: PvpNameReader,
        my_reader: PvpNameReader,
        on_result: Callable[[dict], None],
        poll_sec: float = 0.45,
    ):
        self.opponent_reader = opponent_reader
        self.my_reader = my_reader
        self.on_result = on_result
        self.poll_sec = max(0.25, float(poll_sec))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_opp = ""
        self._last_mine = ""
        self._last_opp_types: tuple[str, ...] = ()
        self._last_my_types: tuple[str, ...] = ()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="PvpScanner")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        self._thread = None
        if t and t.is_alive():
            t.join(timeout=1.5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                opp_raw, opp_sp, opp_conf = self.opponent_reader.read()
                my_raw, my_sp, my_conf = self.my_reader.read()

                if opp_sp and opp_conf >= 65:
                    self._last_opp = opp_sp
                    self._last_opp_types = lookup_types(opp_sp)
                elif opp_conf < 65 and self._last_opp:
                    opp_sp = self._last_opp
                    opp_conf = max(opp_conf, 60)

                if my_sp and my_conf >= 65:
                    self._last_mine = my_sp
                    self._last_my_types = lookup_types(my_sp)
                elif my_conf < 65 and self._last_mine:
                    my_sp = self._last_mine
                    my_conf = max(my_conf, 60)

                opp_types = lookup_types(opp_sp) if opp_sp else self._last_opp_types
                my_types = lookup_types(my_sp) if my_sp else self._last_my_types

                if opp_sp and opp_types:
                    body = format_matchup(opp_sp, opp_types)
                elif opp_raw:
                    body = f"Waiting…\nsaw opponent '{opp_raw}'"
                else:
                    body = "Waiting for opponent name…"

                if my_sp and my_types:
                    you_body = format_your_matchup(my_sp, my_types)
                elif my_raw:
                    you_body = f"YOU: saw '{my_raw}'\n(no match yet)"
                else:
                    you_body = "YOU: —\nWaiting for your Pokémon…"

                if opp_types and my_types:
                    verdict, color = matchup_verdict(my_types, opp_types)
                else:
                    verdict, color = "—", "#94A3B8"

                my_spe = lookup_speed(my_sp) if my_sp else None
                opp_spe = lookup_speed(opp_sp) if opp_sp else None
                speed_txt, speed_color = speed_verdict(my_spe, opp_spe)

                self.on_result(
                    {
                        "opp_raw": opp_raw,
                        "opp_species": opp_sp,
                        "opp_conf": opp_conf,
                        "my_raw": my_raw,
                        "my_species": my_sp,
                        "my_conf": my_conf,
                        "body": body,
                        "you_line": you_body,
                        "speed": speed_txt,
                        "speed_color": speed_color,
                        "verdict": verdict,
                        "verdict_color": color,
                    }
                )
            except Exception as e:
                self.on_result(
                    {
                        "opp_raw": "",
                        "opp_species": "",
                        "opp_conf": 0,
                        "my_raw": "",
                        "my_species": "",
                        "my_conf": 0,
                        "body": f"PvP OCR error: {e}",
                        "you_line": "YOU: —\nWaiting for your Pokémon…",
                        "speed": "—",
                        "speed_color": "#94A3B8",
                        "verdict": "—",
                        "verdict_color": "#94A3B8",
                    }
                )
            self._stop.wait(self.poll_sec)
