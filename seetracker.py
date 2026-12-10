#!/usr/bin/env python3
"""Pixel Companion: a 64x32 virtual LED window that reacts to what your PC is doing.

State priority:  GAMING (known game exe running)  >  MUSIC (Spotify playing via
Windows SMTC)  >  IDLE (sleeping animation).

Rendering: everything is drawn on a tiny 64x32 surface and scaled up with
nearest-neighbour scaling, so pixels stay crisp.
Polling: a daemon thread with its own asyncio loop inspects processes and the
Windows media session, so the render loop never blocks.

Controls: drag with left mouse button, ESC/Q quit, 1/2/3 force
GAMING/MUSIC/IDLE for testing, 0 back to automatic, G toggles the LED grid.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import math
import os
import random
import sys
import threading
import time
from enum import Enum
from typing import Any, Iterable, List, Optional, Tuple

import psutil
import pygame

IS_WINDOWS: bool = sys.platform == "win32"
if IS_WINDOWS:
    from ctypes import wintypes

# --- Windows Media (SMTC) bindings: prefer winsdk, fall back to winrt ----------
MediaManager: Any = None
PlaybackStatus: Any = None
try:
    from winsdk.windows.media.control import (  # type: ignore
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
except ImportError:
    try:
        from winrt.windows.media.control import (  # type: ignore
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
        )
    except ImportError:
        MediaManager = None
        PlaybackStatus = None

log = logging.getLogger("pixel_companion")

# --- Configuration -------------------------------------------------------------
W, H = 64, 32
Color = Tuple[int, int, int]

DEFAULT_GAME_EXES: Tuple[str, ...] = (
    "valorant.exe",
    "valorant-win64-shipping.exe",  # the process Valorant actually runs as
    "minecraft.exe",
    "minecraft.windows.exe",  # Bedrock edition
    "cs2.exe",
    "fortniteclient-win64-shipping.exe",
    "leagueoflegends.exe",
    "league of legends.exe",
    "overwatch.exe",
)

# --- Palette ---------------------------------------------------------------------
BG_GAME: Color = (14, 6, 30)
BG_MUSIC: Color = (4, 22, 12)
BG_IDLE: Color = (4, 5, 22)
SKIN: Color = (255, 206, 150)
HAIR: Color = (92, 56, 34)
WHITE: Color = (240, 240, 240)
PUPIL: Color = (20, 20, 50)
EYELINE: Color = (70, 36, 36)
MOUTH: Color = (170, 50, 60)
CHEEK: Color = (255, 130, 140)
PANTS: Color = (40, 40, 90)
SHOE: Color = (230, 230, 230)
SHIRT_BLUE: Color = (50, 110, 255)
SHIRT_GREEN: Color = (30, 150, 80)
SHIRT_PJ: Color = (150, 120, 220)
PAD: Color = (90, 90, 100)
DPAD: Color = (210, 210, 220)
RED: Color = (255, 60, 60)
YELLOW: Color = (255, 220, 60)
FIELD_BORDER: Color = (90, 60, 160)
ENEMY: Color = (90, 255, 120)
SHIP: Color = (80, 200, 255)
SPOTIFY: Color = (30, 215, 96)
HP_BAND: Color = (235, 235, 235)
HP_CUP: Color = (255, 90, 120)
PILLOW: Color = (190, 195, 230)
BLANKET: Color = (70, 90, 190)
BLANKET_STRIPE: Color = (110, 130, 230)
ZZZ: Color = (170, 200, 255)
MOON: Color = (255, 240, 170)


class State(Enum):
    IDLE = "idle"
    MUSIC = "music"
    GAMING = "gaming"


# =================================================================================
# Background activity monitor
# =================================================================================
def foreground_pid() -> Optional[int]:
    """PID that owns the foreground window (Windows only)."""
    if not IS_WINDOWS:
        return None
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value) or None


class ActivityMonitor(threading.Thread):
    """Polls running processes and Windows media sessions off the GUI thread."""

    def __init__(
        self,
        game_exes: Iterable[str],
        poll_interval: float = 2.0,
        foreground_only: bool = False,
    ) -> None:
        super().__init__(name="ActivityMonitor", daemon=True)
        self._games = frozenset(g.lower() for g in game_exes)
        self._poll = max(0.5, poll_interval)
        self._foreground_only = foreground_only
        self._state = State.IDLE
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._manager: Any = None
        self._last_error: Optional[str] = None

    @property
    def state(self) -> State:
        with self._lock:
            return self._state

    def request_stop(self) -> None:
        self._stop_event.set()

    def _set_state(self, new_state: State) -> None:
        with self._lock:
            if new_state != self._state:
                log.info("State: %s -> %s", self._state.value, new_state.value)
            self._state = new_state

    def _report_error(self, where: str, exc: BaseException) -> None:
        msg = f"{where}: {exc!r}"
        if msg != self._last_error:  # avoid spamming the log every poll
            log.warning(msg)
            self._last_error = msg

    # -- detection ------------------------------------------------------------------
    def _game_running(self) -> bool:
        try:
            if self._foreground_only:
                pid = foreground_pid()
                if pid is None:
                    return False
                return psutil.Process(pid).name().lower() in self._games
            for proc in psutil.process_iter(["name"]):
                name = proc.info.get("name")
                if name and name.lower() in self._games:
                    return True
        except (psutil.Error, OSError) as exc:
            self._report_error("process scan", exc)
        return False

    async def _spotify_playing(self) -> bool:
        if MediaManager is None:
            return False
        try:
            if self._manager is None:
                self._manager = await MediaManager.request_async()
            for session in self._manager.get_sessions():
                app_id = (session.source_app_user_model_id or "").lower()
                if "spotify" not in app_id:
                    continue
                info = session.get_playback_info()
                if info is not None and info.playback_status == PlaybackStatus.PLAYING:
                    return True
        except Exception as exc:  # WinRT raises many exception types
            self._manager = None  # force re-acquire on next poll
            self._report_error("SMTC query", exc)
        return False

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            new_state = State.IDLE
            if self._game_running():
                new_state = State.GAMING
            elif await self._spotify_playing():
                new_state = State.MUSIC
            self._set_state(new_state)
            self._stop_event.wait(self._poll)

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._poll_loop())
        except Exception as exc:
            self._report_error("monitor thread", exc)
        finally:
            loop.close()


# =================================================================================
# Pixel drawing helpers
# =================================================================================
def put(s: pygame.Surface, c: Color, x: int, y: int) -> None:
    if 0 <= x < W and 0 <= y < H:
        s.set_at((x, y), c)


def box(s: pygame.Surface, c: Color, x: int, y: int, w: int, h: int) -> None:
    s.fill(c, pygame.Rect(x, y, w, h))


def dim(c: Color, k: float) -> Color:
    k = max(0.0, min(1.0, k))
    return (int(c[0] * k), int(c[1] * k), int(c[2] * k))


def draw_z(s: pygame.Surface, x: int, y: int, size: int, c: Color) -> None:
    box(s, c, x, y, size, 1)
    box(s, c, x, y + size - 1, size, 1)
    for k in range(size):
        put(s, c, x + size - 1 - k, y + k)


def draw_note(s: pygame.Surface, x: int, y: int, c: Color) -> None:
    box(s, c, x, y + 3, 2, 2)  # head
    box(s, c, x + 1, y, 1, 4)  # stem
    put(s, c, x + 2, y + 1)  # flag
    put(s, c, x + 2, y + 2)


def draw_character(
    s: pygame.Surface,
    x0: int,
    y0: int,
    t: float,
    *,
    eyes: str,
    mouth: str,
    shirt: Color,
    blush: bool = False,
    headphones: bool = False,
    look: int = 0,
) -> None:
    """Draws the companion; head is 12x10 with its top-left at (x0, y0)."""
    # legs + shoes
    box(s, PANTS, x0 + 1, y0 + 18, 4, 3)
    box(s, PANTS, x0 + 7, y0 + 18, 4, 3)
    box(s, SHOE, x0, y0 + 21, 5, 1)
    box(s, SHOE, x0 + 7, y0 + 21, 5, 1)
    # body
    box(s, shirt, x0 - 1, y0 + 10, 14, 8)
    # head + hair
    box(s, SKIN, x0, y0, 12, 10)
    box(s, HAIR, x0, y0, 12, 2)
    box(s, HAIR, x0, y0 + 2, 1, 3)
    box(s, HAIR, x0 + 11, y0 + 2, 1, 3)
    # eyes
    ey = y0 + 4
    blinking = (t % 3.4) < 0.14
    for ex in (x0 + 2, x0 + 7):
        if eyes == "open" and not blinking:
            box(s, WHITE, ex, ey, 3, 2)
            box(s, PUPIL, ex + 1 + look, ey, 1, 2)
        elif eyes == "happy":
            put(s, EYELINE, ex, ey + 1)
            put(s, EYELINE, ex + 1, ey)
            put(s, EYELINE, ex + 2, ey + 1)
        else:  # closed / blinking
            box(s, EYELINE, ex, ey + 1, 3, 1)
    if blush:
        box(s, CHEEK, x0 + 1, y0 + 7, 2, 1)
        box(s, CHEEK, x0 + 9, y0 + 7, 2, 1)
    # mouth
    if mouth == "smile":
        for (mx, my) in ((4, 7), (5, 8), (6, 8), (7, 7)):
            put(s, MOUTH, x0 + mx, y0 + my)
    else:
        box(s, MOUTH, x0 + 5, y0 + 8, 2, 1)
    # headphones
    if headphones:
        box(s, HP_BAND, x0 - 1, y0 - 2, 14, 1)
        box(s, HP_BAND, x0 - 1, y0 - 2, 1, 5)
        box(s, HP_BAND, x0 + 12, y0 - 2, 1, 5)
        box(s, HP_CUP, x0 - 2, y0 + 3, 2, 5)
        box(s, HP_CUP, x0 + 12, y0 + 3, 2, 5)


# =================================================================================
# Scenes
# =================================================================================
class SpriteRenderer:
    """Renders each state onto the 64x32 canvas."""

    def __init__(self) -> None:
        rng = random.Random(7)
        self._stars: List[Tuple[int, int, float]] = [
            (rng.randint(32, 63), rng.randint(0, 31), rng.random() * 6.28) for _ in range(14)
        ]

    def render(self, s: pygame.Surface, state: State, t: float) -> None:
        if state is State.GAMING:
            self._gaming(s, t)
        elif state is State.MUSIC:
            self._music(s, t)
        else:
            self._sleeping(s, t)

    # -- gaming -----------------------------------------------------------------------
    @staticmethod
    def _ship_x(tt: float) -> int:
        return 36 + int((1 + math.sin(tt * 0.9)) * 10)

    def _gaming(self, s: pygame.Surface, t: float) -> None:
        s.fill(BG_GAME)
        x0, y0 = 10, 8
        look = int(round(math.sin(t * 2.2)))
        draw_character(s, x0, y0, t, eyes="open", mouth="line", shirt=SHIRT_BLUE, look=look)
        # controller held in both hands
        box(s, PAD, x0, y0 + 12, 12, 4)
        box(s, DPAD, x0 + 1, y0 + 13, 3, 1)
        box(s, DPAD, x0 + 2, y0 + 12, 1, 3)
        flip = int(t * 8) % 2
        put(s, RED if flip else YELLOW, x0 + 8, y0 + 13)
        put(s, YELLOW if flip else RED, x0 + 10, y0 + 14)
        hand = int(t * 10) % 2
        box(s, SKIN, x0 - 2, y0 + 12 + hand, 2, 2)
        box(s, SKIN, x0 + 12, y0 + 13 - hand, 2, 2)
        # mini shooter on the right
        pygame.draw.rect(s, FIELD_BORDER, pygame.Rect(33, 3, 30, 26), 1)
        ox = 36 + int(3 * (1 + math.sin(t * 1.5)))
        legs = int(t * 2) % 2
        for r in range(2):
            for c in range(3):
                ex, ey = ox + c * 7, 6 + r * 5
                box(s, ENEMY, ex, ey, 3, 1)
                if legs:
                    put(s, ENEMY, ex, ey + 1)
                    put(s, ENEMY, ex + 2, ey + 1)
                else:
                    put(s, ENEMY, ex + 1, ey + 1)
        sx = self._ship_x(t)
        box(s, SHIP, sx, 25, 3, 1)
        put(s, SHIP, sx + 1, 24)
        t_fire = (t // 0.8) * 0.8
        by = 24 - int((t - t_fire) * 24)
        if by >= 5:
            bx = self._ship_x(t_fire) + 1
            put(s, YELLOW, bx, by)
            put(s, YELLOW, bx, by - 1)

    # -- music ------------------------------------------------------------------------
    def _music(self, s: pygame.Surface, t: float) -> None:
        s.fill(BG_MUSIC)
        bob = int(round((math.sin(t * 8) + 1) / 2))
        draw_character(
            s, 10, 8 + bob, t,
            eyes="happy", mouth="smile", shirt=SHIRT_GREEN, blush=True, headphones=True,
        )
        for i in range(3):
            prog = ((t * 0.45) + i / 3.0) % 1.0
            ny = 25 - int(prog * 21)
            nx = 38 + i * 9 + int(round(math.sin(t * 3 + i * 2.1) * 3))
            draw_note(s, nx, ny, dim(SPOTIFY, 0.4 + 0.6 * (1 - prog)))

    # -- idle / sleeping --------------------------------------------------------------
    def _sleeping(self, s: pygame.Surface, t: float) -> None:
        s.fill(BG_IDLE)
        for (sx, sy, ph) in self._stars:
            put(s, dim((200, 210, 255), 0.25 + 0.35 * (1 + math.sin(t * 2 + ph))), sx, sy)
        pygame.draw.circle(s, MOON, (58, 6), 4)
        pygame.draw.circle(s, BG_IDLE, (60, 5), 3)
        x0, y0 = 12, 8
        box(s, PILLOW, x0 - 3, y0 + 3, 18, 9)
        draw_character(s, x0, y0, t, eyes="closed", mouth="line", shirt=SHIRT_PJ, blush=True)
        breathe = 1 if math.sin(t * 1.6) > 0 else 0
        top = y0 + 11 - breathe
        box(s, BLANKET, x0 - 4, top, 20, 32 - top)
        box(s, BLANKET_STRIPE, x0 - 4, top, 20, 2)
        for i in range(3):
            prog = ((t * 0.4) + i / 3.0) % 1.0
            size = 3 if prog < 0.5 else 5
            zx = 33 + int(prog * 10) + i * 3
            zy = 20 - int(prog * 16)
            draw_z(s, zx, zy, size, dim(ZZZ, 1.0 - prog * 0.7))


# =================================================================================
# Window helpers (Windows: always-on-top, drag, placement)
# =================================================================================
class WindowTools:
    HWND_TOPMOST = -1
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x2, 0x4, 0x10

    def __init__(self) -> None:
        self.enabled = IS_WINDOWS
        self.hwnd = 0
        self._user32: Any = None
        if not self.enabled:
            return
        try:
            self.hwnd = int(pygame.display.get_wm_info()["window"])
            u = ctypes.windll.user32  # type: ignore[attr-defined]
            u.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
            u.SetWindowPos.restype = wintypes.BOOL
            u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            self._user32 = u
        except Exception as exc:
            log.warning("Window tools unavailable: %r", exc)
            self.enabled = False

    def set_topmost(self) -> None:
        if self.enabled:
            self._user32.SetWindowPos(
                self.hwnd, self.HWND_TOPMOST, 0, 0, 0, 0,
                self.SWP_NOSIZE | self.SWP_NOMOVE | self.SWP_NOACTIVATE,
            )

    def cursor(self) -> Optional[Tuple[int, int]]:
        if not self.enabled:
            return None
        pt = wintypes.POINT()
        if self._user32.GetCursorPos(ctypes.byref(pt)):
            return pt.x, pt.y
        return None

    def position(self) -> Optional[Tuple[int, int]]:
        if not self.enabled:
            return None
        rc = wintypes.RECT()
        if self._user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
            return rc.left, rc.top
        return None

    def move(self, x: int, y: int) -> None:
        if self.enabled:
            self._user32.SetWindowPos(
                self.hwnd, None, x, y, 0, 0,
                self.SWP_NOSIZE | self.SWP_NOZORDER | self.SWP_NOACTIVATE,
            )


def initial_position(size: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    """Bottom-right corner of the primary monitor, above the taskbar."""
    if not IS_WINDOWS:
        return None
    try:
        u = ctypes.windll.user32  # type: ignore[attr-defined]
        return u.GetSystemMetrics(0) - size[0] - 24, u.GetSystemMetrics(1) - size[1] - 72
    except Exception:
        return None


def build_grid_overlay(scale: int) -> pygame.Surface:
    """Dark gaps between logical pixels so it looks like an LED matrix."""
    grid = pygame.Surface((W * scale, H * scale), pygame.SRCALPHA)
    gap = max(1, scale // 10)
    line = (0, 0, 0, 120)
    for x in range(W):
        grid.fill(line, pygame.Rect(x * scale, 0, gap, H * scale))
    for y in range(H):
        grid.fill(line, pygame.Rect(0, y * scale, W * scale, gap))
    return grid.convert_alpha()


# =================================================================================
# Main
# =================================================================================
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="64x32 pixel companion window")
    p.add_argument("--scale", type=int, default=10, help="pixel scale factor (default 10 -> 640x320)")
    p.add_argument("--fps", type=int, default=30, help="render frame rate (default 30)")
    p.add_argument("--poll", type=float, default=2.0, help="seconds between activity polls")
    p.add_argument("--game", action="append", default=[], metavar="EXE",
                   help="extra game executable to watch (repeatable), e.g. --game javaw.exe")
    p.add_argument("--foreground-only", action="store_true",
                   help="only count a game when its window is in the foreground")
    p.add_argument("--no-grid", action="store_true", help="disable the LED grid overlay")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if MediaManager is None:
        log.warning("winsdk/winrt not found: Spotify detection disabled (pip install winsdk).")

    if IS_WINDOWS:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass

    scale = max(2, args.scale)
    size = (W * scale, H * scale)
    pos = initial_position(size)
    if pos:
        os.environ.setdefault("SDL_VIDEO_WINDOW_POS", f"{pos[0]},{pos[1]}")

    pygame.init()
    pygame.display.set_caption("Pixel Companion")
    window = pygame.display.set_mode(size, pygame.NOFRAME)
    tools = WindowTools()
    tools.set_topmost()

    canvas = pygame.Surface((W, H))
    fade = pygame.Surface((W, H))
    fade.fill((0, 0, 0))
    grid = build_grid_overlay(scale)
    show_grid = not args.no_grid
    renderer = SpriteRenderer()

    monitor = ActivityMonitor(
        list(DEFAULT_GAME_EXES) + list(args.game), args.poll, args.foreground_only
    )
    monitor.start()

    clock = pygame.time.Clock()
    t0 = time.monotonic()
    override: Optional[State] = None
    last_state: Optional[State] = None
    transition_start = -10.0
    last_topmost = 0.0
    drag_offset: Optional[Tuple[int, int]] = None
    keymap = {pygame.K_1: State.GAMING, pygame.K_2: State.MUSIC, pygame.K_3: State.IDLE}

    running = True
    try:
        while running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN:
                    if event.key in (pygame.K_ESCAPE, pygame.K_q):
                        running = False
                    elif event.key in keymap:
                        override = keymap[event.key]
                    elif event.key == pygame.K_0:
                        override = None
                    elif event.key == pygame.K_g:
                        show_grid = not show_grid
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    cur, win = tools.cursor(), tools.position()
                    if cur and win:
                        drag_offset = (cur[0] - win[0], cur[1] - win[1])
                elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                    drag_offset = None
                elif event.type == pygame.MOUSEMOTION and drag_offset is not None:
                    cur = tools.cursor()
                    if cur:
                        tools.move(cur[0] - drag_offset[0], cur[1] - drag_offset[1])

            now = time.monotonic()
            t = now - t0
            state = override or monitor.state
            if state != last_state:
                if last_state is not None:
                    transition_start = t
                last_state = state
                pygame.display.set_caption(f"Pixel Companion - {state.value}")

            renderer.render(canvas, state, t)
            alpha = int(255 * (1.0 - (t - transition_start) / 0.35))
            if alpha > 0:  # quick fade-in after a state change
                fade.set_alpha(alpha)
                canvas.blit(fade, (0, 0))

            pygame.transform.scale(canvas, size, window)  # nearest-neighbour
            if show_grid:
                window.blit(grid, (0, 0))
            pygame.display.flip()

            if now - last_topmost > 2.0:
                tools.set_topmost()
                last_topmost = now
            clock.tick(max(5, args.fps))
    finally:
        monitor.request_stop()
        pygame.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
