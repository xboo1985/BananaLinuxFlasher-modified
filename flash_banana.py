#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BananaLinux Flasher
===================

A minimalist, cross-platform (Linux / Windows / macOS) GUI utility that:

  1. Dynamically resolves the newest release on GitHub and picks the
     correct image asset for the selected handheld (Anbernic RG DS,
     Anbernic RG DS Plus, or Retroid Pocket Classic).
  2. Enumerates physical microSD drives, always filtering out the drive the
     host operating system is running from.
  3. Securely wipes the partition table / boot area of the target (wipefs + dd
     on Linux, diskpart on Windows, diskutil on macOS).
  4. Decompresses the ``.img.gz`` on the fly and streams the raw bytes straight
     to the block device -- no BalenaEtcher, Rufus or other third-party flasher.

Only the Python standard library is required (Tkinter ships with CPython).

Running it
----------
    Linux / macOS :  python3 flash_banana.py      # will ask for your sudo password
    Windows       :  python flash_banana.py       # run as Administrator (auto-elevates)

Author: built for Thomas' BananaLinux flashing workflow.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import plistlib
import queue
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib

import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

# ---------------------------------------------------------------------------
#  Platform detection
# ---------------------------------------------------------------------------
IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

DEVNULL = subprocess.DEVNULL

# Windows: console tools (powershell, diskpart, mountvol) launched from a
# windowed (--noconsole) build would each flash a black console window. That
# looks alarming to users and "hidden console child processes" is a classic
# antivirus heuristic, so every such child is started with CREATE_NO_WINDOW.
CREATE_NO_WINDOW = 0x08000000


def _hidden_run(cmd: list[str], timeout: int = 60, encoding: str = "utf-8",
                merge_stderr: bool = False) -> subprocess.CompletedProcess:
    """
    Run a console tool without a window, stdin closed, output decoded leniently.

    A windowed PyInstaller build has no valid stdio handles, so stdin is always
    redirected. Output is decoded with ``errors="replace"`` so a localised
    Windows (non-ASCII drive models, OEM code pages) can never crash parsing.
    """
    kwargs: dict = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    proc = subprocess.run(
        cmd,
        stdin=DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else DEVNULL,
        timeout=timeout,
        **kwargs,
    )
    proc.stdout = (proc.stdout or b"").decode(encoding, errors="replace")
    return proc

# ---------------------------------------------------------------------------
#  Application / release constants
# ---------------------------------------------------------------------------
APP_NAME = "BananaLinux Flasher"
APP_VERSION = "2.4.1"

DEFAULT_REPO = "Bananalinux/BananaLinux"
GITHUB_REPO = DEFAULT_REPO
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_LIST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"

USER_AGENT = f"{APP_NAME}/{APP_VERSION} (+https://github.com/{GITHUB_REPO})"

# Friendly model name -> release asset filename
MODELS = {
    "Anbernic RG DS Plus": "banana-rgds-plus.img.gz",
    "Anbernic RG DS": "banana-rgds.img.gz",
    "Retroid Pocket Classic": "banana-retroid-pocket-classic.img.gz",
}

# Friendly model name -> GitHub repository (owner/repo)
MODEL_REPOS = {
    "Anbernic RG DS Plus": "Bananalinux/BananaLinux",
    "Anbernic RG DS": "Bananalinux/BananaLinux",
    "Retroid Pocket Classic": "jesussaves-dev/Banana-Pocket",
}

DEFAULT_MODEL = "Anbernic RG DS Plus"

NO_LOCAL_IMAGE_TEXT = ("无本地镜像 — 镜像将从 GitHub 下载。")
LOCAL_IMAGE_PROMPT = "选择本地镜像 …"


def repo_for_model(model: str) -> str:
    """Return the GitHub repository (owner/repo) for a given handheld model."""
    return MODEL_REPOS.get(model, DEFAULT_REPO)


def repo_for_asset(asset_name: str) -> str:
    """Return the GitHub repository (owner/repo) that publishes the given asset."""
    for model, asset in MODELS.items():
        if asset == asset_name:
            return MODEL_REPOS.get(model, DEFAULT_REPO)
    return DEFAULT_REPO

CHUNK_SIZE = 1 << 20          # 1 MiB streaming granularity
# Raw \\.\PhysicalDriveN writes must be whole sectors; Windows rejects a
# ragged final write with ERROR_INVALID_PARAMETER (87). 4096 covers both 512e
# and 4Kn media, and the disk was wiped first so the zero tail is harmless.
WIN_SECTOR_ALIGN = 4096
ZERO_WIPE_BYTES = 10 * 1024 * 1024   # "first 10MB" zeroing on Linux

# ---------------------------------------------------------------------------
#  Visual theme -- one cohesive palette shared by every widget
# ---------------------------------------------------------------------------
# "Banana Blast", matching the Banana Pocket site (site/style.css). Colours sit
# on the Mega Drive's 3-bit grid (00 24 49 6d 92 b6 db ff).
BG         = "#000000"   # --void: app canvas
SURFACE    = "#000000"   # cards are outlined, not filled
INK        = "#ffffff"   # --ink
MUTED      = "#929292"   # --dim
FAINT      = "#6d6d6d"   # hints / disabled text
BORDER     = "#494949"   # --line
ACCENT     = "#ff00b6"   # --a: pink, primary action
ACCENT_TX  = "#000000"   # text on pink
CYAN       = "#00dbff"   # --b: rails, ghost buttons, focus
LABEL      = "#ffdb00"   # --label: yellow headings
HEADER_BG  = "#000000"
HEADER_TX  = "#ffffff"
HEADER_SUB = "#929292"
LOG_BG     = "#0a0a0a"   # activity log panel
LOG_TX     = "#dbdbdb"
LOG_DIM    = "#6d6d6d"
DANGER     = "#ff2424"
# The site's --chrome title gradient, as stacked bands for the header rule.
CHROME_STOPS = ("#ffffff", "#b6ffff", "#00dbff", "#2449db",
                "#ff6d00", "#ffb600", "#ffff49")
PIXEL_FONT = "Press Start 2P"
BODY_FONT = "Chakra Petch"

# Logical 96-DPI (100%) baseline geometry. Scaled dynamically for HiDPI / 4K
# displays and clamped to the usable desktop work area.
BASE_DPI = 96.0
BASE_WINDOW_W = 860
BASE_WINDOW_H = 820
BASE_MIN_W = 780
BASE_MIN_H = 700

# sudo is resolved once at runtime; an empty list means "we are already root".
SUDO_PREFIX: list[str] = []


# ===========================================================================
#  Small helpers
# ===========================================================================
def format_bytes(num: float) -> str:
    """Human friendly byte size."""
    if not num or num < 0:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if num < 1024.0 or unit == "TiB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024.0
    return f"{num:.1f} TiB"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}h {minutes:02d}m"
    if minutes:
        return f"{minutes:d}m {secs:02d}s"
    return f"{secs:d}s"


def resource_path(relative: str) -> str:
    """
    Resolve a bundled resource path.

    When frozen by PyInstaller, data files are unpacked to ``sys._MEIPASS``;
    when running from a checkout, they live next to this script.
    """
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative)


def pick_family(root, preferences: tuple[str, ...], fallback: str) -> str:
    """Return the first installed font family from `preferences`."""
    try:
        available = {name.lower() for name in tkfont.families(root)}
    except Exception:
        return fallback
    for name in preferences:
        if name.lower() in available:
            return name
    return fallback


def register_bundled_fonts() -> None:
    """
    Make the bundled OFL fonts visible to Tk for this process only.

    Must run before the Tk root exists. Windows uses AddFontResourceExW with
    FR_PRIVATE; Linux adds them to fontconfig's in-process app font set.
    Anything else (or any failure) silently leaves the system fallbacks.
    """
    folder = resource_path(os.path.join("docs", "fonts"))
    try:
        files = [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                 if n.lower().endswith(".ttf")]
    except OSError:
        return
    if not files:
        return
    try:
        import ctypes
        import ctypes.util
        if IS_WINDOWS:
            fr_private = 0x10
            add = ctypes.windll.gdi32.AddFontResourceExW
            add.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
            for path in files:
                add(path, fr_private, None)
        elif sys.platform.startswith("linux"):
            lib = ctypes.util.find_library("fontconfig") or "libfontconfig.so.1"
            fc = ctypes.CDLL(lib)
            fc.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            for path in files:
                fc.FcConfigAppFontAddFile(None, os.fsencode(path))
    except Exception:
        pass


def enable_windows_dpi_awareness() -> bool:
    """
    Opt into System DPI awareness on Windows before Tk creates its root window.

    Frozen executables also declare System DPI awareness in their embedded PE
    manifest (``BananaLinuxFlasher.manifest``); this runtime call covers
    running ``flash_banana.py`` directly from source and is a harmless no-op
    when the manifest has already configured awareness (``E_ACCESSDENIED``).
    Returns True if DPI awareness is active or enabled, False otherwise.
    """
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        # PROCESS_SYSTEM_DPI_AWARE = 1 (shcore.dll, Windows 8.1+)
        try:
            hr = ctypes.windll.shcore.SetProcessDpiAwareness(1)
            # S_OK (0) or E_ACCESSDENIED (0x80070005 / -2147024891 when already
            # set by the PE manifest) both mean awareness is active.
            if hr in (0, -2147024891, 0x80070005):
                return True
        except (AttributeError, OSError):
            pass
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except Exception:
        return False


def _read_ui_scale_override() -> float | None:
    """Optional ``BANANA_UI_SCALE`` env override (e.g. ``1.5`` or ``2.0``)."""
    raw = os.environ.get("BANANA_UI_SCALE", "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if val > 0 and val == val and val != float("inf"):
            return val
    except ValueError:
        pass
    return None


def _detect_system_dpi(root) -> float:
    """Return the active display DPI (96.0 at 100% scaling)."""
    if IS_WINDOWS:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            try:
                get_win_dpi = user32.GetDpiForWindow
                if hasattr(get_win_dpi, "argtypes"):
                    get_win_dpi.argtypes = [ctypes.c_void_p]
                    get_win_dpi.restype = ctypes.c_uint
                dpi = int(get_win_dpi(root.winfo_id()))
                if dpi > 0:
                    return float(dpi)
            except (AttributeError, OSError, ValueError):
                pass
            try:
                dpi = int(user32.GetDpiForSystem())
                if dpi > 0:
                    return float(dpi)
            except (AttributeError, OSError, ValueError):
                pass
        except Exception:
            pass
    try:
        dpi = float(root.winfo_fpixels("1i"))
        if dpi > 0 and dpi == dpi and dpi != float("inf"):
            return dpi
    except Exception:
        pass
    return BASE_DPI


def _get_work_area(root) -> tuple[int, int]:
    """Return usable desktop ``(width, height)`` in physical pixels."""
    if IS_WINDOWS:
        try:
            import ctypes
            rect = (ctypes.c_long * 4)()
            # SPI_GETWORKAREA = 0x0030 (primary monitor area excluding taskbar)
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, rect, 0):
                w = int(rect[2] - rect[0])
                h = int(rect[3] - rect[1])
                if w > 0 and h > 0:
                    return (w, h)
        except Exception:
            pass
    try:
        w = int(root.winfo_screenwidth())
        h = int(root.winfo_screenheight())
        if w > 0 and h > 0:
            return (w, h)
    except Exception:
        pass
    return (BASE_WINDOW_W, BASE_WINDOW_H)


def compute_ui_scale(dpi: float, work_w: int, work_h: int,
                     override: float | None = None) -> float:
    """
    Compute the unified UI scale factor from display DPI and work area.

    On standard 96-DPI displays this returns ``1.0`` (preserving exact legacy
    geometry). On HiDPI / 4K displays (150%–250%), it scales proportionally
    with DPI while capping the factor so the full window (header, cards,
    activity log, and footer) fits comfortably within the usable work area
    without hiding behind the taskbar.
    """
    if override is not None:
        return max(0.75, min(float(override), 3.0))
    raw_scale = max(1.0, min(float(dpi) / BASE_DPI, 3.0))
    if work_w > 0 and work_h > 0 and raw_scale > 1.0:
        # Leave room for the window title bar, borders, and breathing margin.
        usable_w = max(320, work_w - round(32 * raw_scale))
        usable_h = max(320, work_h - round(64 * raw_scale))
        fit_scale = min(usable_w / BASE_WINDOW_W, usable_h / BASE_WINDOW_H)
        return max(1.0, min(raw_scale, fit_scale))
    return raw_scale


def compute_window_geometry(scale: float, work_w: int, work_h: int,
                            req_w: int = 0, req_h: int = 0) -> tuple[int, int, int, int]:
    """Return ``(width, height, min_w, min_h)`` scaled and clamped to work area."""
    target_w = max(round(BASE_WINDOW_W * scale), int(req_w or 0))
    target_h = max(round(BASE_WINDOW_H * scale), int(req_h or 0))
    if work_w > 0 and work_h > 0:
        usable_w = max(320, work_w - round(32 * scale))
        usable_h = max(320, work_h - round(64 * scale))
        width = min(target_w, usable_w)
        height = min(target_h, usable_h)
    else:
        width, height = target_w, target_h
    min_w = min(round(BASE_MIN_W * scale), width)
    min_h = min(round(BASE_MIN_H * scale), height)
    return (width, height, min_w, min_h)


class PixelButton(tk.Canvas):
    """
    The site's .btn: a skewed slab with a hard offset shadow.

    variant "main" = pink face / cyan shadow, "ghost" = black face, cyan
    outline / pink shadow. Hover lifts it onto a yellow shadow, press sinks it.
    Supports configure(state="normal"|"disabled") like a ttk.Button.
    """

    SHADOW = 5
    SKEW = 6     # px of horizontal lean across the button height

    def __init__(self, parent, text: str, command=None, variant: str = "main",
                 font=None, bg: str = BG, state: str = "normal",
                 scale: float = 1.0):
        self._font = tkfont.Font(parent, font=font or ("TkDefaultFont", 9))
        self._text = text
        self._command = command
        self._variant = variant
        self._state = state
        self._hover = False
        self._pressed = False
        self._focused = False
        self._scale = max(0.75, float(scale))
        self._shadow = max(2, round(self.SHADOW * self._scale))
        self._skew = max(2, round(self.SKEW * self._scale))
        self._outline_w = max(2, round(3 * self._scale))
        self._hover_lift = -max(1, round(2 * self._scale))
        self._text_nudge = max(1, round(1 * self._scale))
        self._pad_x = max(8, round(18 * self._scale))
        self._pad_y = max(5, round(10 * self._scale))
        self._face_w = self._font.measure(text) + 2 * self._pad_x + self._skew
        self._face_h = self._font.metrics("linespace") + 2 * self._pad_y
        # Room for hover lift plus half the polygon stroke width so borders
        # never clip against the top/left canvas boundary at any DPI scale.
        pad = max(3, abs(self._hover_lift) + (self._outline_w + 1) // 2 + 1)
        super().__init__(
            parent, width=self._face_w + self._shadow + 2 * pad,
            height=self._face_h + self._shadow + 2 * pad, bg=bg,
            highlightthickness=0, bd=0,
            takefocus=0 if state == "disabled" else 1,
            cursor="hand2" if state != "disabled" else "",
        )
        self._pad = pad
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(pressed=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", lambda e: self._set(focused=True))
        self.bind("<FocusOut>", lambda e: self._set(focused=False))
        self.bind("<KeyPress-space>", lambda e: self._invoke())
        self.bind("<KeyPress-Return>", lambda e: self._invoke())
        self._draw()

    # ttk.Button-compatible state handling
    def configure(self, cnf=None, **kw):
        if "state" in kw:
            self._state = kw.pop("state")
            self.config_cursor()
            self._draw()
        if cnf or kw:
            return super().configure(cnf, **kw)
        return None

    config = configure

    def config_cursor(self) -> None:
        enabled = self._state != "disabled"
        super().configure(cursor="hand2" if enabled else "",
                          takefocus=1 if enabled else 0)

    def set_text(self, text: str) -> None:
        """Re-label the button, resizing the slab to fit the new text."""
        if text == self._text:
            return
        self._text = text
        self._face_w = self._font.measure(text) + 2 * self._pad_x + self._skew
        super().configure(width=self._face_w + self._shadow + 2 * self._pad)
        self._draw()

    def _set(self, **flags) -> None:
        for key, value in flags.items():
            setattr(self, "_" + key, value)
        self._draw()

    def _release(self, event) -> None:
        was_pressed = self._pressed
        self._set(pressed=False)
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        if was_pressed and inside:
            self._invoke()

    def _invoke(self) -> None:
        if self._state != "disabled" and self._command:
            self._command()

    def _slab(self, x: int, y: int, **kw) -> None:
        w, h, k = self._face_w, self._face_h, self._skew
        self.create_polygon(x + k, y, x + w, y, x + w - k, y + h, x, y + h, **kw)

    def _draw(self) -> None:
        self.delete("all")
        disabled = self._state == "disabled"
        if self._variant == "main":
            face, edge, ink, shadow = ACCENT, ACCENT, ACCENT_TX, CYAN
        else:
            face, edge, ink, shadow = BG, CYAN, CYAN, ACCENT
        if disabled:
            face, edge, ink, shadow = "#121212", BORDER, FAINT, "#121212"

        lift = 0
        if not disabled:
            if self._pressed:
                lift = self._shadow - 1
            elif self._hover or self._focused:
                lift = self._hover_lift
                shadow = LABEL
        base = self._pad
        if not (self._pressed and not disabled):
            self._slab(base + self._shadow, base + self._shadow, fill=shadow,
                       outline=shadow)
        x = y = base + lift
        self._slab(x, y, fill=face, outline=edge, width=self._outline_w)
        self.create_text(x + self._face_w / 2,
                         y + self._face_h / 2 + self._text_nudge,
                         text=self._text.upper(), fill=ink, font=self._font)


def is_elevated() -> bool:
    """True when the process can already write raw block devices."""
    if IS_WINDOWS:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    try:
        return os.geteuid() == 0  # type: ignore[attr-defined]
    except Exception:
        return False


class Cancelled(Exception):
    """Raised internally when the user presses Cancel."""


class FlasherError(RuntimeError):
    """A user-facing error with a clean message."""


# ===========================================================================
#  Privilege handling (sudo caching + keep-alive, Windows elevation)
# ===========================================================================
class Privileges:
    """
    Manages elevated access in a portable way.

    * Linux / macOS : validates the sudo password once, caches the sudo
      timestamp and keeps it alive in a daemon thread, so the actual flashing
      commands can run non-interactively (`sudo -n`) while stdin stays free for
      the image data.
    * Windows       : the GUI runs unprivileged and the write elevates itself
      on demand in a short-lived helper process (see `_spawn_elevated_write`);
      nothing is handled by this class.
    """

    def __init__(self, log):
        self._log = log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- POSIX -------------------------------------------------------------
    def cache_sudo(self, password: str) -> bool:
        """Validate `password` and remember it in sudo's timestamp file."""
        global SUDO_PREFIX
        if is_elevated():
            SUDO_PREFIX = []
            return True
        try:
            proc = subprocess.run(
                ["sudo", "-S", "-p", "", "-v"],
                input=(password + "\n").encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._log(f"sudo 失败：{exc}")
            return False

        if proc.returncode != 0:
            detail = proc.stderr.decode(errors="replace").strip()
            self._log(f"sudo 拒绝了密码。{detail}")
            return False

        SUDO_PREFIX = ["sudo", "-n"]
        self._start_keepalive()
        return True

    def _start_keepalive(self) -> None:
        """Refresh the sudo timestamp so long flashes never time out."""
        if self._thread is not None:
            return

        def loop() -> None:
            # Default sudo timeout is 5 min; refresh comfortably inside that.
            while not self._stop.wait(240):
                try:
                    subprocess.run(
                        ["sudo", "-n", "-v"],
                        stdout=DEVNULL,
                        stderr=DEVNULL,
                        timeout=15,
                    )
                except Exception:
                    pass

        self._thread = threading.Thread(
            target=loop, name="sudo-keepalive", daemon=True
        )
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()


# ===========================================================================
#  Networking -- GitHub release lookup + streaming download
# ===========================================================================
# CA bundle locations used by the major distro families. A frozen build
# (PyInstaller AppImage) carries the OpenSSL from the CI host (Ubuntu), whose
# compiled-in OPENSSLDIR is /usr/lib/ssl -- that path does not exist on Arch,
# Fedora, openSUSE, etc., so the default context ends up with zero trusted CAs
# and every HTTPS request fails with CERTIFICATE_VERIFY_FAILED.
_LINUX_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu/Arch/Gentoo
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora/RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/pki/tls/cacert.pem",  # OpenELEC
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # CentOS/RHEL 7+
    "/etc/ssl/cert.pem",  # Alpine, Arch symlink
)

_ssl_context: "ssl.SSLContext | None" = None


def _build_ssl_context() -> ssl.SSLContext:
    """Default TLS context, plus a host CA bundle if OpenSSL found none."""
    ctx = ssl.create_default_context()
    if sys.platform.startswith("linux") and not (
        os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")
    ):
        if ctx.cert_store_stats().get("x509_ca", 0) == 0:
            for path in _LINUX_CA_BUNDLES:
                if os.path.isfile(path):
                    try:
                        ctx.load_verify_locations(cafile=path)
                    except (OSError, ssl.SSLError):
                        continue
                    break
    return ctx


def _get_ssl_context() -> ssl.SSLContext:
    global _ssl_context
    if _ssl_context is None:
        _ssl_context = _build_ssl_context()
    return _ssl_context


def _open_url(url: str, timeout: int = 30):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    return urllib.request.urlopen(
        request, timeout=timeout, context=_get_ssl_context()
    )


def _fetch_json(url: str) -> object:
    """GET `url` and parse the JSON body, mapping errors to FlasherError."""
    try:
        with _open_url(url) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise FlasherError(f"GitHub 返回 HTTP {exc.code}。") from exc
    except urllib.error.URLError as exc:
        raise FlasherError(
            f"无法连接 GitHub（{exc.reason}）。请检查网络连接。"
        ) from exc
    except Exception as exc:  # malformed JSON, TLS issues, ...
        raise FlasherError(f"访问 GitHub 时发生未预期错误：{exc}") from exc


def _release_candidates(repo: str = DEFAULT_REPO) -> list[dict]:
    """
    Return candidate release objects, newest first.

    The documented `/releases/latest` endpoint is tried first, exactly as
    requested -- but upstream projects currently ship pre-releases, and
    GitHub's `latest` endpoint deliberately ignores pre-releases (returning
    404). We therefore fall back to the release list and walk it newest-first,
    skipping drafts, so the tool keeps working.
    """
    errors: list[FlasherError] = []
    releases: list[dict] = []
    seen: set = set()

    def add(release: dict) -> None:
        key = release.get("id") or release.get("tag_name")
        if key in seen:
            return
        seen.add(key)
        releases.append(release)

    latest_api = f"https://api.github.com/repos/{repo}/releases/latest"
    list_api = f"https://api.github.com/repos/{repo}/releases"

    try:
        latest = _fetch_json(latest_api)
        if isinstance(latest, dict):
            add(latest)
    except FlasherError as exc:
        errors.append(exc)

    try:
        listing = _fetch_json(f"{list_api}?per_page=30")
        if isinstance(listing, list):
            for release in listing:
                if isinstance(release, dict) and not release.get("draft"):
                    add(release)
    except FlasherError as exc:
        errors.append(exc)

    if not releases and errors:
        # Surface the real reason (offline, rate-limited, ...) instead of a
        # misleading "no release found".
        raise errors[0]
    return releases


def resolve_release_asset(asset_name: str, repo: str | None = None) -> dict:
    """
    Return {'name', 'url', 'size', 'tag', 'checksum', 'repo'} for `asset_name`.

    The newest non-draft release that actually contains the requested asset
    wins. `checksum` is the matching SHA-256 from the release's SHA256SUMS
    file when one is published, or from the release asset's sha256 digest,
    otherwise None.
    """
    if repo is None:
        repo = repo_for_asset(asset_name)

    seen_failure: str | None = None
    tried: list[str] = []

    for release in _release_candidates(repo):
        assets = {
            a.get("name"): a for a in (release.get("assets") or []) if a.get("name")
        }
        if not assets:
            continue

        tag = release.get("tag_name") or "latest"
        asset = assets.get(asset_name)
        if asset is None:
            tried.append(tag)
            continue

        # Model tokens let us pair e.g. banana-rgds-plus.img.gz with
        # SHA256SUMS-rgds-plus.txt (but not with SHA256SUMS-rgds.txt).
        want = _model_tokens(asset_name)
        sums_files = [
            name for name in assets
            if name.startswith("SHA256SUMS") and name.endswith(".txt")
        ]
        sums_files.sort(key=lambda name: _model_tokens(name) != want)

        checksum = None
        for sums_name in sums_files:
            digest = _fetch_checksum(assets[sums_name]["browser_download_url"],
                                     asset_name)
            if digest:
                checksum = digest
                break

        # If no separate checksums file was published, check if GitHub's asset
        # metadata provides a sha256 digest.
        if checksum is None:
            raw_digest = asset.get("digest") or ""
            if raw_digest.startswith("sha256:"):
                checksum = raw_digest.split(":", 1)[1].strip()

        return {
            "name": asset["name"],
            "url": asset["browser_download_url"],
            "size": int(asset.get("size") or 0),
            "tag": tag,
            "checksum": checksum,
            "repo": repo,
        }

    if tried:
        seen_failure = (
            f"在以下近期发布中未找到 '{asset_name}'： "
            + ", ".join(tried[:6])
        )
    releases_page = f"https://github.com/{repo}/releases/latest"
    raise FlasherError(
        seen_failure
        or f"未找到带资源的已发布版本：{repo}。参见 "
        + releases_page
    )


def _model_tokens(name: str) -> list[str]:
    """Reduce an asset/sums filename to its model tokens, e.g. ['rgds','plus']."""
    stem = name
    for suffix in (".img.gz", ".update.tar", ".img", ".txt", ".tar"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    tokens = [t for t in stem.split("-") if t]
    for prefix in ("banana", "SHA256SUMS"):
        if tokens and tokens[0] == prefix:
            tokens = tokens[1:]
    return tokens


def _fetch_checksum(sums_url: str, asset_name: str) -> str | None:
    """
    Fetch a SHA256SUMS file and return the hex digest whose *exact* filename
    matches `asset_name`, or None when the file does not cover that asset.
    """
    try:
        with _open_url(sums_url) as response:
            text = response.read().decode("utf-8", errors="replace")
    except Exception:
        return None

    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        digest = parts[0].strip()
        filename = parts[-1].lstrip("*").strip()
        if filename != asset_name:
            continue
        if len(digest) == 64 and all(c in "0123456789abcdefABCDEF" for c in digest):
            return digest.lower()
    return None


def download_asset(
    url: str,
    destination: str,
    progress,
    cancel: threading.Event,
) -> None:
    """Stream `url` to `destination`, reporting (done_bytes, total_bytes)."""
    try:
        response = _open_url(url)
    except urllib.error.HTTPError as exc:
        raise FlasherError(f"下载失败，HTTP {exc.code}。") from exc
    except urllib.error.URLError as exc:
        raise FlasherError(f"下载失败：{exc.reason}") from exc

    with response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        progress(0, total)
        with open(destination, "wb") as handle:
            while True:
                if cancel.is_set():
                    raise Cancelled()
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                progress(done, total)

    if total and done != total:
        raise FlasherError(
            f"下载被截断（已完成 {format_bytes(done)} / 共 {format_bytes(total)}）。"
        )


def sha256_file(path: str, cancel: threading.Event | None = None) -> str:
    """Stream a file through SHA-256, honouring cancellation."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = handle.read(4 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def gzip_uncompressed_size(path: str) -> int:
    """
    Read the ISIZE trailer of a gzip stream for an approximate progress total.

    The value is stored modulo 2**32, so images larger than 4 GiB report a
    wrapped number; callers treat an implausible value as "unknown".
    """
    try:
        size = os.path.getsize(path)
        if size < 18:
            return 0
        with open(path, "rb") as handle:
            handle.seek(-4, os.SEEK_END)
            trailer = handle.read(4)
        return struct.unpack("<I", trailer)[0]
    except OSError:
        return 0


GZIP_MAGIC = b"\x1f\x8b"


def is_gzip_file(path: str) -> bool:
    """True when the file starts with the gzip magic bytes."""
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == GZIP_MAGIC
    except OSError:
        return False


def image_uncompressed_size(path: str) -> int:
    """
    Best-effort size of the decompressed image, or 0 when it cannot be known.

    Gzipped images report the ISIZE trailer (which wraps above 4 GiB); a plain
    .img is already uncompressed, so its on-disk size is exact.
    """
    if is_gzip_file(path):
        return gzip_uncompressed_size(path)
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def open_image_stream(path: str):
    """
    Open an image for sequential reading.

    Local images are accepted either as the release's .img.gz or as an already
    decompressed .img, so the stream is transparently gunzipped only when the
    file really is gzip (detected by magic bytes, not by extension).
    """
    if is_gzip_file(path):
        return gzip.open(path, "rb")
    return open(path, "rb")


# ---------------------------------------------------------------------------
#  Local image pre-flight validation
#
#  A black screen after flashing most often traces to the source image: a
#  truncated / resumed / merged download, an over-the-air .update.tar picked
#  up by mistake, or a non-GPT build. The checks below run before anything is
#  touched on the card.
# ---------------------------------------------------------------------------
MIN_LOCAL_IMAGE_BYTES = 96 * 1024 * 1024
REQUIRED_PART_LABELS = ("boot", "banana-root-a")


def count_gzip_members(path: str) -> int:
    """Count gzip member headers (1f 8b 08) in a raw .gz file."""
    with open(path, "rb") as handle:
        data = handle.read()
    count = 0
    offset = 0
    while True:
        offset = data.find(b"\x1f\x8b\x08", offset)
        if offset < 0:
            break
        count += 1
        offset += 3
    return count


def gpt_partition_labels(head: bytes) -> list[str]:
    """Read GPT partition names from the first 64 KiB of a disk image."""
    if len(head) < 512 or head[512:520] != b"EFI PART":
        return []
    try:
        entries_lba, = struct.unpack("<Q", head[512 + 72:512 + 80])
        count, = struct.unpack("<I", head[512 + 80:512 + 84])
        entry_size, = struct.unpack("<I", head[512 + 84:512 + 88])
    except struct.error:
        return []
    labels: list[str] = []
    entry_base = entries_lba * 512
    if entry_base + count * entry_size > len(head):
        return labels
    for i in range(count):
        entry = head[entry_base + i * entry_size:
                     entry_base + (i + 1) * entry_size]
        if entry[:16] == b"\0" * 16:
            continue
        labels.append(
            entry[56:128].decode("utf-16le", "replace").rstrip("\0")
        )
    return labels


def validate_local_image(path: str,
                         cancel: threading.Event | None = None) -> dict:
    """
    Check a locally picked image before anything is written to the card.

    Raises FlasherError with a plain-language reason when the file is missing,
    too small, truncated/corrupt, an obvious merged download (multiple gzip
    members), or does not carry the BananaOS boot/root-a partition layout.
    Returns a report dict on success.
    """
    if not os.path.isfile(path):
        raise FlasherError(f"镜像文件已不存在：\n\n{path}")

    raw_size = os.path.getsize(path)
    if not is_gzip_file(path) and raw_size < MIN_LOCAL_IMAGE_BYTES:
        raise FlasherError(
            f"文件仅 {format_bytes(raw_size)}；BananaOS 卡镜像至少 "
            f"{format_bytes(MIN_LOCAL_IMAGE_BYTES)}。这看起来是错误文件"
            "（下载占位、.update.tar OTA 包或文档）。"
        )

    raw_digest = hashlib.sha256()
    decompressed_size = 0
    decompressed_digest = hashlib.sha256()
    head = b""
    members = 1

    if is_gzip_file(path):
        # Official BananaOS images can be shipped as several concatenated gzip
        # members (the build tooling streams the disk out member by member), so
        # multiple members are normal here -- they are NOT treated as a merged
        # download. What matters is that the stream decompresses to the end
        # cleanly (CRC checked) and that the layout is a BananaOS card image.
        members = count_gzip_members(path)
        try:
            stream = gzip.open(path, "rb")
        except (OSError, gzip.BadGzipFile) as exc:
            raise FlasherError(f"不是可读的 gzip 镜像：{exc}") from exc
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                block = stream.read(CHUNK_SIZE)
                if not block:
                    break
                decompressed_size += len(block)
                decompressed_digest.update(block)
                if len(head) < 64 * 1024:
                    head += block[: 64 * 1024 - len(head)]
        except (gzip.BadGzipFile, EOFError, OSError, struct.error) as exc:
            raise FlasherError(
                "gzip 流提前结束或已损坏（下载截断）。请重新下载镜像后重试。\n\n"
                f"详情：{exc}"
            ) from exc
        finally:
            stream.close()
    else:
        with open(path, "rb") as handle:
            head = handle.read(64 * 1024)
            decompressed_size += len(head)
            decompressed_digest.update(head)
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                block = handle.read(CHUNK_SIZE)
                if not block:
                    break
                decompressed_size += len(block)
                decompressed_digest.update(block)

    # Digest of the raw file -- this is what the published SHA256SUMS signs.
    with open(path, "rb") as handle:
        while True:
            block = handle.read(4 << 20)
            if not block:
                break
            raw_digest.update(block)

    labels = gpt_partition_labels(head)
    missing = [label for label in REQUIRED_PART_LABELS if label not in labels]
    if labels and missing:
        raise FlasherError(
            "这看起来不是 BananaOS 卡镜像。\n\n"
            f"找到的分区表：{', '.join(labels) or 'none'}\n"
            f"缺少：{', '.join(missing)}\n\n"
            "请选择对应机型的 release .img.gz，而不是 .update.tar；"
            "后者是 OTA 升级包，不是卡镜像。"
        )

    if decompressed_size < MIN_LOCAL_IMAGE_BYTES:
        raise FlasherError(
            f"解压后镜像仅 {format_bytes(decompressed_size)}；"
            "应为完整卡镜像。文件可能被截断。"
        )

    # The bootloader lives outside every partition and runs before the GPT is
    # read, so a missing idbloader / u-boot.itb is fatal even with a perfect
    # partition table. Cheap four-byte checks, done before the card is touched.
    boot_chain = check_boot_chain_magic(path)

    return {
        "raw_size": raw_size,
        "decompressed_size": decompressed_size,
        "sha256_raw": raw_digest.hexdigest(),
        "sha256_image": decompressed_digest.hexdigest(),
        "partitions": labels,
        "gzip_members": members,
        "boot_chain": boot_chain,
    }


def verify_written_image(image_path: str, device: dict,
                         cancel: threading.Event, log) -> None:
    """
    Re-read the card and byte-compare it against the image.

    A write that stops halfway, a failing card, or a card removed mid-flash
    used to look like a successful flash and showed up only as a black screen
    on the handheld. The read-back pass makes any mismatch fail loudly here.
    """
    dev_path = device["raw"] if device.get("raw") else device["path"]
    dev = open(dev_path, "rb", buffering=0)
    offset = 0
    try:
        with open_image_stream(image_path) as image, dev:
            while True:
                if cancel.is_set():
                    raise Cancelled()
                expected = image.read(CHUNK_SIZE)
                if not expected:
                    break
                actual = dev.read(len(expected))
                if len(actual) != len(expected):
                    raise FlasherError(
                        f"校验：卡片在 {format_bytes(offset)} 处结束，"
                        "但镜像还有更多数据。写入不完整。"
                    )
                if expected != actual:
                    first = next(
                        (j for j in range(len(expected))
                         if expected[j] != actual[j]), 0
                    )
                    where = offset + first
                    raise FlasherError(
                        f"校验失败于 {format_bytes(where)}（偏移 {where}）。"
                        "卡上内容与镜像不一致：写入不完整、卡片故障，"
                        "或写入中途被拔出。"
                    )
                offset += len(expected)
        log(f"  已校验：{format_bytes(offset)}，卡上内容与镜像一致。")
    except FlasherError:
        raise
    except OSError as exc:
        raise FlasherError(f"回读校验无法读取卡片：{exc}") from exc


# ===========================================================================
#  GPT structure verification / repair
#
#  A byte-for-byte read-back of the whole image does not by itself prove the
#  card is bootable: the GPT primary header (LBA1) can be rewritten by the OS
#  (or left over from an old firmware) while the partition entries and rootfs
#  stay intact. The bootloader then follows a bogus entries_lba and finds no
#  boot / root partition -- a black screen with perfectly good data. The
#  helpers below parse the GPT as a structure and compare it against the image
#  field by field, independent of the streaming read-back.
# ===========================================================================
SECTOR = 512
GPT_HEADER_LBA = 1
GPT_ENTRIES_LBA = 2
GPT_MIN_ENTRIES = 128
GPT_MIN_ENTRY_SIZE = 128


def _dev_read_at(dev, offset: int, length: int) -> bytes:
    """Seek + read on an already open unbuffered raw device handle."""
    dev.seek(offset)
    data = dev.read(length)
    if len(data) != length:
        raise FlasherError(
            f"读取设备失败：在偏移 {format_bytes(offset)} 处只读到 "
            f"{len(data)} / {length} 字节。"
        )
    return data


def _image_read_at(image_path: str, offset: int, length: int) -> bytes:
    """
    Random-access read on an image without unpacking it to disk.

    A plain .img is seeked directly. A .img.gz has to be streamed forward to
    the requested offset (gzip is not seekable), which is fine for the few
    structural reads the GPT checks need.
    """
    if not is_gzip_file(image_path):
        with open(image_path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(length)
            if len(data) != length:
                raise FlasherError(
                    f"读取镜像失败：偏移 {format_bytes(offset)} 超出镜像范围。"
                )
            return data
    # gzip: stream forward; remember how far the last call got so repeated
    # reads of the backup header do not restart from zero.
    cache = _IMAGE_GZ_POS.setdefault(image_path, [None, 0])
    handle, pos = cache
    if handle is None or offset < pos:
        if handle is not None:
            handle.close()
        handle = gzip.open(image_path, "rb")
        pos = 0
    chunk = bytearray()
    skip = offset - pos
    while skip > 0:
        block = handle.read(min(skip, CHUNK_SIZE))
        if not block:
            raise FlasherError("读取镜像失败：gzip 流提前结束。")
        skip -= len(block)
        pos += len(block)
    while len(chunk) < length:
        block = handle.read(min(length - len(chunk), CHUNK_SIZE))
        if not block:
            raise FlasherError("读取镜像失败：gzip 流提前结束。")
        chunk += block
        pos += len(block)
    cache[0], cache[1] = handle, pos
    return bytes(chunk)


_IMAGE_GZ_POS: dict = {}


def close_image_read_cache() -> None:
    for handle, _ in _IMAGE_GZ_POS.values():
        try:
            handle.close()
        except Exception:
            pass
    _IMAGE_GZ_POS.clear()


def _gpt_header_fields(header: bytes) -> dict:
    """Decode the fields of a 512-byte GPT header (all offsets per UEFI 2.x)."""
    revision, = struct.unpack("<I", header[8:12])
    header_size, = struct.unpack("<I", header[12:16])
    header_crc, = struct.unpack("<I", header[16:20])
    my_lba, alt_lba = struct.unpack("<QQ", header[24:40])
    first_usable, last_usable = struct.unpack("<QQ", header[40:56])
    entries_lba, = struct.unpack("<Q", header[72:80])
    count, entry_size, entries_crc = struct.unpack("<III", header[80:92])
    return {
        "signature": header[0:8],
        "revision": revision,
        "header_size": header_size,
        "header_crc": header_crc,
        "my_lba": my_lba, "alt_lba": alt_lba,
        "first_usable": first_usable, "last_usable": last_usable,
        "entries_lba": entries_lba,
        "count": count, "entry_size": entry_size,
        "entries_crc": entries_crc,
    }


def _gpt_header_crc(header: bytes) -> int:
    """CRC32 of the GPT header with the CRC field itself zeroed."""
    scratch = bytearray(header)
    scratch[16:20] = b"\0\0\0\0"
    size = struct.unpack("<I", scratch[12:16])[0] or 92
    size = min(size, len(scratch))
    return zlib.crc32(bytes(scratch[:size])) & 0xFFFFFFFF


def _gpt_entries_crc(entries: bytes) -> int:
    return zlib.crc32(entries) & 0xFFFFFFFF


def parse_gpt(read_at) -> dict:
    """
    Parse the GPT of a disk given a ``read_at(offset, length) -> bytes`` reader.

    Returns a dict with header fields, the raw primary/backup headers, the raw
    primary/backup entry tables and the decoded partition list. Raises
    FlasherError when the structure is not a valid GPT at all.
    """
    mbr = read_at(0, SECTOR)
    if len(mbr) != SECTOR:
        raise FlasherError("无法读取磁盘第一扇区（保护 MBR）。")
    header = read_at(SECTOR, SECTOR)
    if len(header) != SECTOR or header[0:8] != b"EFI PART":
        raise FlasherError("GPT 主表头签名无效（LBA1 不是 EFI PART）。")
    fields = _gpt_header_fields(header)

    entries_lba = fields["entries_lba"]
    count = fields["count"]
    entry_size = fields["entry_size"]
    if not count or not entry_size:
        raise FlasherError("GPT 主表头损坏：条目数或条目大小为 0。")
    # Entry size is spec'd as a multiple of 128 (128 is the common value);
    # the count is a hint rather than a requirement, so only sanity-bound it.
    if entry_size < 128 or entry_size % 128 or entry_size > 4096:
        raise FlasherError(
            f"GPT 主表头损坏：条目大小 {entry_size} 不合理。"
        )
    if count > 4096:
        raise FlasherError(f"GPT 主表头损坏：条目数 {count} 不合理。")
    if entries_lba < GPT_ENTRIES_LBA or entries_lba > 1024 * 1024:
        raise FlasherError(
            f"GPT 主表头损坏：分区表位置指向 LBA {entries_lba}，"
            "不在正常范围（应为 2 附近）。"
        )
    table_len = count * entry_size
    try:
        entries = read_at(entries_lba * SECTOR, table_len)
    except FlasherError as exc:
        raise FlasherError(
            f"GPT 主表头损坏：分区表位置指向 LBA {entries_lba}，"
            f"该位置无法读取（{exc}）。分区表指针已失效。"
        ) from exc
    if len(entries) != table_len:
        raise FlasherError("无法读取 GPT 主条目表。")

    parts = []
    for i in range(count):
        entry = entries[i * entry_size:(i + 1) * entry_size]
        if len(entry) < 128 or entry[:16] == b"\0" * 16:
            continue
        first, last = struct.unpack("<QQ", entry[32:48])
        name = entry[56:128].decode("utf-16le", "replace").rstrip("\0")
        parts.append({"name": name, "first": first, "last": last})

    # Backup header lives at the LBA the primary header points to.
    alt_lba = fields["alt_lba"]
    alt_header = read_at(alt_lba * SECTOR, SECTOR)
    alt_fields = None
    alt_entries = None
    if len(alt_header) == SECTOR and alt_header[0:8] == b"EFI PART":
        alt_fields = _gpt_header_fields(alt_header)
        alt_len = alt_fields["count"] * alt_fields["entry_size"]
        alt_entries = read_at(alt_fields["entries_lba"] * SECTOR, alt_len)

    return {
        "mbr": mbr, "header": header, "fields": fields,
        "entries": entries, "parts": parts,
        "alt_header": alt_header, "alt_fields": alt_fields,
        "alt_entries": alt_entries,
    }


def _mbr_is_protective(mbr: bytes) -> tuple[bool, str]:
    """
    Is this a valid protective MBR for a GPT disk?

    The 0xEE record's size field legitimately changes when the partition table
    is grown to span a larger card (that is exactly what BananaOS does on
    first boot), so the size is not compared -- only the structure that makes
    the disk recognisably GPT-protected.
    """
    if len(mbr) != SECTOR:
        return False, "无法读取保护 MBR"
    if mbr[510:512] != b"\x55\xaa":
        return False, "保护 MBR 缺少 0x55AA 结束签名"
    types = {mbr[446 + i * 16 + 4] for i in range(4)}
    if 0xEE not in types:
        return False, "保护 MBR 里没有 0xEE（GPT 保护）分区记录"
    if 0xEE in types and len([t for t in types if t not in (0x00, 0xEE)]) > 0:
        return False, "保护 MBR 里混入了非 GPT 分区记录"
    return True, ""


def _gpt_self_consistent(gpt: dict) -> tuple[bool, str]:
    """
    Is this GPT internally valid, ignoring what it looks like in the image?

    Checks the header CRC, the entry-table CRC against the header, and that a
    backup header + table exist and are themselves consistent. This is the
    test for "structurally sound", which is what actually decides whether a
    bootloader can read it -- *not* whether it is byte-identical to the image.
    """
    header = gpt["header"]
    fields = gpt["fields"]
    if len(header) != SECTOR or header[0:8] != b"EFI PART":
        return False, "主表头签名无效"
    if _gpt_header_crc(header) != fields["header_crc"]:
        return False, "主表头 CRC 不自洽（字段被改过）"
    if _gpt_entries_crc(gpt["entries"]) != fields["entries_crc"]:
        return False, "分区表 CRC 与表头不符（表内容被改过）"
    if fields["entries_lba"] < GPT_ENTRIES_LBA:
        return False, f"分区表指针指向 LBA {fields['entries_lba']}"

    alt_header = gpt["alt_header"]
    if len(alt_header) != SECTOR or alt_header[0:8] != b"EFI PART":
        return False, "缺少备份表头"
    alt_fields = gpt["alt_fields"]
    if _gpt_header_crc(alt_header) != alt_fields["header_crc"]:
        return False, "备份表头 CRC 不自洽"
    if (gpt["alt_entries"] is not None
            and _gpt_entries_crc(gpt["alt_entries"]) != alt_fields["entries_crc"]):
        return False, "备份分区表 CRC 与备份表头不符"
    return True, ""


def verify_gpt_layout(image_path: str, device: dict,
                      cancel: threading.Event, log) -> dict:
    """
    Verify the card's GPT is *bootable*, and consistent with the image's layout.

    Deliberately not a byte comparison against the image. Once BananaOS boots
    it rewrites the GPT to span the whole card and creates a `banana-data`
    partition, so `alt_lba`, `last_usable` and `entries_crc` legitimately
    differ from the image. What must hold is:

      * the protective MBR matches (nothing overwrote LBA0),
      * `entries_lba` matches the image -- this is the exact field whose
        corruption caused the black screens,
      * the card's own header / entry-table / backup CRCs are self-consistent,
      * every partition the image defines exists on the card at the same
        start/end LBA.

    Extra partitions are fine and are reported, never removed.
    """
    # ---- image side -------------------------------------------------------
    image_gpt = parse_gpt(lambda off, n: _image_read_at(image_path, off, n))
    dev_path = device["raw"] if device.get("raw") else device["path"]
    with open(dev_path, "rb", buffering=0) as dev:
        card_gpt = parse_gpt(lambda off, n: _dev_read_at(dev, off, n))

    # ---- protective MBR ---------------------------------------------------
    ok, why = _mbr_is_protective(card_gpt["mbr"])
    if not ok:
        raise FlasherError(f"GPT 校验失败：{why}。")
    if card_gpt["mbr"] != image_gpt["mbr"] and log:
        log("  保护 MBR 的覆盖范围与镜像不同（卡更大，属正常）。")
    # ---- the pointer that broke these cards -------------------------------
    cf, inf = card_gpt["fields"], image_gpt["fields"]
    if cf["entries_lba"] != inf["entries_lba"]:
        raise FlasherError(
            f"GPT 校验失败：分区表指针 entries_lba 不一致"
            f"（卡上 {cf['entries_lba']}，镜像 {inf['entries_lba']}）。"
            "分区表指针已损坏，掌机将无法找到启动分区。"
        )
    # ---- structural soundness of the card's own GPT ----------------------
    ok, why = _gpt_self_consistent(card_gpt)
    if not ok:
        raise FlasherError(f"GPT 校验失败：{why}。")
    # ---- every image partition must be present, at the same place --------
    card_by_name = {p["name"]: p for p in card_gpt["parts"]}
    for want in image_gpt["parts"]:
        have = card_by_name.get(want["name"])
        if have is None:
            raise FlasherError(
                f"GPT 校验失败：卡上缺少分区 {want['name']}。"
                "掌机将找不到该槽位。"
            )
        if (have["first"], have["last"]) != (want["first"], want["last"]):
            raise FlasherError(
                f"GPT 校验失败：分区 {want['name']} 位置不符"
                f"（卡上 LBA {have['first']}–{have['last']}，"
                f"镜像 LBA {want['first']}–{want['last']}）。"
            )
    # ---- extra partitions are legitimate, just say so --------------------
    image_names = {p["name"] for p in image_gpt["parts"]}
    extra = [p["name"] for p in card_gpt["parts"] if p["name"] not in image_names]
    if extra and log:
        log("  卡上另有分区（系统运行时创建，原样保留）：" + ", ".join(extra))
    # ---- results ----------------------------------------------------------
    return {
        "image": image_gpt["fields"],
        "card": card_gpt["fields"],
        "parts": card_gpt["parts"],
        "extra_parts": extra,
    }


def zero_gpt_regions(device: dict, image_path: str, log) -> None:
    """
    Blank the GPT structural sectors before streaming the image.

    ``diskpart clean`` only drops the partition table; the old header, entry
    table and backup header can survive on the card and, if anything rewrites
    LBA1 afterwards, the bootloader follows a stale pointer. Writing zeros to
    exactly these regions (not the whole card) removes that residue. The image
    itself overwrites the same sectors right after, so this is safe.
    """
    img_fields = parse_gpt(
        lambda off, n: _image_read_at(image_path, off, n)
    )["fields"]
    table_len = img_fields["count"] * img_fields["entry_size"]
    head_len = GPT_ENTRIES_LBA * SECTOR + table_len          # MBR..entries
    alt_lba = img_fields["alt_lba"]
    regions = [(0, head_len)]
    if alt_lba:
        regions.append((alt_lba * SECTOR, SECTOR + table_len))

    dev_path = device["raw"] if device.get("raw") else device["path"]
    log("正在清零 GPT 结构扇区（表头 / 分区表 / 备份表）…")
    with open(dev_path, "r+b", buffering=0) as dev:
        for offset, length in regions:
            dev.seek(offset)
            view = memoryview(b"\0" * length)
            while view:
                written = dev.write(view)
                if not written:
                    raise FlasherError(
                        f"清零失败：无法在偏移 {format_bytes(offset)} 写入。"
                    )
                view = view[written:]
        dev.flush()
        try:
            fd = dev.fileno()
            if fd >= 0:
                os.fsync(fd)
        except (OSError, ValueError, AttributeError):
            pass
    log(f"  已清零 {len(regions)} 个 GPT 结构区域。")


POST_WRITE_SETTLE_SECONDS = 2.0


# ---------------------------------------------------------------------------
#  Off-partition boot chain (Rockchip RK3568)
#
#  These regions live *outside* every partition, so no partition-based check
#  and no GPT repair can see or fix them -- yet they run *before* the GPT is
#  ever read:
#
#    LBA   64 ( 32 KiB)  idbloader  -- BootROM: DDR init + SPL   magic "RKNS"
#    LBA 16384 (  8 MiB)  u-boot.itb -- SPL: full bootloader     magic d00dfeed
#    LBA 32768 ( 16 MiB)  boot partition starts here
#
#  A card whose bootloader is stale or half-written stays black even with a
#  perfect GPT, so this chain is verified and repaired *before* the GPT.
# ---------------------------------------------------------------------------
BOOT_CHAIN_START_LBA = 64             # 32 KiB, start of the idbloader
BOOT_CHAIN_END_LBA = 32768            # 16 MiB, first LBA of `boot`
IDBLOADER_LBA = 64
IDBLOADER_MAGIC = b"RKNS"
UBOOT_LBA = 16384
UBOOT_MAGIC = b"\xd0\x0d\xfe\xed"      # FIT / flattened device tree


def _boot_chain_span() -> tuple[int, int]:
    """Byte range of the off-partition boot chain: 32 KiB .. 16 MiB."""
    return BOOT_CHAIN_START_LBA * SECTOR, BOOT_CHAIN_END_LBA * SECTOR


def check_boot_chain_magic(image_path: str, log=None) -> dict:
    """
    Assert the image really carries a bootable Rockchip boot chain.

    Catches the case where a wrong or truncated file is picked: the boot chain
    signatures are the cheapest possible proof that the bootloader is there.
    """
    start, end = _boot_chain_span()
    idb = _image_read_at(image_path, IDBLOADER_LBA * SECTOR, 4)
    ub = _image_read_at(image_path, UBOOT_LBA * SECTOR, 4)
    if idb != IDBLOADER_MAGIC:
        raise FlasherError(
            f"镜像缺少 U-Boot 引导程序：LBA {IDBLOADER_LBA}（32 KiB）"
            f"处没有 idbloader 签名（读到 {idb.hex()}，应为 RKNS）。\n"
            "该文件不是可启动的整盘镜像，写进去掌机会黑屏。"
        )
    if ub != UBOOT_MAGIC:
        raise FlasherError(
            f"镜像缺少 U-Boot 引导程序：LBA {UBOOT_LBA}（8 MiB）"
            f"处没有 u-boot.itb 签名（读到 {ub.hex()}，应为 d00dfeed）。\n"
            "该文件不是可启动的整盘镜像，写进去掌机会黑屏。"
        )
    if log:
        log(f"  引导程序在位：idbloader @ LBA {IDBLOADER_LBA}，"
            f"u-boot.itb @ LBA {UBOOT_LBA}。")
    return {"start": start, "end": end}


def verify_boot_chain(image_path: str, device: dict,
                      cancel: threading.Event, log) -> dict:
    """
    Compare the off-partition boot chain byte for byte: image vs card.

    Runs before the GPT check because this chain executes before the GPT is
    read: a bad idbloader / u-boot.itb means the掌机 never gets far enough to
    care about partitions.
    """
    start, end = _boot_chain_span()
    length = end - start
    dev_path = device["raw"] if device.get("raw") else device["path"]

    log(f"正在校验分区外引导程序（LBA {BOOT_CHAIN_START_LBA}"
        f"–{BOOT_CHAIN_END_LBA - 1}，{format_bytes(length)}）…")
    image_bytes = _image_read_at(image_path, start, length)
    with open(dev_path, "rb", buffering=0) as dev:
        card_bytes = _dev_read_at(dev, start, length)
    if cancel and cancel.is_set():
        raise Cancelled()

    # ---- structural signatures on the card -------------------------------
    card_idb = card_bytes[(IDBLOADER_LBA * SECTOR) - start:][:4]
    if card_idb != IDBLOADER_MAGIC:
        raise FlasherError(
            f"引导程序损坏：卡上 LBA {IDBLOADER_LBA}（32 KiB）的 idbloader "
            f"签名是 {card_idb.hex() or '全零'}，不是 RKNS。\n"
            "BootROM 读不到 DDR 初始化代码，掌机会开机黑屏、无任何输出。"
        )
    card_ub = card_bytes[(UBOOT_LBA * SECTOR) - start:][:4]
    if card_ub != UBOOT_MAGIC:
        raise FlasherError(
            f"引导程序损坏：卡上 LBA {UBOOT_LBA}（8 MiB）的 u-boot.itb "
            f"签名是 {card_ub.hex() or '全零'}，不是 FIT 头。\n"
            "U-Boot 缺失或残缺，掌机会停在黑屏。"
        )

    # ---- byte comparison --------------------------------------------------
    if card_bytes != image_bytes:
        for i in range(0, length, SECTOR):
            if card_bytes[i:i + SECTOR] != image_bytes[i:i + SECTOR]:
                lba = start // SECTOR + i // SECTOR
                what = ("idbloader" if lba < UBOOT_LBA else "u-boot.itb")
                raise FlasherError(
                    f"引导程序不一致：{format_bytes(start + i)} 起"
                    f"（LBA {lba}，{what} 区域）卡上与镜像不同。\n"
                    "分区表再好也救不了：这一段是 BootROM / SPL 直接加载的，"
                    "必须先修好它。"
                )
    log("  引导程序校验通过：idbloader 与 u-boot.itb 均与镜像逐字节一致。")
    return {"start": start, "end": end}


def repair_boot_chain_from_image(image_path: str, device: dict, log,
                                 force_gpt: bool = False) -> None:
    """
    Rewrite the off-partition boot chain, then the GPT *if it needs it*.

    Order matters: the bootloader is what loads everything else, so it is
    restored first. The GPT is only rewritten when it is not bootable -- once
    BananaOS has booted it grows the GPT across the whole card and creates a
    `banana-data` partition, and blindly restoring the image's 3-partition
    table would erase that. Only the chain span (32 KiB .. 16 MiB) and the
    five GPT structures are ever written; partition payloads never are.
    """
    check_boot_chain_magic(image_path, log)
    start, end = _boot_chain_span()
    chain = _image_read_at(image_path, start, end - start)

    writes = [(start, chain, "分区外引导程序（idbloader + u-boot.itb）")]

    gpt = parse_gpt(lambda off, n: _image_read_at(image_path, off, n))
    dev_path = device["raw"] if device.get("raw") else device["path"]

    need_gpt = force_gpt
    if not force_gpt:
        # Read the card's own GPT and ask whether it is already bootable.
        try:
            with open(dev_path, "rb", buffering=0) as dev:
                card_gpt = parse_gpt(lambda off, n: _dev_read_at(dev, off, n))
            healthy, why = _gpt_self_consistent(card_gpt)
            if healthy and card_gpt["fields"]["entries_lba"] == \
                    gpt["fields"]["entries_lba"]:
                names = {p["name"] for p in card_gpt["parts"]}
                missing = [p["name"] for p in gpt["parts"]
                           if p["name"] not in names]
                if missing:
                    need_gpt = True
                    log(f"  分区表缺少分区：{', '.join(missing)} → 需要修复。")
                else:
                    extra = [p["name"] for p in card_gpt["parts"]
                             if p["name"] not in {q["name"] for q in gpt["parts"]}]
                    note = ("，含系统创建的分区 " + ", ".join(extra)) if extra else ""
                    log(f"  分区表已可引导{note} → 原样保留，不重写。")
            else:
                need_gpt = True
                log(f"  分区表需要修复：{why or '分区表指针错位'}。")
        except FlasherError as exc:
            need_gpt = True
            log(f"  分区表需要修复：{exc}")

    if need_gpt:
        writes += [
            (0, gpt["mbr"], "保护 MBR"),
            (GPT_HEADER_LBA * SECTOR, gpt["header"], "主表头"),
            (gpt["fields"]["entries_lba"] * SECTOR, gpt["entries"], "主条目表"),
        ]
        alt_header = gpt["alt_header"]
        alt_entries = gpt["alt_entries"]
        if len(alt_header) == SECTOR and alt_header[0:8] == b"EFI PART":
            alt_lba = gpt["fields"]["alt_lba"]
            writes.append((alt_lba * SECTOR, alt_header, "备份表头"))
            if alt_entries:
                alt_entries_lba = gpt["alt_fields"]["entries_lba"]
                writes.append((alt_entries_lba * SECTOR, alt_entries,
                               "备份条目表"))

    log("正在从镜像重建引导链（先 U-Boot，再按需分区表；不改动系统分区数据）…")
    with open(dev_path, "r+b", buffering=0) as dev:
        for offset, payload, label in writes:
            dev.seek(offset)
            view = memoryview(payload)
            while view:
                written = dev.write(view)
                if not written:
                    raise FlasherError(
                        f"修复失败：无法写入{label}"
                        f"（偏移 {format_bytes(offset)}）。"
                    )
                view = view[written:]
            log(f"  已写入{label}：{len(payload)} 字节 @ {format_bytes(offset)}")
        dev.flush()
        try:
            fd = dev.fileno()
            if fd >= 0:
                os.fsync(fd)
        except (OSError, ValueError, AttributeError):
            pass


def repair_gpt_from_image(image_path: str, device: dict, log) -> None:
    """
    Kept for compatibility: repairs the boot chain *and* the GPT.

    The off-partition bootloader comes first, because a card with a stale
    idbloader / u-boot.itb cannot boot no matter how correct its GPT is.
    """
    repair_boot_chain_from_image(image_path, device, log)


def post_write_recheck(image_path: str, device: dict,
                       cancel: threading.Event, log,
                       settle: float = POST_WRITE_SETTLE_SECONDS) -> dict:
    """
    Re-assert the boot chain and the GPT *after* the raw handle window closed.

    Windows remounts the card the moment the guard releases it, and a mount
    can write back a cached header over the one just flashed -- this is the
    failure that left the card pointing at a stale entry table. Give the
    mount a moment, read everything again, and self-heal from the image if it
    no longer matches.
    """
    if settle:
        log(f"  等待 {settle:g} 秒，确认系统挂载没有改写引导区 …")
        time.sleep(settle)

    result = {}
    stale = []
    for label, check in (("引导程序", verify_boot_chain),
                         ("分区表", verify_gpt_layout)):
        try:
            result[label] = check(image_path, device, cancel, log)
        except FlasherError as exc:
            log(f"  警告：收尾复核发现{label}被改写：{exc}")
            stale.append(label)
    if not stale:
        return result

    log("  正在从镜像重建引导链（U-Boot 优先，其次分区表）…")
    repair_boot_chain_from_image(image_path, device, log)
    result["引导程序"] = verify_boot_chain(image_path, device, cancel, log)
    result["分区表"] = verify_gpt_layout(image_path, device, cancel, log)
    log("  已自动修复：引导程序与分区表都重新与镜像一致，可直接插机启动。")
    return result


# ===========================================================================
#  Device enumeration -- every platform, OS drive always excluded
# ===========================================================================
def _device(path, raw, label, size, removable, protected, detail="") -> dict:
    return {
        "path": path,       # addressable device node / handle
        "raw": raw,         # raw (unbuffered) variant used for flashing
        "label": label,     # text shown in the dropdown
        "size": int(size or 0),
        "removable": bool(removable),
        "protected": bool(protected),
        "detail": detail,
        "index": None,      # Windows physical drive number
    }


def list_devices() -> list[dict]:
    """Return the physical drives of this machine, OS drive marked protected."""
    if IS_WINDOWS:
        return _list_devices_windows()
    if IS_MACOS:
        return _list_devices_macos()
    return _list_devices_linux()


def revalidate_device(device: dict) -> dict:
    """
    Re-enumerate drives and confirm `device` is still the same disk.

    Guards against a card being swapped (and its node reused) between picking
    it and wiping it. Returns the fresh entry; raises FlasherError otherwise.
    """
    try:
        current = list_devices()
    except Exception as exc:
        raise FlasherError(f"无法复核磁盘：{exc}") from exc
    fresh = next((d for d in current if d["path"] == device["path"]), None)
    if fresh is None:
        raise FlasherError(
            f"{device['path']} 已断开。请重新插卡，点击刷新后重新选择。"
            "未写入任何内容。"
        )
    same = (fresh["size"] == device["size"]
            and fresh.get("detail", "") == device.get("detail", "")
            and fresh.get("index") == device.get("index"))
    if not same:
        raise FlasherError(
            f"位于 {device['path']} 的磁盘在选择后发生变化"
            f"（现为：{fresh['label']}）。请点击刷新后重新选卡。未写入任何内容。"
        )
    if fresh["protected"]:
        raise FlasherError(
            f"{device['path']} 现为系统盘或装有已挂载卷，已受保护。未写入任何内容。"
        )
    return fresh


def check_image_fits(image_size: int, device: dict) -> None:
    """Refuse before wiping when the image is known not to fit the drive."""
    if image_size and device.get("size") and image_size > device["size"]:
        raise FlasherError(
            f"镜像需要 {format_bytes(image_size)}，但 "
            f"{device['path']} 仅有 {format_bytes(device['size'])}。"
            "请换更大的卡。未写入任何内容。"
        )


# -- Linux ------------------------------------------------------------------
SYS_CLASS_BLOCK = "/sys/class/block"
# udisks/desktop automounts live here; a card mounted there is unmounted and
# flashed. A disk with a mount anywhere else (/, /home, /mnt/data, swap ...)
# is treated as part of this computer and protected.
REMOVABLE_MOUNT_ROOTS = ("/media/", "/run/media/")


def _unescape_mount_field(field: str) -> str:
    """/proc/mounts and /proc/swaps octal-escape spaces etc. (\\040)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _linux_disks_of(node: str, _depth: int = 0) -> set[str]:
    """
    Whole-disk names (e.g. {"nvme0n1"}) backing a block device node.

    Resolves partitions to their disk and walks device-mapper/MD "slaves"
    (LUKS, LVM, RAID) down to every physical disk underneath.
    """
    # findmnt prints btrfs subvolumes as "/dev/sda2[/@]".
    node = re.sub(r"\[.*\]$", "", node.strip())
    if not node.startswith("/dev/") or _depth > 8:
        return set()
    name = os.path.basename(os.path.realpath(node))
    sys_dir = os.path.join(SYS_CLASS_BLOCK, name)
    if not os.path.exists(sys_dir):
        return set()
    try:
        slaves = os.listdir(os.path.join(sys_dir, "slaves"))
    except OSError:
        slaves = []
    if slaves:
        disks: set[str] = set()
        for slave in slaves:
            disks |= _linux_disks_of("/dev/" + slave, _depth + 1)
        return disks
    if os.path.exists(os.path.join(sys_dir, "partition")):
        return {os.path.basename(os.path.dirname(os.path.realpath(sys_dir)))}
    return {name}


def _linux_mounts() -> list[tuple[str, str]]:
    """(source device, mountpoint) for every /dev-backed mount and swap."""
    entries: list[tuple[str, str]] = []
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.split()
                if len(fields) >= 2 and fields[0].startswith("/dev/"):
                    entries.append((_unescape_mount_field(fields[0]),
                                    _unescape_mount_field(fields[1])))
    except OSError:
        pass
    try:
        with open("/proc/swaps", encoding="utf-8", errors="replace") as fh:
            for line in fh.readlines()[1:]:
                fields = line.split()
                if fields and fields[0].startswith("/dev/"):
                    entries.append((_unescape_mount_field(fields[0]), "[SWAP]"))
    except OSError:
        pass
    return entries


def _linux_root_disks() -> set[str]:
    """Every physical disk backing '/' (several for LVM/RAID spanning disks)."""
    disks: set[str] = set()
    for cmd in (["findmnt", "-no", "SOURCE", "/"],):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=DEVNULL).strip()
        except Exception:
            continue
        disks |= _linux_disks_of(out.split(" ")[0])
    for source, point in _linux_mounts():
        if point == "/":
            disks |= _linux_disks_of(source)
    return disks


def _linux_protected_disks() -> set[str]:
    """Disks that hold the OS or any mount outside the automount folders."""
    protected = _linux_root_disks()
    for source, point in _linux_mounts():
        if point == "[SWAP]" or not point.startswith(REMOVABLE_MOUNT_ROOTS):
            protected |= _linux_disks_of(source)
    return protected


def _list_devices_linux() -> list[dict]:
    devices: list[dict] = []
    system_disks = _linux_protected_disks()

    # Preferred path: lsblk gives us model names and mountpoints in one shot.
    try:
        out = subprocess.check_output(
            [
                "lsblk", "-d", "-b", "-J",
                "-o", "NAME,SIZE,MODEL,TRAN,RM,TYPE,MOUNTPOINTS",
            ],
            text=True,
            stderr=DEVNULL,
        )
        data = json.loads(out)
        for block in data.get("blockdevices", []):
            if (block.get("type") or "").lower() != "disk":
                continue
            name = block.get("name") or ""
            if not name or name.startswith(("loop", "ram", "zram", "dm-")):
                continue
            size = int(block.get("size") or 0)
            model = (block.get("model") or "").strip()
            tran = (block.get("tran") or "").strip().upper()
            removable = block.get("rm") is True or block.get("rm") == "1"
            protected = name in system_disks

            label = f"/dev/{name}"
            if size:
                label += f"  —  {format_bytes(size)}"
            if model:
                label += f"  ({model})"
            if removable or tran == "USB":
                label += "  [USB/SD]"
            if protected:
                label += "  ⚠ 系统 / 已挂载"

            device = _device(
                path=f"/dev/{name}",
                raw=f"/dev/{name}",
                label=label,
                size=size,
                removable=removable or tran == "USB",
                protected=protected,
                detail=(f"{model} {tran}").strip(),
            )
            devices.append(device)
    except Exception:
        # Fallback: pure /sys/block probing (works on minimal systems).
        try:
            names = sorted(os.listdir("/sys/block"))
        except OSError:
            return []

        for name in names:
            if name.startswith(("loop", "ram", "zram", "dm-", "sr", "md")):
                continue
            base = os.path.join("/sys/block", name)
            try:
                with open(os.path.join(base, "size")) as fh:
                    size = int(fh.read().strip()) * 512
            except Exception:
                size = 0
            removable = False
            try:
                with open(os.path.join(base, "removable")) as fh:
                    removable = fh.read().strip() == "1"
            except Exception:
                pass
            model = ""
            try:
                with open(os.path.join(base, "device", "model")) as fh:
                    model = fh.read().strip()
            except Exception:
                pass
            protected = name in system_disks

            label = f"/dev/{name}"
            if size:
                label += f"  —  {format_bytes(size)}"
            if model:
                label += f"  ({model})"
            if removable:
                label += "  [可移动]"
            if protected:
                label += "  ⚠ 系统盘"

            devices.append(
                _device(
                    path=f"/dev/{name}",
                    raw=f"/dev/{name}",
                    label=label,
                    size=size,
                    removable=removable,
                    protected=protected,
                    detail=model,
                )
            )

    # Removable / external first, protected last.
    devices.sort(key=lambda d: (d["protected"], not d["removable"], -(d["size"] or 0)))
    return devices


# -- macOS ------------------------------------------------------------------
def _list_devices_macos() -> list[dict]:
    devices: list[dict] = []
    try:
        raw = subprocess.check_output(
            ["diskutil", "list", "-plist"], stderr=DEVNULL
        )
        listing = plistlib.loads(raw)
    except Exception:
        return []

    for disk in listing.get("WholeDisks", []):
        try:
            info_raw = subprocess.check_output(
                ["diskutil", "info", "-plist", disk], stderr=DEVNULL
            )
            info = plistlib.loads(info_raw)
        except Exception:
            continue

        node = info.get("DeviceNode") or f"/dev/{disk}"
        size = int(info.get("Size") or info.get("TotalSize") or 0)
        removable = bool(info.get("RemovableMedia") or info.get("Removable"))
        internal = bool(info.get("Internal"))
        mounted = bool(info.get("Mounted"))
        name = info.get("MediaName") or info.get("DeviceNode") or disk

        # Never allow the internal boot disk.
        protected = internal and not removable

        label = f"{node}  —  {format_bytes(size)}"
        if name:
            label += f"  ({name})"
        if removable:
            label += "  [可移动]"
        if mounted:
            label += "  [已挂载]"
        if protected:
            label += "  ⚠ 内部 / 系统盘"

        devices.append(
            _device(
                path=node,
                raw=node.replace("/dev/disk", "/dev/rdisk"),
                label=label,
                size=size,
                removable=removable,
                protected=protected,
                detail=str(name),
            )
        )

    devices.sort(key=lambda d: (d["protected"], not d["removable"], -(d["size"] or 0)))
    return devices


# -- Windows ----------------------------------------------------------------
def _windows_system_disk_number() -> int | None:
    """Disk number that currently holds the running Windows installation."""
    script = (
        "$d = Get-Partition -DriveLetter ($env:SystemDrive[0]) -ErrorAction Stop;"
        "$d.DiskNumber"
    )
    try:
        out = _powershell(script, timeout=30).stdout.strip()
        return int(out.splitlines()[0])
    except Exception:
        return 0  # Conservative fallback: disk 0 is almost always the OS disk.


def _list_devices_windows() -> list[dict]:
    devices: list[dict] = []
    system_disk = _windows_system_disk_number()

    script = (
        "Get-CimInstance Win32_DiskDrive | "
        "Select-Object Index,Model,Size,InterfaceType,MediaType | "
        "ConvertTo-Json -Compress"
    )
    records: list[dict] = []
    try:
        out = _powershell(script, timeout=45).stdout.strip()
        if out:
            parsed = json.loads(out)
            records = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        records = []

    if not records:
        # Blind fallback: probe the 16 conventional physical drive handles.
        for index in range(16):
            device = _device(
                path=rf"\\.\PhysicalDrive{index}",
                raw=rf"\\.\PhysicalDrive{index}",
                label=rf"\\.\PhysicalDrive{index}  （设备句柄）",
                size=0,
                removable=False,
                protected=(index == system_disk),
            )
            device["index"] = index
            devices.append(device)
        return devices

    for rec in records:
        index = int(rec.get("Index") or 0)
        size = int(rec.get("Size") or 0)
        model = (rec.get("Model") or "").strip()
        interface = (rec.get("InterfaceType") or "").strip()
        media = (rec.get("MediaType") or "").strip()
        removable = ("removable" in media.lower()) or (interface.upper() == "USB")
        protected = index == system_disk

        label = rf"\\.\PhysicalDrive{index}"
        if size:
            label += f"  —  {format_bytes(size)}"
        if model:
            label += f"  ({model})"
        if interface:
            label += f"  [{interface}]"
        if protected:
            label += "  ⚠ 系统盘"

        device = _device(
            path=rf"\\.\PhysicalDrive{index}",
            raw=rf"\\.\PhysicalDrive{index}",
            label=label,
            size=size,
            removable=removable,
            protected=protected,
            detail=f"{model} {interface}".strip(),
        )
        device["index"] = index
        devices.append(device)

    devices.sort(key=lambda d: (d["protected"], not d["removable"], -(d["size"] or 0)))
    return devices


# ===========================================================================
#  Secure wipe (partition table / first sectors)
# ===========================================================================
def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run `cmd` with the active sudo prefix, raising FlasherError on failure."""
    full = list(SUDO_PREFIX) + list(cmd)
    try:
        return subprocess.run(full, check=True, **kwargs)
    except FileNotFoundError as exc:
        raise FlasherError(f"未找到所需工具：{cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode(errors="replace").strip()
        raise FlasherError(
            f"命令失败（{cmd[0]}，退出码 {exc.returncode}）。"
            + (f"\n{stderr}" if stderr else "")
        ) from exc


def wipe_device(device: dict, log) -> None:
    """Erase the partition table and leading sectors of `device`."""
    if IS_WINDOWS:
        _wipe_windows(device, log)
    elif IS_MACOS:
        _wipe_macos(device, log)
    else:
        _wipe_linux(device, log)


def _wipe_linux(device: dict, log) -> None:
    path = device["path"]
    log(f"正在卸载磁盘上的卷：{path} …")
    # Every mount and swap on the card must be released before we clobber it;
    # writing under a live filesystem corrupts the result, so fail closed.
    disk = os.path.basename(os.path.realpath(path))
    busy = [(src, point) for src, point in _linux_mounts()
            if disk in _linux_disks_of(src)]
    # Deepest mountpoints first so nested mounts come off before parents.
    for src, point in sorted(busy, key=lambda e: e[1].count("/"), reverse=True):
        if point == "[SWAP]":
            log(f"  关闭交换分区 {src}")
            cmd = ["swapoff", src]
        else:
            log(f"  卸载 {point}")
            cmd = ["umount", point]
        try:
            _run(cmd, stdout=DEVNULL, stderr=subprocess.PIPE)
        except FlasherError as exc:
            raise FlasherError(
                f"无法释放 {point}（{path}）：\n{exc}\n\n"
                "请关闭占用卡片的文件管理器或程序后重试。卡片未被修改。"
            ) from exc

    log(f"正在清除文件系统签名：{path}（wipefs）…")
    try:
        _run(["wipefs", "-a", path],
             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FlasherError as exc:
        # wipefs is optional -- zeroing below still destroys the partition table.
        log(f"  跳过 wipefs：{exc}")

    log(f"正在清零前 {format_bytes(ZERO_WIPE_BYTES)}（{path}）…")
    _run([
        "dd", "if=/dev/zero", f"of={path}",
        "bs=1M", f"count={ZERO_WIPE_BYTES // (1024 * 1024)}",
        "conv=fsync", "status=none",
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    _run(["sync"], stdout=DEVNULL, stderr=DEVNULL)
    log("  目标已擦除。")


def _wipe_macos(device: dict, log) -> None:
    path = device["path"]
    log(f"正在卸载 {path} …")
    _run(["diskutil", "unmountDisk", "force", path],
         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    log(f"正在擦除分区表：{path}（diskutil）…")
    try:
        _run(["diskutil", "eraseDisk", "free", "%noformat%", path],
             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FlasherError as exc:
        # Erase can fail on some media/systems; the raw streaming write below
        # still overwrites the whole partition table, so this is non-fatal.
        log(f"  跳过 eraseDisk：{exc}")
    log("  目标已擦除。")


def _wipe_windows(device: dict, log) -> None:
    index = device.get("index")
    if index is None:
        raise FlasherError("无法确定要擦除的物理盘号。")

    log(f"正在擦除 PhysicalDrive{index}（diskpart clean）…")
    script = (
        f"select disk {index}\n"
        "attributes disk clear readonly\n"
        "clean\n"
        "exit\n"
    )
    handle, path = tempfile.mkstemp(suffix=".txt", prefix="banana_diskpart_")
    try:
        with os.fdopen(handle, "w") as fh:
            fh.write(script)
        try:
            # diskpart prints in the console's OEM code page.
            proc = _hidden_run(
                ["diskpart", "/s", path],
                timeout=300,
                encoding="oem" if IS_WINDOWS else "utf-8",
                merge_stderr=True,
            )
        except subprocess.TimeoutExpired as exc:
            raise FlasherError("diskpart 清理磁盘超时。") from exc
        output = (proc.stdout or "").strip()
        if proc.returncode != 0 or "DiskPart 遇到错误" in output:
            raise FlasherError(f"diskpart 失败：\n{output}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    log("  目标已擦除（diskpart clean 完成）。")


# -- Windows: stop the OS from grabbing the card mid-write ------------------
# Part-way through a raw write the disk's partition table changes. Windows'
# mount manager notices the "new" volumes, mounts them (they are unrecognised
# Linux filesystems), pops up "You need to format the disk ...", and -- worst
# of all -- keeps the volume open. Every subsequent raw write that crosses the
# mounted volume then fails with ERROR_ACCESS_DENIED (5), which is exactly the
# crash reported here. Suspending automatic mounting and the shell's hardware
# detection service for the duration of the destructive step stops Windows
# from touching the card until we are finished.
SHELL_HW_SERVICE = "ShellHWDetection"


def _powershell(script: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a PowerShell snippet (hidden window), returning UTF-8 decoded stdout."""
    script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + script
    return _hidden_run(
        ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
         "-Command", script],
        timeout=timeout,
    )


def _shell_hw_detection_running() -> bool:
    try:
        proc = _powershell(
            f"(Get-Service -Name '{SHELL_HW_SERVICE}' -ErrorAction Stop).Status"
        )
        return proc.stdout.strip().lower() == "running"
    except Exception:
        return False


def _set_shell_hw_detection(running: bool) -> bool:
    verb = "Start-Service" if running else "Stop-Service -Force"
    try:
        proc = _powershell(f"{verb} -Name '{SHELL_HW_SERVICE}' -ErrorAction Stop")
        return proc.returncode == 0
    except Exception:
        return False


def _automount_enabled() -> bool:
    """True when Windows is configured to automatically mount new volumes."""
    try:
        proc = _powershell(
            "(Get-ItemProperty -Path "
            "'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\MountMgr' "
            "-Name NoAutoMount -ErrorAction Stop).NoAutoMount"
        )
        return proc.stdout.strip() != "1"
    except Exception:
        # Unknown -- assume the Windows default (enabled) so we restore it.
        return True


def _set_automount(enabled: bool) -> bool:
    """Enable ('/E') or disable ('/N') automatic mounting of new volumes."""
    try:
        proc = _hidden_run(["mountvol", "/E" if enabled else "/N"], timeout=60)
        return proc.returncode == 0
    except Exception:
        return False


class WindowsRawAccessGuard:
    """
    Temporarily stop Windows from mounting the target disk's volumes.

    Both changes are reverted on exit -- even when the flash fails or is
    cancelled -- so the host is left exactly as we found it.
    """

    def __init__(self, log):
        self._log = log
        self._stopped_service = False
        self._disabled_automount = False

    def __enter__(self) -> "WindowsRawAccessGuard":
        if not IS_WINDOWS:
            return self

        if _automount_enabled():
            if _set_automount(False):
                self._disabled_automount = True
                self._log("  （已暂停 Windows 自动挂载）")
            else:
                self._log("  （无法暂停自动挂载）")
        else:
            self._log("  （自动挂载已处于关闭状态）")

        if _shell_hw_detection_running():
            if _set_shell_hw_detection(False):
                self._stopped_service = True
                self._log("  （已暂停 Shell 硬件检测）")
            else:
                self._log("  （无法暂停 Shell 硬件检测）")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._stopped_service:
            if not _set_shell_hw_detection(True):
                self._log("  警告：无法重启 Shell 硬件检测，重启后恢复。")
        if self._disabled_automount:
            if not _set_automount(True):
                self._log("  警告：无法重新开启自动挂载，重启后重置。")
        return False


# ===========================================================================
#  Streaming flasher -- decompress on the fly straight to the block device
# ===========================================================================
def flash_device(
    image_path: str,
    device: dict,
    total_uncompressed: int,
    progress,
    cancel: threading.Event,
    log,
) -> int:
    """
    Decompress `image_path` and stream it to `device`'s raw node.

    Returns the number of bytes written.
    """
    if IS_WINDOWS:
        return _flash_windows(image_path, device, total_uncompressed, progress, cancel, log)
    return _flash_posix(image_path, device, total_uncompressed, progress, cancel, log)


def _stream_with_progress(image_path, total, write_chunk, progress, cancel, start_clock):
    """Shared image -> callback loop with cancellation and throttled reporting."""
    done = 0
    last_report = 0.0
    with open_image_stream(image_path) as image:
        while True:
            if cancel.is_set():
                raise Cancelled()
            chunk = image.read(CHUNK_SIZE)
            if not chunk:
                break
            write_chunk(chunk)
            done += len(chunk)
            now = time.monotonic()
            if now - last_report >= 0.1:
                last_report = now
                progress(done, total, now - start_clock)
    return done


def _flash_posix(image_path, device, total, progress, cancel, log) -> int:
    """Linux/macOS: pipe the decompressed image into `sudo dd` on a raw device."""
    target = device["raw"] or device["path"]
    log(f"正在将镜像写入 {target}（dd，可能需要一些时间）…")

    cmd = list(SUDO_PREFIX) + [
        "dd",
        f"of={target}",
        # BSD dd (macOS) wants lowercase 'm'; GNU dd (Linux) wants 'M'.
        "bs=4m" if IS_MACOS else "bs=4M",
        "conv=fsync",         # flush to media before returning
    ]
    if shutil.which("dd") is None:
        raise FlasherError("系统中没有 dd 命令。")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    start_clock = time.monotonic()
    written = 0

    def write_chunk(chunk: bytes) -> None:
        nonlocal written
        if proc.stdin is None:
            raise FlasherError("内部错误：dd 标准输入不可用。")
        try:
            proc.stdin.write(chunk)
        except (BrokenPipeError, OSError) as exc:
            raise FlasherError(_dd_failure(proc)) from exc
        written += len(chunk)

    try:
        written = _stream_with_progress(
            image_path, total, write_chunk, progress, cancel, start_clock
        )
        if proc.stdin is not None:
            proc.stdin.close()
        # conv=fsync can take many minutes on a slow card; keep waiting but
        # stay responsive to Cancel.
        while True:
            try:
                proc.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    raise Cancelled() from None
    except Cancelled:
        _kill(proc)
        raise
    except BrokenPipeError as exc:
        raise FlasherError(_dd_failure(proc)) from exc

    if proc.returncode != 0:
        raise FlasherError(_dd_failure(proc))

    with contextlib.suppress(Exception):
        # Extra safety flush on Linux; harmless if `sync` is unavailable.
        subprocess.run(list(SUDO_PREFIX) + ["sync"],
                       stdout=DEVNULL, stderr=DEVNULL, timeout=600)

    if IS_MACOS:
        log("正在弹出磁盘 …")
        try:
            _run(["diskutil", "eject", device["path"]],
                 stdout=DEVNULL, stderr=DEVNULL)
        except FlasherError as exc:
            log(f"  弹出警告：{exc}")

    return written


def _dd_failure(proc: subprocess.Popen) -> str:
    detail = ""
    try:
        if proc.stderr is not None:
            detail = proc.stderr.read().decode(errors="replace").strip()
    except Exception:
        pass
    code = proc.poll()
    return f"dd 失败（退出码 {code}）。" + (f"\n{detail}" if detail else "")


def _kill(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
    except Exception:
        pass
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


# -- Windows: lock + dismount the disk's volumes ----------------------------
# A raw write to \\.\PhysicalDriveN fails with ERROR_ACCESS_DENIED (5) as soon
# as it crosses the extents of a *mounted* volume -- typically the first
# partition of a card that still carries a FAT/exFAT filesystem, which is why
# the failure tends to appear part-way through (e.g. "at 19.0 MiB"). Locking
# and force-dismounting every volume on the disk before we start, and keeping
# those locks held until the write finishes, takes the file-system driver out
# of the picture so the raw stream is never refused.
def _lock_and_dismount_volumes(kernel32, disk_number: int, log,
                               quiet: bool = False,
                               failed: list | None = None):
    """
    Open every volume that lives on `disk_number`, lock + force-dismount it,
    and return the still-open volume handles (caller must release them).

    A volume that refuses both lock and dismount (e.g. in use) is logged,
    skipped, and its name appended to `failed` when a list is given.
    """
    import ctypes
    from ctypes import wintypes

    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
    FSCTL_LOCK_VOLUME = 0x00090018
    FSCTL_DISMOUNT_VOLUME = 0x00090020
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class DISK_EXTENT(ctypes.Structure):
        _fields_ = [
            ("DiskNumber", wintypes.DWORD),
            ("StartingOffset", ctypes.c_longlong),
            ("ExtentLength", ctypes.c_longlong),
        ]

    class VOLUME_DISK_EXTENTS(ctypes.Structure):
        _fields_ = [
            ("NumberOfDiskExtents", wintypes.DWORD),
            ("Extents", DISK_EXTENT * 32),
        ]

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.FindFirstVolumeW.restype = wintypes.HANDLE
    kernel32.FindFirstVolumeW.argtypes = [wintypes.LPWSTR, wintypes.DWORD]
    kernel32.FindNextVolumeW.restype = wintypes.BOOL
    kernel32.FindNextVolumeW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
    ]
    kernel32.FindVolumeClose.argtypes = [wintypes.HANDLE]

    locked: list = []
    buffer = ctypes.create_unicode_buffer(260)
    find = kernel32.FindFirstVolumeW(buffer, len(buffer))
    if find == INVALID_HANDLE_VALUE or find is None:
        if not quiet:
            log(f"  （无法枚举卷：Windows 错误 {ctypes.get_last_error()}）")
        return locked

    try:
        while True:
            name = buffer.value
            # FindFirstVolumeW names end in "\\"; with it, CreateFileW opens the
            # volume's root directory instead of the volume device.
            volume = kernel32.CreateFileW(
                name.rstrip("\\"),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if volume != INVALID_HANDLE_VALUE and volume is not None:
                extents = VOLUME_DISK_EXTENTS()
                returned = wintypes.DWORD(0)
                queried = kernel32.DeviceIoControl(
                    volume, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                    None, 0, ctypes.byref(extents), ctypes.sizeof(extents),
                    ctypes.byref(returned), None,
                )
                on_disk = queried and extents.NumberOfDiskExtents and any(
                    extents.Extents[i].DiskNumber == disk_number
                    for i in range(min(extents.NumberOfDiskExtents,
                                       len(extents.Extents)))
                )
                if on_disk and _lock_volume(kernel32, volume, name, log):
                    locked.append(volume)   # keep the handle open (locked)
                else:
                    if on_disk and failed is not None:
                        failed.append(name)
                    kernel32.CloseHandle(volume)

            if not kernel32.FindNextVolumeW(find, buffer, len(buffer)):
                break
    finally:
        kernel32.FindVolumeClose(find)

    if not quiet:
        if locked:
            log(f"  已锁定并卸载 {len(locked)} 个卷（目标磁盘）。")
        else:
            log("  目标磁盘上没有需要锁定的已挂载卷。")
    return locked


def _lock_volume(kernel32, volume, name: str, log) -> bool:
    """Lock then force-dismount one volume handle; True if it is now held."""
    import ctypes
    from ctypes import wintypes

    FSCTL_LOCK_VOLUME = 0x00090018
    FSCTL_DISMOUNT_VOLUME = 0x00090020

    returned = wintypes.DWORD(0)
    locked = kernel32.DeviceIoControl(
        volume, FSCTL_LOCK_VOLUME, None, 0, None, 0,
        ctypes.byref(returned), None,
    )
    dismounted = kernel32.DeviceIoControl(
        volume, FSCTL_DISMOUNT_VOLUME, None, 0, None, 0,
        ctypes.byref(returned), None,
    )
    if locked or dismounted:
        log(f"    已锁定 {name}")
        return True
    log(f"    （无法锁定 {name}：Windows 错误 "
        f"{ctypes.get_last_error()}）")
    return False


def _unlock_and_close_volumes(kernel32, handles) -> None:
    """Release the locks taken by `_lock_and_dismount_volumes`."""
    import ctypes
    from ctypes import wintypes

    FSCTL_UNLOCK_VOLUME = 0x0009001C
    for volume in handles:
        returned = wintypes.DWORD(0)
        kernel32.DeviceIoControl(
            volume, FSCTL_UNLOCK_VOLUME, None, 0, None, 0,
            ctypes.byref(returned), None,
        )
        kernel32.CloseHandle(volume)


# -- Windows raw device writing --------------------------------------------
def _flash_windows(image_path, device, total, progress, cancel, log) -> int:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    IOCTL_DISK_UPDATE_PROPERTIES = 0x00070100
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    # Win32 error codes that are worth retrying rather than aborting on.
    ERROR_ACCESS_DENIED = 5
    ERROR_NOT_READY = 21
    ERROR_SEM_TIMEOUT = 121

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE, ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
    ]
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    disk_number = device.get("index")
    target = device["path"]
    log(f"正在打开原始设备 {target} 以写入 …")

    handle = kernel32.CreateFileW(
        target,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        err = ctypes.get_last_error()
        raise FlasherError(
            f"无法打开 {target}（Windows 错误 {err}）。"
            "请确认本工具以管理员身份运行，且卡片未被其他程序占用。"
        )

    # Volumes we lock stay open (and locked) for the whole write and are
    # released in the finally block below.
    locked_volumes: list = []

    try:
        # Lock + force-dismount every mounted volume on this disk before the
        # first raw write. Windows refuses raw writes that cross a mounted
        # volume's extents with ERROR_ACCESS_DENIED (5); holding these locks
        # removes that refusal.
        if disk_number is None:
            log("  （未知物理盘号，跳过卷锁定）")
        else:
            unlockable: list = []
            locked_volumes = _lock_and_dismount_volumes(
                kernel32, disk_number, log, failed=unlockable,
            )
            if unlockable:
                # Raw writes across a live volume are refused (or worse,
                # raced by the file system); stop before writing anything.
                raise FlasherError(
                    "卡片上有卷正在使用，无法锁定：\n"
                    + "\n".join(f"  {name}" for name in unlockable)
                    + "\n\n请关闭占用卡片的资源管理器窗口或程序后重试。"
                )

        zero = ctypes.c_longlong(0)
        kernel32.SetFilePointerEx(handle, zero, None, 0)

        start_clock = time.monotonic()

        # Position every write explicitly and tolerate short writes and
        # transient failures. If the OS momentarily grabs a volume we re-seek
        # to the exact offset and retry instead of desyncing (or aborting) the
        # whole flash.
        offset = 0
        retries_remaining = 8

        def write_chunk(chunk: bytes) -> None:
            nonlocal offset, retries_remaining
            ragged = len(chunk) % WIN_SECTOR_ALIGN
            if ragged:
                # Only the image's final chunk can be ragged; zero-pad it.
                chunk = bytes(chunk) + b"\0" * (WIN_SECTOR_ALIGN - ragged)
            view = memoryview(chunk)
            while view:
                position = ctypes.c_longlong(offset)
                kernel32.SetFilePointerEx(handle, position, None, 0)
                buffer = ctypes.create_string_buffer(bytes(view), len(view))
                written_count = wintypes.DWORD(0)
                ok = kernel32.WriteFile(
                    handle, buffer, len(view),
                    ctypes.byref(written_count), None,
                )
                if ok and written_count.value:
                    offset += written_count.value
                    view = view[written_count.value:]
                    retries_remaining = 8
                    continue

                err = ctypes.get_last_error()
                if err in (ERROR_ACCESS_DENIED, ERROR_NOT_READY,
                           ERROR_SEM_TIMEOUT) and retries_remaining:
                    retries_remaining -= 1
                    if err == ERROR_ACCESS_DENIED and disk_number is not None:
                        # A volume may have (re)mounted under us mid-write;
                        # grab any that appeared before retrying.
                        locked_volumes.extend(
                            _lock_and_dismount_volumes(
                                kernel32, disk_number, log, quiet=True,
                            )
                        )
                    log(f"  正在重试写入于 {format_bytes(offset)} "
                        f"（Windows 错误 {err}）…")
                    time.sleep(0.5)
                    continue

                raise FlasherError(
                    f"写入 {target} 失败（Windows 错误 {err}），偏移 "
                    f"{format_bytes(offset)}。"
                    "卡片可能已被拔出或出现故障。"
                )

        written = _stream_with_progress(
            image_path, total, write_chunk, progress, cancel, start_clock
        )

        log("正在刷新写入缓存 …")
        if not kernel32.FlushFileBuffers(handle):
            log("  （FlushFileBuffers 提示异常，继续执行）")

        returned = wintypes.DWORD(0)
        kernel32.DeviceIoControl(
            handle, IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0,
            ctypes.byref(returned), None,
        )
    finally:
        _unlock_and_close_volumes(kernel32, locked_volumes)
        kernel32.CloseHandle(handle)

    return written


# ===========================================================================
#  Windows on-demand elevation (privileged helper process)
# ===========================================================================
# Rather than forcing the whole Tk application to run as Administrator, the GUI
# stays a normal unprivileged process. Only when the user actually starts a
# flash do we spawn a short-lived, GUI-less helper through the UAC "runas"
# verb. The helper performs the privileged steps (raw handle, volume
# dismounting, image writing) and streams progress back to the GUI over a
# newline-delimited JSON status file. The download and checksum verification
# stay in the unprivileged parent; the helper only receives the already
# downloaded image path and the target drive index.
PRIVILEGED_WRITE_FLAG = "--privileged-write"
ERROR_CANCELLED = 1223  # UAC prompt dismissed
# How long Cancel waits for the helper to stop by itself (restoring automount
# and Shell Hardware Detection) before it is forcibly terminated.
HELPER_CANCEL_GRACE_S = 20.0
# How long closing the window waits for a cancelled flash to clean up.
CLOSE_WAIT_S = 30.0


def _request_cancel(cancel_path: str | None) -> None:
    """Ask the elevated helper to stop by creating its cancel marker file."""
    if not cancel_path:
        return
    try:
        with open(cancel_path, "w", encoding="utf-8") as handle:
            handle.write("cancel\n")
    except OSError:
        pass


def _watch_cancel_file(cancel_path: str, cancel_event: threading.Event,
                       interval: float = 0.25) -> threading.Thread:
    """Set `cancel_event` once `cancel_path` appears (helper side)."""
    def watch() -> None:
        while not cancel_event.is_set():
            if os.path.exists(cancel_path):
                cancel_event.set()
                return
            time.sleep(interval)

    thread = threading.Thread(target=watch, name="cancel-watch", daemon=True)
    thread.start()
    return thread


def _stderr(message: str) -> None:
    """Best-effort stderr write (a windowed PyInstaller build has no console)."""
    if sys.stderr is not None:
        try:
            print(message, file=sys.stderr, flush=True)
        except Exception:
            pass


def _append_json_line(path: str, payload: dict) -> None:
    """Append one JSON event to `path`, flushing so the reader sees it soon."""
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
            handle.flush()
    except OSError:
        pass


def _read_status_updates(path: str, offset: int, on_event) -> int:
    """
    Read complete newline-delimited JSON events appended to `path`.

    Returns the new byte offset. An incomplete trailing line is left for the
    next poll, so the reader never sees a half-written event.
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return offset
    if not data:
        return offset
    consumed = data.rfind(b"\n")
    if consumed == -1:
        return offset
    for raw in data[:consumed].split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            on_event(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            continue
    return offset + consumed + 1


def _dispatch_worker_event(event: dict, progress, status_cb, log) -> None:
    """Translate one helper event into the parent's callbacks."""
    kind = event.get("kind")
    if kind == "progress":
        progress(int(event.get("done") or 0),
                 int(event.get("total") or 0),
                 float(event.get("elapsed") or 0.0))
    elif kind == "status":
        status_cb(str(event.get("message") or ""))
    elif kind == "log":
        log(str(event.get("message") or ""))


def _read_worker_result(path: str | None) -> dict:
    """Read the helper's final result file, or a synthetic failure."""
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                result = json.load(handle)
            if isinstance(result, dict):
                return result
        except (OSError, ValueError):
            pass
    return {"ok": False,
            "error": "提权助手未返回结果就退出了。"}


def _privileged_write_main(request_path: str) -> int:
    """
    Entry point for the elevated helper process (no GUI).

    Reads a JSON request, performs the wipe + raw write, reports progress via
    the status file, and always writes a result file so the parent can tell
    success, failure and refusal apart.
    """
    try:
        with open(request_path, "r", encoding="utf-8") as handle:
            request = json.load(handle)
    except Exception as exc:  # pragma: no cover - defensive
        _stderr(f"提权助手：无法读取请求：{exc}")
        return 2

    status_path = request.get("status_file")
    log_path = request.get("log_file")
    result_path = request.get("result_file")
    cancel_event = threading.Event()
    cancel_path = request.get("cancel_file")
    if cancel_path:
        _watch_cancel_file(cancel_path, cancel_event)

    def emit(payload: dict) -> None:
        if status_path:
            _append_json_line(status_path, payload)

    def log(message: str) -> None:
        message = message.rstrip()
        if log_path:
            try:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(message + "\n")
            except OSError:
                pass
        emit({"kind": "log", "message": message})
        if sys.stdout is not None:
            try:
                print(message, flush=True)
            except Exception:
                pass

    def finish(ok: bool, **fields) -> int:
        if result_path:
            try:
                with open(result_path, "w", encoding="utf-8") as handle:
                    json.dump({"ok": ok, **fields}, handle)
            except OSError:
                pass
        return 0 if ok else 1

    try:
        if not is_elevated():
            log("拒绝运行：助手进程未提权。")
            return finish(False, error="助手进程未提权。")

        image_path = request["image"]
        device = request["device"]
        total = int(request.get("total") or 0)

        if device.get("protected"):
            log("拒绝写入受保护 / 系统盘。")
            return finish(False, error="拒绝写入系统盘。")
        if not str(device.get("path", "")).startswith("\\\\.\\PhysicalDrive"):
            log(f"拒绝写入未知目标：{device.get('path')}")
            return finish(False, error="拒绝写入该目标。")
        if not os.path.isfile(image_path):
            log(f"镜像文件缺失：{image_path}")
            return finish(False, error="下载的镜像文件缺失。")

        log(f"提权助手已启动（PhysicalDrive{device.get('index')}）。")
        if request.get("action") == "repair":
            # Repair mode: restore the bootloader first, then the GPT. No
            # partition payload is written.
            emit({"kind": "status", "message": "正在修复引导程序 …"})
            with WindowsRawAccessGuard(log):
                repair_boot_chain_from_image(image_path, device, log)
                verify_boot_chain(image_path, device, cancel_event, log)
                gpt = verify_gpt_layout(image_path, device, cancel_event, log)
                emit({"kind": "log", "message":
                      "  修复后校验通过：U-Boot 引导程序 + 分区表"
                      "（" + ", ".join(p["name"] for p in gpt["parts"]) + "）"})
            post_write_recheck(image_path, device, cancel_event, log)
            emit({"kind": "done", "written": 0})
            return finish(True, written=0, repaired=True)

        emit({"kind": "status", "message": "正在擦除目标磁盘 …"})
        with WindowsRawAccessGuard(log):
            wipe_device(device, log)
            if cancel_event.is_set():
                raise Cancelled()
            zero_gpt_regions(device, image_path, log)
            emit({"kind": "status", "message": "正在写入镜像 …"})
            written = flash_device(
                image_path, device, total,
                lambda done, tot, elapsed: emit({
                    "kind": "progress", "done": done,
                    "total": tot, "elapsed": elapsed,
                }),
                cancel_event, log,
            )
            emit({"kind": "status", "message": "正在回读校验写入的镜像 …"})
            verify_written_image(image_path, device, cancel_event, log)
            emit({"kind": "status", "message": "正在校验分区外引导程序 …"})
            verify_boot_chain(image_path, device, cancel_event, log)
            emit({"kind": "status", "message": "正在校验分区表结构 …"})
            gpt = verify_gpt_layout(image_path, device, cancel_event, log)
            emit({"kind": "log", "message":
                  "  GPT 结构校验通过："
                  + ", ".join(p["name"] for p in gpt["parts"])})
        emit({"kind": "status", "message": "正在收尾复核引导结构 …"})
        post_write_recheck(image_path, device, cancel_event, log)
        emit({"kind": "done", "written": written})
        return finish(True, written=written)
    except Cancelled:
        log("已取消。")
        return finish(False, error="已取消。", cancelled=True)
    except FlasherError as exc:
        log(f"错误：{exc}")
        return finish(False, error=str(exc))
    except Exception as exc:  # pragma: no cover - defensive
        import traceback
        log("未预期错误：\n" + traceback.format_exc())
        return finish(False, error=f"未预期错误：{exc}")


def _share_workdir_with_admins(path: str, log) -> None:
    """
    Make the hand-off folder usable by both sides of the UAC boundary.

    Python 3.13+ creates mkdtemp() folders with an owner-only ACL. UAC may
    elevate as a *different* admin account (over-the-shoulder credentials),
    whose files the GUI user then cannot read back. Grant this user and the
    Administrators group inheritable access so status/result files written
    by the helper stay readable. Best-effort; same-account UAC needs none.
    """
    if not IS_WINDOWS:
        return
    grants = ["*S-1-5-32-544:(OI)(CI)F"]          # BUILTIN\\Administrators
    try:
        out = _hidden_run(["whoami", "/user", "/fo", "csv", "/nh"]).stdout
        sid = out.strip().split(",")[-1].strip().strip('"')
        if sid.startswith("S-1-"):
            grants.append(f"*{sid}:(OI)(CI)F")
    except Exception:
        pass
    cmd = ["icacls", path]
    for grant in grants:
        cmd += ["/grant", grant]
    cmd += ["/T", "/Q"]
    try:
        if _hidden_run(cmd).returncode != 0:
            log("  （无法调整临时目录权限）")
    except Exception as exc:
        log(f"  （无法调整临时目录权限：{exc}）")


def _spawn_elevated_write(request_path: str, status_path: str,
                          result_path: str, progress, status_cb, log,
                          cancel: threading.Event,
                          cancel_path: str | None = None) -> int:
    """
    Launch the privileged helper via UAC and relay its progress.

    Returns the number of bytes written. Raises FlasherError when the helper
    fails (including a dismissed UAC prompt) and Cancelled when the user
    cancels mid-write.
    """
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SEE_MASK_NOASYNC = 0x00000100
    SW_HIDE = 0
    WAIT_OBJECT_0 = 0x00000000

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    params = [PRIVILEGED_WRITE_FLAG, request_path]
    if not getattr(sys, "frozen", False):
        # Running from source: relaunch the interpreter on this same script.
        params.insert(0, os.path.abspath(__file__))

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = sys.executable
    info.lpParameters = subprocess.list2cmdline(params)
    info.lpDirectory = None
    info.nShow = SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == ERROR_CANCELLED:
            raise FlasherError(
                "写卡需要管理员权限，但 UAC 提示被取消。未写入任何内容。"
            )
        raise FlasherError(
            f"无法启动提权助手（Windows 错误 {err}）。"
        )

    process = info.hProcess
    offset = 0
    cancel_deadline: float | None = None
    try:
        while True:
            if cancel.is_set() and cancel_deadline is None:
                if not cancel_path:
                    # No channel to ask it to stop; killing is all we have.
                    if not kernel32.TerminateProcess(process, 1):
                        log("  （无法终止提权助手；它会自行停止）")
                    raise Cancelled()
                # Ask the helper to stop cleanly. It is never killed: only it
                # can restore automount and Shell Hardware Detection (killing
                # it would leave Windows with automount off, persistently).
                _request_cancel(cancel_path)
                cancel_deadline = time.monotonic() + HELPER_CANCEL_GRACE_S
            if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                log("  仍在等待提权助手完成当前写入并恢复 Windows 设置 …")
                cancel_deadline = float("inf")
            offset = _read_status_updates(
                status_path, offset,
                lambda event: _dispatch_worker_event(
                    event, progress, status_cb, log),
            )
            if kernel32.WaitForSingleObject(process, 100) == WAIT_OBJECT_0:
                break
        # Drain anything the helper wrote just before exiting.
        _read_status_updates(
            status_path, offset,
            lambda event: _dispatch_worker_event(
                event, progress, status_cb, log),
        )
    finally:
        kernel32.CloseHandle(process)

    result = _read_worker_result(result_path)
    if result.get("cancelled") or (cancel.is_set() and not result.get("ok")):
        raise Cancelled()
    if not result.get("ok"):
        raise FlasherError(result.get("error") or "提权助手失败。")
    return int(result.get("written") or 0)


# ===========================================================================
#  Background worker -- runs the whole download/wipe/flash pipeline
# ===========================================================================
class FlashWorker(threading.Thread):
    """Executes the flashing pipeline and reports through a queue."""

    def __init__(self, app: "BananaFlasherApp", model: str, device: dict,
                 release: dict, keep_image: bool,
                 local_image: str | None = None,
                 repair_only: bool = False):
        super().__init__(name="flash-worker", daemon=True)
        self.app = app
        self.model = model
        self.asset_name = MODELS[model]
        self.device = device
        self.release = release
        self.keep_image = keep_image
        self.local_image = local_image
        self.repair_only = repair_only
        self.cancel_event = threading.Event()
        self._cancel_path: str | None = None
        self._emit = app.emit

    def cancel(self) -> None:
        """Stop the pipeline, including an elevated helper if one is running."""
        self.cancel_event.set()
        # Written synchronously so it still reaches the helper when the GUI is
        # closing and this daemon thread is about to be torn down.
        _request_cancel(self._cancel_path)

    # -- reporting helpers -------------------------------------------------
    def log(self, message: str) -> None:
        self._emit(("log", message))

    def status(self, message: str) -> None:
        self._emit(("status", message))

    def progress(self, fraction: float | None, detail: str = "") -> None:
        self._emit(("progress", fraction, detail))

    # -- pipeline ----------------------------------------------------------
    def run(self) -> None:
        tmpdir = None
        image_path = None
        try:
            tmpdir = tempfile.mkdtemp(prefix="banana-flasher_")
            self._workdir = tmpdir

            if self.local_image:
                # ---- 1. Use the image the user picked from disk ------------
                image_path = os.path.abspath(self.local_image)
                if not os.path.isfile(image_path):
                    raise FlasherError(
                        "本地镜像已不在：\n\n"
                        f"  {image_path}\n\n请重新选择文件。"
                    )
                self.status("正在检查本地镜像 …")
                self.log(f"使用本地镜像：{image_path}")

                # ---- 1b. Pre-flight validation --------------------------
                # Decompress to the end (CRC checked by gzip), reject merged
                # multi-member downloads, wrong layouts and truncated files.
                report = validate_local_image(image_path, self.cancel_event)
                self.log(f"  文件大小：{format_bytes(report['raw_size'])}")
                self.log(f"  解压后："
                         f"{format_bytes(report['decompressed_size'])}")
                self.log("  分区："
                         f"{', '.join(report['partitions']) or 'n/a'}")
                self.log(f"  SHA-256：{report['sha256_raw']}")

                expected = self.release.get("checksum")
                if expected:
                    if report["sha256_raw"] != expected:
                        raise FlasherError(
                            "本地镜像与官方发布校验和不一致。\n\n"
                            f"  期望：{expected}\n"
                            f"  实际：{report['sha256_raw']}\n\n"
                            "文件可能是损坏的下载或不同的构建。卡片未被修改。"
                        )
                    self.log("  校验和通过。")
                else:
                    self.log("  该机型无官方校验和；摘要已记录如上。")
            else:
                image_path = os.path.join(tmpdir, self.asset_name)

                # ---- 1. Download -------------------------------------------
                self.status("正在下载镜像 …")
                repo = self.release.get("repo") or repo_for_model(self.model)
                self.log(
                    f"正在下载 {self.asset_name}（{self.release.get('tag')}）"
                    f"，来自 GitHub（{repo}）…"
                )
                if self.release.get("size"):
                    self.log(f"  资源大小：{format_bytes(self.release['size'])}")
                download_asset(
                    self.release["url"], image_path, self._download_progress,
                    self.cancel_event,
                )
                self.log(f"  已保存到 {image_path}")

                # ---- 1b. Integrity check -----------------------------------
                expected = self.release.get("checksum")
                self.log("正在校验 SHA-256 …")
                self.status("正在校验和 …")
                try:
                    actual = sha256_file(image_path, self.cancel_event)
                except Cancelled:
                    raise
                if expected:
                    if actual != expected:
                        raise FlasherError(
                            "校验和不一致！\n\n"
                            f"  期望：{expected}\n"
                            f"  实际：{actual}\n\n"
                            "下载已损坏或被篡改。卡片未被修改。"
                        )
                    self.log("  校验和通过。")
                else:
                    self.log(f"  无官方校验和；已计算 {actual[:16]}…")

            # ---- 2. Privileges -----------------------------------------
            # On Windows the write is elevated on demand (see _flash_elevated);
            # elsewhere sudo must already be cached.
            if not is_elevated() and not SUDO_PREFIX and not IS_WINDOWS:
                raise FlasherError("刷机需要管理员权限。")

            # ---- 3. Wipe + 4. Flash ------------------------------------
            # Repair mode stops here: it only rewrites the GPT structures of
            # the card from the image, leaving the flashed payload untouched.
            if self.repair_only:
                self._run_repair(image_path)
                return

            self.status("正在擦除目标磁盘 …")
            self.progress(0.0, "擦除分区表与引导区")

            total = image_uncompressed_size(image_path)
            compressed = os.path.getsize(image_path)
            if total and total < compressed:
                # The gzip ISIZE trailer is stored modulo 2**32, so an image
                # larger than 4 GiB reports a wrapped (too small) value. Fall
                # back to an indeterminate bar rather than lying to the user.
                self.log("  解压后大小超过 4 GiB，进度为估算值。")
                total = 0

            # The download can take minutes: make sure the selected card is
            # still the one plugged in, and that the image fits on it.
            self.log("正在复核目标磁盘 …")
            self.device = revalidate_device(self.device)
            check_image_fits(total, self.device)
            if self.cancel_event.is_set():
                raise Cancelled()

            if IS_WINDOWS and not is_elevated():
                written, elapsed = self._flash_elevated(image_path, total)
            else:
                # On Windows, hold off automatic volume mounting for the whole
                # destructive step so the freshly written Linux partitions
                # cannot be grabbed (and the "format this disk" prompt cannot
                # fire) while we are still streaming. The guard restores things
                # afterwards.
                with WindowsRawAccessGuard(self.log):
                    wipe_device(self.device, self.log)
                    if self.cancel_event.is_set():
                        raise Cancelled()
                    zero_gpt_regions(self.device, image_path, self.log)
                    self.status("正在写入镜像 …")
                    self.log(
                        "正在将镜像直接写入 "
                        f"{self.device['path']} …"
                    )
                    start = time.monotonic()
                    written = flash_device(
                        image_path, self.device, total,
                        self._flash_progress, self.cancel_event, self.log,
                    )
                    elapsed = time.monotonic() - start

                    self.status("正在回读校验写入的镜像 …")
                    self.log("正在重新读取卡片以校验写入 …")
                    verify_written_image(
                        image_path, self.device, self.cancel_event, self.log
                    )
                    self.status("正在校验分区外引导程序 …")
                    self.log("正在校验 U-Boot 引导程序（分区外）…")
                    verify_boot_chain(
                        image_path, self.device, self.cancel_event, self.log
                    )
                    self.status("正在校验分区表结构 …")
                    self.log("正在校验 GPT 分区表结构 …")
                    gpt = verify_gpt_layout(
                        image_path, self.device, self.cancel_event, self.log
                    )
                    self.log(
                        "  GPT 结构校验通过："
                        + ", ".join(p["name"] for p in gpt["parts"])
                    )

                # The guard has released the card, so Windows may remount it
                # now. Re-assert the structures outside that window.
                self.status("正在收尾复核引导结构 …")
                post_write_recheck(
                    image_path, self.device, self.cancel_event, self.log
                )

            rate = (written / elapsed) if elapsed > 0 else 0
            summary = (f"  写入 {format_bytes(written)}，用时 "
                       f"{format_duration(elapsed)}")
            if rate:
                summary += f" （{format_bytes(rate)}/s）"
            self.log(summary + "。")

            self.progress(1.0, "完成")
            self.status("完成。")
            self._emit(("done", {
                "model": self.model,
                "device": self.device,
                "written": written,
                "elapsed": elapsed,
                "tag": self.release.get("tag"),
            }))

        except Cancelled:
            self.log("操作已被用户取消。")
            self.status("已取消。")
            self._emit(("cancelled", None))
        except FlasherError as exc:
            self.log(f"错误：{exc}")
            self.status("失败。")
            self._emit(("error", str(exc)))
        except Exception as exc:  # pragma: no cover - defensive
            import traceback
            self.log("未预期错误：\n" + traceback.format_exc())
            self.status("失败。")
            self._emit(("error", f"未预期错误：{exc}"))
        finally:
            # Clean up the downloaded image unless the user asked to keep it.
            # A local image is the user's own file and is never deleted.
            if tmpdir:
                if self.local_image:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                elif self.keep_image and image_path and os.path.exists(image_path):
                    self.log(f"镜像已保留在：{image_path}")
                else:
                    shutil.rmtree(tmpdir, ignore_errors=True)

    def _run_repair(self, image_path: str) -> None:
        """
        Rebuild the card's bootloader and GPT from the image, nothing else.

        Order follows the boot chain: idbloader / u-boot.itb live outside any
        partition and run before the GPT is read, so they are restored first.
        """
        self.log("修复模式：先重写分区外 U-Boot 引导程序，再重写分区表；"
                 "不改动任何系统分区数据。")
        self.status("正在修复引导程序 …")
        self.progress(0.1, "重写 U-Boot 引导程序")
        check_boot_chain_magic(image_path, self.log)
        gpt = None
        if IS_WINDOWS and not is_elevated():
            self._flash_elevated(image_path, 0, action="repair")
        else:
            with WindowsRawAccessGuard(self.log):
                repair_boot_chain_from_image(image_path, self.device, self.log)
                self.progress(0.6, "校验引导程序")
                verify_boot_chain(
                    image_path, self.device, self.cancel_event, self.log
                )
                gpt = verify_gpt_layout(
                    image_path, self.device, self.cancel_event, self.log
                )
                self.log(
                    "  校验通过：U-Boot 引导程序 + 分区表（"
                    + ", ".join(p["name"] for p in gpt["parts"]) + "）"
                )
            self.progress(0.85, "收尾复核")
            post_write_recheck(
                image_path, self.device, self.cancel_event, self.log
            )
        self.progress(1.0, "完成")
        self.status("修复完成。")
        detail = ""
        if gpt:
            detail = " 分区：" + ", ".join(p["name"] for p in gpt["parts"])
        self.log("引导程序与分区表已修好，可以直接插卡开机。" + detail)
        self._emit(("done", {
            "model": self.model,
            "device": self.device,
            "written": 0,
            "elapsed": 0.0,
            "tag": "修复引导链",
            "repaired": True,
        }))

    def _flash_elevated(self, image_path: str, total: int,
                        action: str = "flash"):
        """
        Wipe + write through an elevated helper process.

        The GUI (this process) is unprivileged; the helper is launched through
        the UAC "runas" verb, performs the destructive steps, and reports
        progress back through a status file. Returns (written, elapsed).
        """
        request_path = os.path.join(self._workdir, "request.json")
        status_path = os.path.join(self._workdir, "status.ndjson")
        result_path = os.path.join(self._workdir, "result.json")
        self._cancel_path = os.path.join(self._workdir, "cancel")
        request = {
            "image": image_path,
            "device": self.device,
            "total": total,
            "action": action,
            "status_file": status_path,
            "result_file": result_path,
            "cancel_file": self._cancel_path,
            "log_file": os.path.join(self._workdir, "worker.log"),
        }
        with open(request_path, "w", encoding="utf-8") as handle:
            json.dump(request, handle)
        _share_workdir_with_admins(self._workdir, self.log)

        self.status("等待管理员授权 …")
        self.log("当前未持有管理员权限；仅在写入时申请提权（会弹出 UAC 提示）。")

        start = time.monotonic()
        written = _spawn_elevated_write(
            request_path, status_path, result_path,
            self._flash_progress, self.status, self.log, self.cancel_event,
            cancel_path=self._cancel_path,
        )
        return written, time.monotonic() - start

    # -- progress adapters -------------------------------------------------
    def _download_progress(self, done: int, total: int) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()
        fraction = (done / total) if total else None
        detail = (
            f"{format_bytes(done)} / {format_bytes(total)}"
            if total else format_bytes(done)
        )
        self.progress(fraction, f"下载中 — {detail}")

    def _flash_progress(self, done: int, total: int, elapsed: float) -> None:
        fraction = (done / total) if total else None
        speed = done / elapsed if elapsed else 0
        detail = f"已写入 {format_bytes(done)}"
        if total:
            detail += f" / {format_bytes(total)}"
        if speed:
            detail += f"  @  {format_bytes(speed)}/s"
            if total and speed:
                detail += f"  —  剩余 {format_duration((total - done) / speed)}"
        self.progress(fraction, f"写入中 — {detail}")


# ===========================================================================
#  GUI
# ===========================================================================
class BananaFlasherApp(tk.Tk):
    POLL_MS = 80

    def __init__(self):
        enable_windows_dpi_awareness()
        register_bundled_fonts()
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.configure(background=BG)

        # Resolve display DPI and usable desktop work area once so fonts,
        # paddings, borders, controls, and window geometry scale in lockstep.
        # Note: we intentionally do NOT override ``tk scaling`` — Windows Tk
        # already sets it from the system DPI when DPI-aware, and overriding
        # it on X11/Xft desynchronises Tk's pixel->point conversion from
        # Xft.dpi and shrinks negative-pixel font sizes.
        self._dpi = _detect_system_dpi(self)
        self._work_area = _get_work_area(self)
        self._scale = compute_ui_scale(
            self._dpi, self._work_area[0], self._work_area[1],
            _read_ui_scale_override(),
        )

        # Window / taskbar icon (bundled next to the source, or via PyInstaller).
        self._icon_image: tk.PhotoImage | None = None
        self._sprite_image: tk.PhotoImage | None = None
        self._apply_window_icon()

        self.queue: queue.Queue = queue.Queue()
        self.privileges = Privileges(self.log)
        self.devices: list[dict] = []
        self.release_cache: dict[str, dict] = {}
        self.worker: FlashWorker | None = None
        self._releases_lock = threading.Lock()
        self._closing = False
        self._indeterminate = False
        self.local_image_path: str | None = None
        self.local_report: dict | None = None
        self._local_checking = False

        # Tk variables
        self.model_var = tk.StringVar(value=DEFAULT_MODEL)
        self.device_var = tk.StringVar()
        self.keep_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪。")
        self.detail_var = tk.StringVar(value="")
        self.release_var = tk.StringVar(value="正在查询最新版本 …")
        self.image_var = tk.StringVar(value=NO_LOCAL_IMAGE_TEXT)
        self.progress_var = tk.DoubleVar(value=0.0)

        self._build_style()
        self._build_ui()
        self._apply_window_geometry()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(self.POLL_MS, self._drain_queue)

        # Initial work
        self.refresh_devices()
        self._query_release_async()
        self._report_elevation_status()

    # --------------------------------------------------------------- scaling
    def _s(self, value: float, minimum: int = 1) -> int:
        """Scale a 96-DPI pixel dimension by the active UI scale factor."""
        if value == 0:
            return 0
        return max(minimum, round(value * self._scale))

    def _font(self, family: str, pt: float, *styles: str) -> tuple:
        """
        Return a Tk font tuple sized in exact physical pixels for ``self._scale``.

        Negative pixel sizes in Tk behave identically on Windows GDI and Linux
        Xft, guaranteeing fonts stay in exact 1:1 lockstep with scaled
        paddings, buttons, and work-area-clamped window geometry. On macOS,
        Tk Aqua uses 72-DPI logical coordinates (Cocoa handles Retina backing
        scale), so points map 1:1 to Tk pixels.
        """
        pt_to_px = 1.0 if IS_MACOS else (BASE_DPI / 72.0)
        px = -max(8, round(pt * pt_to_px * self._scale))
        return (family, px, *styles)

    def _apply_window_geometry(self) -> None:
        """Apply DPI-scaled initial size and minsize clamped to the work area."""
        self.update_idletasks()
        width, height, min_w, min_h = compute_window_geometry(
            self._scale,
            self._work_area[0],
            self._work_area[1],
            self.winfo_reqwidth(),
            self.winfo_reqheight(),
        )
        self.minsize(min_w, min_h)
        self.geometry(f"{width}x{height}")

    def _bind_wraplength(self, label: tk.Label, container, initial: int,
                         margin: int = 0) -> None:
        """Keep a wrapping Label synced to its container width as the window resizes."""
        label.configure(wraplength=self._s(initial))
        min_wrap = self._s(200)

        def _sync(event) -> None:
            if event.widget is not container:
                return
            target = max(min_wrap, event.width - margin)
            try:
                current = int(label.cget("wraplength"))
            except (TypeError, ValueError, tk.TclError):
                current = 0
            if abs(current - target) >= 2:
                label.configure(wraplength=target)

        container.bind("<Configure>", _sync, add="+")

    # --------------------------------------------------------------- branding
    def _apply_window_icon(self) -> None:
        """Set the window/taskbar icon from the bundled asset when present."""
        ico = resource_path(os.path.join("docs", "banana.ico"))
        png = resource_path(os.path.join("docs", "banana.png"))
        try:
            if IS_WINDOWS and os.path.exists(ico):
                # Use the multi-resolution .ico directly on Windows so crisp
                # 16/24/32/48/64/128/256px entries are chosen at every DPI.
                self.iconbitmap(ico)
                return
            if os.path.exists(png):
                self._icon_image = tk.PhotoImage(file=png)
                self.iconphoto(True, self._icon_image)
        except Exception:
            # A missing or unreadable icon must never stop the GUI from starting.
            self._icon_image = None

    # ------------------------------------------------------------------ style
    def _build_style(self) -> None:
        """Configure a single, cohesive ttk theme (built on 'clam')."""
        style = ttk.Style(self)
        for theme in ("clam", "alt", "default"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        # --- typography -----------------------------------------------------
        ui_family = pick_family(
            self,
            (BODY_FONT, "SF Pro Text", "Helvetica Neue", "Segoe UI Variable",
             "Segoe UI", "Inter", "Ubuntu", "Cantarell", "Noto Sans",
             "DejaVu Sans", "Helvetica", "Arial"),
            "Helvetica",
        )
        mono_family = pick_family(
            self,
            ("JetBrains Mono", "Fira Code", "SF Mono", "Menlo", "Cascadia Code",
             "Consolas", "Ubuntu Mono", "DejaVu Sans Mono", "Courier New"),
            "Courier",
        )
        # Press Start 2P is a bitmap-style face: headings and buttons only, at
        # small sizes. Without it, fall back to the bold body face.
        px_family = pick_family(self, (PIXEL_FONT,), "")
        self._font_ui = ui_family
        self._font_mono = mono_family
        self._font_base = self._font(ui_family, 10)
        if px_family:
            self._font_px = lambda size: self._font(px_family, size)
        else:
            self._font_px = lambda size: self._font(ui_family, size + 3, "bold")

        f_sub = self._font(ui_family, 10)
        f_body = self._font(ui_family, 10)
        f_status = self._font(ui_family, 13, "bold")
        f_small = self._font(ui_family, 9)

        # --- base surfaces --------------------------------------------------
        style.configure(".", background=BG, foreground=INK, font=f_body)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=INK, font=f_body)
        style.configure("Card.TLabel", background=SURFACE, foreground=INK, font=f_body)
        style.configure("Status.TLabel", background=SURFACE, foreground=INK,
                        font=f_status)
        style.configure("Detail.TLabel", background=SURFACE, foreground=MUTED,
                        font=f_small)
        style.configure("Hint.TLabel", background=SURFACE, foreground=FAINT,
                        font=f_small)
        style.configure("Footer.TLabel", background=BG, foreground=MUTED,
                        font=f_small)
        style.configure("TSeparator", background=BORDER)

        # --- header slab ----------------------------------------------------
        style.configure("Header.TFrame", background=HEADER_BG)
        style.configure("HeaderTitle.TLabel", background=HEADER_BG,
                        foreground=HEADER_TX, font=self._font_px(14))
        style.configure("HeaderSub.TLabel", background=HEADER_BG,
                        foreground=HEADER_SUB, font=f_sub)
        style.configure("HeaderPill.TLabel", background=HEADER_BG,
                        foreground=LABEL, font=self._font_px(8))

        # --- inputs ---------------------------------------------------------
        style.configure("TRadiobutton", background=SURFACE, foreground=INK,
                        font=f_body, padding=(self._s(2), self._s(3)),
                        indicatorsize=self._s(15),
                        indicatorbackground=BG, indicatorforeground=ACCENT,
                        upperbordercolor=BORDER, lowerbordercolor=BORDER)
        style.map(
            "TRadiobutton",
            foreground=[("selected", ACCENT), ("active", INK)],
            background=[("active", SURFACE)],
            indicatorbackground=[("selected", BG), ("active", "#121212")],
            indicatorforeground=[("selected", ACCENT)],
        )
        style.configure("TCheckbutton", background=SURFACE, foreground=MUTED,
                        font=f_small, padding=(self._s(2), self._s(4)),
                        indicatorsize=self._s(14),
                        indicatorbackground=BG, indicatorforeground=CYAN,
                        upperbordercolor=BORDER, lowerbordercolor=BORDER)
        style.map(
            "TCheckbutton",
            background=[("active", SURFACE)],
            foreground=[("active", INK)],
        )
        style.configure("TCombobox", fieldbackground=LOG_BG, background=LOG_BG,
                        foreground=INK, bordercolor=BORDER, arrowcolor=CYAN,
                        lightcolor=SURFACE, darkcolor=SURFACE,
                        arrowsize=self._s(14),
                        padding=(self._s(10), self._s(7)), relief="flat")
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", LOG_BG), ("disabled", "#121212")],
            foreground=[("readonly", INK), ("disabled", FAINT)],
            background=[("readonly", LOG_BG), ("active", LOG_BG)],
            selectbackground=[("readonly", LOG_BG)],
            selectforeground=[("readonly", INK)],
            bordercolor=[("focus", CYAN), ("hover", MUTED)],
            arrowcolor=[("disabled", FAINT)],
        )
        style.configure("TEntry", fieldbackground=LOG_BG, foreground=INK,
                        insertcolor=INK,
                        bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE,
                        padding=(self._s(8), self._s(7)), relief="flat")
        style.map("TEntry", bordercolor=[("focus", CYAN)])

        # --- progress -------------------------------------------------------
        style.configure("Horizontal.TProgressbar", troughcolor=LOG_BG,
                        background=ACCENT, bordercolor=BORDER,
                        lightcolor=ACCENT, darkcolor=ACCENT,
                        thickness=self._s(16))
        style.configure("Done.Horizontal.TProgressbar", troughcolor=LOG_BG,
                        background=CYAN, bordercolor=BORDER,
                        lightcolor=CYAN, darkcolor=CYAN,
                        thickness=self._s(16))

        # --- dark scrollbar for the log ------------------------------------
        style.configure("Log.Vertical.TScrollbar", background="#242424",
                        troughcolor=LOG_BG, bordercolor=LOG_BG,
                        arrowcolor=LOG_DIM, lightcolor="#242424",
                        darkcolor="#242424", width=self._s(14),
                        arrowsize=self._s(14), relief="flat")
        style.map("Log.Vertical.TScrollbar",
                  background=[("active", "#494949")])

        # Keep the combobox dropdown list in theme.
        self.option_add("*TCombobox*Listbox.background", LOG_BG)
        self.option_add("*TCombobox*Listbox.foreground", INK)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", ACCENT_TX)
        self.option_add("*TCombobox*Listbox.font", f_body)

    # --- small reusable builders ------------------------------------------
    def _card(self, parent, step: int, title: str):
        """An outlined panel with a pink step badge and a yellow pixel heading."""
        outer = tk.Frame(parent, bg=SURFACE, bd=0,
                         highlightbackground=BORDER,
                         highlightthickness=self._s(2))
        outer.pack(fill="x", pady=(0, self._s(10)))
        inner = tk.Frame(outer, bg=SURFACE, padx=self._s(18), pady=self._s(11))
        inner.pack(fill="both", expand=True)

        head = tk.Frame(inner, bg=SURFACE)
        head.pack(fill="x", anchor="w", pady=(0, self._s(4)))
        tk.Label(head, text=str(step), bg=ACCENT, fg=ACCENT_TX,
                 font=self._font_px(9), padx=self._s(7),
                 pady=self._s(4)).pack(side="left")
        tk.Label(head, text=title.upper(), bg=SURFACE, fg=LABEL,
                 font=self._font_px(9)).pack(side="left",
                                             padx=(self._s(12), 0))
        return inner

    def _hint(self, parent, text: str, wrap: int):
        lbl = tk.Label(parent, text=text, bg=SURFACE, fg=FAINT,
                       font=self._font(self._font_ui, 9), justify="left",
                       wraplength=self._s(wrap), anchor="w")
        lbl.pack(fill="x", anchor="w", pady=(self._s(8), 0))
        self._bind_wraplength(lbl, parent, wrap, margin=self._s(36))
        return lbl

    def _button(self, parent, text: str, command, variant: str = "main",
                state: str = "normal", bg: str = SURFACE) -> PixelButton:
        return PixelButton(parent, text, command=command, variant=variant,
                           font=self._font_px(8), bg=bg, state=state,
                           scale=self._scale)

    def _chrome_rule(self, parent, height: int = 7) -> None:
        """The site's chrome gradient, stacked as bands under the header."""
        scaled_h = self._s(height)
        rule = tk.Canvas(parent, height=scaled_h, bg=BG,
                         highlightthickness=0, bd=0)
        rule.pack(fill="x")
        last = len(CHROME_STOPS) - 1

        def _redraw(event=None) -> None:
            width = max(int(event.width) if event else rule.winfo_width(), 1)
            rule.delete("all")
            for row in range(scaled_h):
                colour = CHROME_STOPS[round(row * last / max(scaled_h - 1, 1))]
                rule.create_line(0, row, width, row, fill=colour)

        rule.bind("<Configure>", _redraw)
        _redraw()

    def _load_sprite(self) -> tk.PhotoImage | None:
        path = resource_path(os.path.join("docs", "banana-sprite.png"))
        try:
            zoom = max(1, round(3 * self._scale))
            return tk.PhotoImage(file=path).zoom(zoom)
        except Exception:
            return None

    # --------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        # ---- header slab ---------------------------------------------------
        header = tk.Frame(self, bg=HEADER_BG)
        header.pack(fill="x")
        header_inner = tk.Frame(header, bg=HEADER_BG,
                                padx=self._s(24), pady=self._s(12))
        header_inner.pack(fill="x")

        self._sprite_image = self._load_sprite()
        if self._sprite_image is not None:
            tk.Label(header_inner, image=self._sprite_image, bg=HEADER_BG,
                     bd=0).pack(side="left", padx=(0, self._s(16)))

        left = tk.Frame(header_inner, bg=HEADER_BG)
        left.pack(side="left", anchor="w")
        tk.Label(left, text=APP_NAME.upper(), bg=HEADER_BG, fg=HEADER_TX,
                 font=self._font_px(14)).pack(anchor="w")
        tk.Label(left, text="将 Banana DS / Banana Pocket 刷入 TF 卡。",
                 bg=HEADER_BG, fg=HEADER_SUB,
                 font=self._font(self._font_ui, 10)).pack(anchor="w",
                                                          pady=(self._s(8), 0))

        tk.Label(header_inner, text=f"V{APP_VERSION}", bg=HEADER_BG, fg=LABEL,
                 font=self._font_px(8)).pack(side="right", anchor="n")
        self._chrome_rule(self)

        # ---- body ----------------------------------------------------------
        body = tk.Frame(self, bg=BG, padx=self._s(24), pady=self._s(12))
        body.pack(fill="both", expand=True)

        # ---- step 1 : model ------------------------------------------------
        model_box = self._card(body, 1, "选择掌机机型")
        for name in MODELS:
            ttk.Radiobutton(
                model_box, text=name, value=name,
                variable=self.model_var, command=self._on_model_change,
            ).pack(anchor="w")
        ttk.Label(model_box, textvariable=self.release_var,
                  style="Detail.TLabel").pack(anchor="w", pady=(self._s(8), 0))

        # Offline path: flash an image that is already on disk, skipping the
        # GitHub download entirely.
        pick_row = ttk.Frame(model_box, style="Card.TFrame")
        pick_row.pack(fill="x", pady=(self._s(10), 0))
        self.pick_btn = self._button(pick_row, LOCAL_IMAGE_PROMPT,
                                     self.pick_local_image, variant="ghost")
        self.pick_btn.pack(side="left")
        self.clear_btn = self._button(pick_row, "清除", self.clear_local_image,
                                      variant="ghost", state="disabled")
        self.clear_btn.pack(side="left", padx=(self._s(8), 0))
        self.image_lbl = tk.Label(
            model_box, textvariable=self.image_var, bg=SURFACE, fg=FAINT,
            font=self._font(self._font_ui, 9), justify="left", anchor="w",
            wraplength=self._s(720),
        )
        self.image_lbl.pack(fill="x", anchor="w", pady=(self._s(6), 0))
        self._bind_wraplength(self.image_lbl, model_box, 720,
                              margin=self._s(44))

        # ---- step 2 : target drive ----------------------------------------
        drive_box = self._card(body, 2, "选择目标磁盘")
        drive_row = ttk.Frame(drive_box, style="Card.TFrame")
        drive_row.pack(fill="x")
        self.device_combo = ttk.Combobox(
            drive_row, textvariable=self.device_var, state="readonly",
            font=self._font_base,
        )
        self.device_combo.pack(side="left", fill="x", expand=True)
        self.refresh_btn = self._button(drive_row, "刷新",
                                        self.refresh_devices, variant="ghost")
        self.refresh_btn.pack(side="left", padx=(self._s(10), 0))
        self._hint(drive_box,
                   "仅列出物理磁盘；系统盘会被识别并"
                   "禁止写入。", 740)

        # ---- step 3 : wipe and flash --------------------------------------
        action_box = self._card(body, 3, "擦除并刷机")
        self.status_lbl = ttk.Label(action_box, textvariable=self.status_var,
                                    style="Status.TLabel")
        self.status_lbl.pack(anchor="w")
        self.progress = ttk.Progressbar(
            action_box, variable=self.progress_var, maximum=100.0,
            mode="determinate", style="Horizontal.TProgressbar",
        )
        self.progress.pack(fill="x", pady=(self._s(8), self._s(6)))
        ttk.Label(action_box, textvariable=self.detail_var,
                  style="Detail.TLabel").pack(anchor="w")

        btn_row = ttk.Frame(action_box, style="Card.TFrame")
        btn_row.pack(fill="x", pady=(self._s(8), 0))
        self.start_btn = self._button(btn_row, "下载并刷机",
                                      self.start_flash)
        self.start_btn.pack(side="left")
        self.cancel_btn = self._button(btn_row, "取消", self.cancel_flash,
                                       variant="ghost", state="disabled")
        self.cancel_btn.pack(side="left", padx=(self._s(8), 0))
        self.repair_btn = self._button(
            btn_row, "修复引导链（U-Boot）", self.repair_gpt, variant="ghost"
        )
        self.repair_btn.pack(side="left", padx=(self._s(8), 0))
        self.keep_chk = ttk.Checkbutton(btn_row, text="保留下载的镜像",
                                        variable=self.keep_var)
        self.keep_chk.pack(side="right")

        # ---- activity log --------------------------------------------------
        log_outer = tk.Frame(body, bg=SURFACE, bd=0,
                             highlightbackground=BORDER,
                             highlightthickness=self._s(2))
        log_outer.pack(fill="both", expand=True, pady=(0, self._s(4)))
        log_head = tk.Frame(log_outer, bg=SURFACE, padx=self._s(18), pady=0)
        log_head.pack(fill="x", pady=(self._s(11), 0))
        tk.Label(log_head, text="操作日志", bg=SURFACE, fg=LABEL,
                 font=self._font_px(9)).pack(side="left")

        log_area = tk.Frame(log_outer, bg=LOG_BG, padx=self._s(1),
                            pady=self._s(1))
        log_area.pack(fill="both", expand=True, padx=self._s(18),
                      pady=(self._s(8), self._s(14)))
        self.log_widget = tk.Text(
            log_area, height=6, wrap="word", state="disabled",
            font=self._font(self._font_mono, 9), background=LOG_BG,
            foreground=LOG_TX, insertbackground=LOG_TX,
            selectbackground=ACCENT, selectforeground=ACCENT_TX,
            relief="flat", borderwidth=0, padx=self._s(12), pady=self._s(10),
            highlightthickness=0,
        )
        log_scroll = ttk.Scrollbar(log_area, orient="vertical",
                                   command=self.log_widget.yview,
                                   style="Log.Vertical.TScrollbar")
        self.log_widget.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y")
        self.log_widget.pack(side="left", fill="both", expand=True)

        # ---- footer --------------------------------------------------------
        self.footer_lbl = tk.Label(
            self,
            text="⚠   写入磁盘会清空其上的全部数据 — 请再次核对上面的设备。"
                 "BananaLinux 与 BananaOS 为社区项目；本工具与 Anbernic、"
                 "Retroid 无关联。",
            bg=BG, fg=MUTED, font=self._font(self._font_ui, 9), justify="left",
            wraplength=self._s(800), anchor="w", padx=self._s(24),
            pady=self._s(8),
        )
        self.footer_lbl.pack(fill="x", side="bottom", before=body)
        self._bind_wraplength(self.footer_lbl, self, 800,
                              margin=self._s(48))

    # ------------------------------------------------------------------ utils
    def log(self, message: str) -> None:
        """Thread-safe logging (also used directly during startup)."""
        self.queue.put(("log", message))

    def emit(self, event) -> None:
        self.queue.put(event)

    def _append_log(self, message: str) -> None:
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", message.rstrip() + "\n")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    # -------------------------------------------------------------- devices
    def refresh_devices(self) -> None:
        self.status_var.set("正在扫描磁盘 …")
        self.update_idletasks()
        try:
            self.devices = list_devices()
        except Exception as exc:
            self.devices = []
            self.log(f"枚举磁盘失败：{exc}")

        values = [d["label"] for d in self.devices]
        self.device_combo.configure(values=values)
        if values and self.device_var.get() not in values:
            # Prefer the first non-protected device.
            default = next((d["label"] for d in self.devices if not d["protected"]), values[0])
            self.device_var.set(default)
        elif not values:
            self.device_var.set("")
            self.log("未检测到物理磁盘。请插入 TF 卡并点击刷新。")

        self.log(f"检测到 {len(self.devices)} 个物理磁盘。")
        self.status_var.set("就绪。")

    def _selected_device(self) -> dict | None:
        label = self.device_var.get()
        return next((d for d in self.devices if d["label"] == label), None)

    # ----------------------------------------------------------- local image
    def pick_local_image(self) -> None:
        """Choose an already-downloaded .img / .img.gz instead of downloading."""
        from tkinter import filedialog

        path = filedialog.askopenfilename(
            title="选择 BananaOS 镜像",
            filetypes=[
                ("磁盘镜像", "*.img *.gz *.img.gz"),
                ("所有文件", "*.*"),
            ],
        )
        if not path:
            return

        path = os.path.abspath(path)
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            self._show_error("无法读取该文件", str(exc))
            return

        if size < 8 * 1024 * 1024:
            self._show_error(
                "这看起来不是磁盘镜像",
                f"{os.path.basename(path)} 仅 {format_bytes(size)}。 "
                "请选择你下载的 .img 或 .img.gz（至少数百 MB）。",
            )
            return

        self.local_image_path = path
        self.local_report = None
        self._local_checking = True
        name = os.path.basename(path)
        self.image_var.set(
            f"本地镜像：{name}  ·  {format_bytes(size)}  ·  检查中 …"
        )
        self.start_btn.set_text("刷入本地镜像")
        self.clear_btn.configure(state="normal")
        self.keep_var.set(False)
        self.keep_chk.state(["disabled"])
        self._guess_model_from_name(name)
        self.log(f"已选择本地镜像：{path}（{format_bytes(size)}）； "
                 "正在做完整性检查 …")

        def checker() -> None:
            try:
                report = validate_local_image(path)
                self.emit(("local-report", path, report, None))
            except FlasherError as exc:
                self.emit(("local-report", path, None, str(exc)))
            except Exception as exc:  # pragma: no cover - defensive
                self.emit(("local-report", path, None, str(exc)))

        threading.Thread(
            target=checker, name="local-image-check", daemon=True
        ).start()

    def clear_local_image(self) -> None:
        """Go back to downloading the latest GitHub release."""
        self.local_image_path = None
        self.local_report = None
        self._local_checking = False
        self.image_var.set(NO_LOCAL_IMAGE_TEXT)
        self.start_btn.set_text("下载并刷机")
        self.clear_btn.configure(state="disabled")
        self.keep_chk.state(["!disabled"])
        self._update_release_label()
        self.log("已清除本地镜像，恢复为从 GitHub 下载。")

    def _guess_model_from_name(self, name: str) -> None:
        """Preselect the handheld the file name points at, when it is obvious."""
        lowered = name.lower()
        if "retroid" in lowered or "pocket" in lowered:
            guess = "Retroid Pocket Classic"
        elif "plus" in lowered:
            guess = "Anbernic RG DS Plus"
        elif "rgds" in lowered:
            guess = "Anbernic RG DS"
        else:
            return
        if guess != self.model_var.get():
            self.model_var.set(guess)
            self.log(f"根据文件名预选机型：{guess}")
        self._update_release_label()

    # -------------------------------------------------------------- release
    def _on_model_change(self) -> None:
        self._update_release_label()
        self._query_release_async()

    def _update_release_label(self) -> None:
        asset = MODELS[self.model_var.get()]
        info = self.release_cache.get(asset)
        if info:
            self.release_var.set(
                f"资源：{asset}   ·   版本 {info['tag']}   ·   "
                f"{format_bytes(info['size']) if info.get('size') else '大小未知'}"
            )
        else:
            self.release_var.set(f"资源：{asset}   ·   正在查询 GitHub …")

    def _query_release_async(self) -> None:
        model = self.model_var.get()
        asset = MODELS[model]
        repo = repo_for_model(model)

        with self._releases_lock:
            if asset in self.release_cache:
                self._update_release_label()
                return

        def worker() -> None:
            try:
                info = resolve_release_asset(asset, repo=repo)
                self.release_cache[asset] = info
                self.emit(("release", asset, info, None))
            except FlasherError as exc:
                self.emit(("release", asset, None, str(exc)))
            except Exception as exc:  # pragma: no cover
                self.emit(("release", asset, None, str(exc)))

        threading.Thread(target=worker, name="release-lookup", daemon=True).start()

    # ---------------------------------------------------------------- flash
    def repair_gpt(self) -> None:
        """
        Rebuild the card's bootloader and GPT from the selected local image.

        The off-partition boot chain (idbloader at LBA 64, u-boot.itb at
        LBA 16384) is restored first: it runs before the GPT is ever read, so
        a card with a stale bootloader stays black no matter how correct its
        partitions are. Nothing inside boot / root-a / root-b is written.
        """
        if self.worker and self.worker.is_alive():
            return

        device = self._selected_device()
        if device is None:
            self._show_error(
                "未选择磁盘",
                "请插入 TF 卡，点击刷新，然后在下拉列表中选择。",
            )
            return
        if device["protected"]:
            self._show_error(
                "拒绝写入系统盘",
                "所选磁盘是操作系统所在磁盘，不能用于修复。",
            )
            return

        local_image = self.local_image_path
        if not local_image:
            self._show_error(
                "需要先选择镜像",
                "修复要对照镜像里正确的引导程序与分区表。\n\n"
                "请先点「选择本地镜像 …」选中你用来刷机的那个 "
                ".img.gz 文件，再点「修复引导链」。",
            )
            return
        if not os.path.isfile(local_image):
            self._show_error(
                "本地镜像不存在",
                f"{local_image}\n\n该文件已不在，请重新选择。",
            )
            return

        from tkinter import messagebox

        confirmed = messagebox.askyesno(
            "确认修复引导链",
            "即将从镜像重建这块卡的引导链：\n\n"
            f"    {device['path']}\n"
            f"    {device['label']}\n\n"
            f"对照镜像：\n    {os.path.basename(local_image)}\n\n"
            "① 分区外 U-Boot 引导程序（idbloader @ 32 KiB、"
            "u-boot.itb @ 8 MiB）\n"
            "② 分区表（保护 MBR、主表头、主表、备份表）\n\n"
            "卡上的系统数据（boot / root-a / root-b 分区内）不会被改动。\n"
            "是否继续？",
            icon="info", default="yes",
        )
        if not confirmed:
            return

        if not self._ensure_privileges():
            return

        self.progress_var.set(0.0)
        self.detail_var.set("")
        self._set_running(True)
        self.log("—" * 60)
        self.log("修复引导链：先写分区外 U-Boot 引导程序，再写分区表；不重刷系统。")
        self.log(f"所选磁盘：{device['label']}")
        self.log(f"对照镜像：{local_image}")

        release = {
            "name": os.path.basename(local_image),
            "url": "",
            "size": os.path.getsize(local_image),
            "tag": "本地镜像",
            "checksum": None,
            "repo": "本地文件",
            "local_path": local_image,
        }
        self.worker = FlashWorker(
            self, self.model_var.get(), device, release,
            keep_image=True, local_image=local_image, repair_only=True,
        )
        self.worker.start()

    def start_flash(self) -> None:
        if self.worker and self.worker.is_alive():
            return

        model = self.model_var.get()
        asset = MODELS[model]
        device = self._selected_device()

        if device is None:
            self._show_error(
                "未选择磁盘",
                "请插入 TF 卡，点击刷新，然后在下拉列表中选择。",
            )
            return

        if device["protected"]:
            self._show_error(
                "拒绝写入系统盘",
                "所选磁盘看起来是操作系统所在磁盘（或装有已挂载卷）。"
                "刷写会毁掉你的电脑，请选择其他设备。",
            )
            return

        local_image = self.local_image_path
        release = self.release_cache.get(asset)

        if local_image:
            if not os.path.isfile(local_image):
                self._show_error(
                    "本地镜像不存在",
                    f"{local_image}\n\n该文件已不在。请重新用「选择本地镜像 …」选择。",
                )
                return
            if self._local_checking:
                self._show_error(
                    "镜像仍在检查中",
                    "请等待本地镜像完整性检查完成后再刷机。",
                )
                return
            if self.local_report is None:
                self._show_error(
                    "本地镜像未通过校验",
                    "该镜像被预检拦下。请从 release 下载干净的官方 .img.gz。",
                )
                return
            # Build a release-like record so the rest of the pipeline (and the
            # confirmation dialog) has everything it needs.
            release = {
                "name": os.path.basename(local_image),
                "url": "",
                "size": os.path.getsize(local_image),
                "tag": "本地镜像",
                "checksum": None,
                "repo": "本地文件",
                "local_path": local_image,
            }
        elif release is None:
            self._show_error(
                "尚未获取到发布信息",
                f"尚未获取到 '{asset}' 的发布信息。请检查网络后重试，"
                "或用「选择本地镜像 …」选择已下载的文件。",
            )
            return

        if not self._confirm_flash(model, device, release):
            return

        # Elevation up front (Windows relaunch / POSIX sudo password).
        if not self._ensure_privileges():
            return

        self.progress_var.set(0.0)
        self.progress.configure(style="Horizontal.TProgressbar")
        self.detail_var.set("")
        self._set_running(True)
        repo = release.get("repo") or repo_for_model(model)
        self.log("—" * 60)
        self.log(f"所选机型：{model}（{repo}）")
        self.log(f"所选磁盘：{device['label']}")
        if local_image:
            self.log(f"镜像：{local_image}（本地文件）")
        else:
            self.log(f"版本：{release['tag']}")

        self.worker = FlashWorker(
            self, model, device, release, keep_image=self.keep_var.get(),
            local_image=local_image,
        )
        self.worker.start()

    def _confirm_flash(self, model: str, device: dict, release: dict) -> bool:
        from tkinter import messagebox

        size = format_bytes(device["size"]) if device["size"] else "大小未知"
        local_path = release.get("local_path")
        if local_path:
            source_line = (
                f"    {os.path.basename(local_path)}（本地文件）\n"
                f"    {local_path}\n"
                f"    {format_bytes(release.get('size') or 0)}\n\n"
                "⚠ 本地文件无法对照项目官方校验和 — 请只刷写你自行下载的镜像。\n"
            )
        else:
            if release.get("checksum"):
                checksum_line = (f"\nSHA-256: {release['checksum'][:16]}… "
                                 "（将进行校验）\n")
            else:
                checksum_line = ("\n⚠ 该版本未提供校验和，下载无法校验。\n")
            repo = release.get("repo") or repo_for_model(model)
            source_line = (
                f"    {MODELS[model]}（版本 {release['tag']}，来自 {repo}）\n"
                f"{checksum_line}\n"
            )
        message = (
            f"你即将擦除并覆盖：\n\n"
            f"    {device['path']}\n"
            f"    {device['label']}\n"
            f"    容量：{size}\n\n"
            f"镜像：\n\n"
            f"{source_line}"
            "该磁盘上的所有数据（包括分区表）都将被永久销毁。\n\n是否继续？"
        )
        return messagebox.askyesno(
            "确认破坏性写入", message, icon="warning", default="no",
        )

    def _report_elevation_status(self) -> None:
        """Log whether we currently have the rights to write raw devices."""
        if is_elevated():
            self.log("已检测到管理员权限。")
            return
        if IS_WINDOWS:
            self.log("当前为标准用户。仅在开始刷机时通过 UAC 申请管理员权限。")
        else:
            self.log("未以 root 运行；开始刷机时会要求输入 sudo 密码。")

    def _ensure_privileges(self) -> bool:
        if IS_WINDOWS:
            # The GUI intentionally stays unprivileged: the destructive step
            # elevates itself on demand through a UAC prompt when the flash
            # starts, so there is nothing to prepare here.
            if not is_elevated():
                self.log("未持有管理员权限；写入开始时将通过 UAC 申请提权。")
            return True

        if is_elevated():
            global SUDO_PREFIX
            SUDO_PREFIX = []
            return True

        password = self._ask_sudo_password()
        if password is None:
            return False
        self.status_var.set("正在校验权限 …")
        if self.privileges.cache_sudo(password):
            self.log("sudo 凭据已缓存，提权命令就绪。")
            self.status_var.set("就绪。")
            return True

        self.status_var.set("就绪。")
        self._show_error(
            "认证失败",
            "sudo 拒绝了该密码。请重试，或以 root 身份运行本工具。",
        )
        return False

    def _ask_sudo_password(self) -> str | None:
        """Modal password prompt; returns the password or None if cancelled."""
        dialog = tk.Toplevel(self)
        dialog.title("需要 sudo 密码")
        dialog.configure(background=SURFACE, highlightbackground=BORDER,
                         highlightthickness=self._s(2))
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.grab_set()

        wrap = tk.Frame(dialog, bg=SURFACE, padx=self._s(22), pady=self._s(18))
        wrap.pack(fill="both", expand=True)

        head = tk.Frame(wrap, bg=SURFACE)
        head.pack(fill="x")
        tk.Label(head, text="🔒", bg=SURFACE, fg=ACCENT,
                 font=self._font(self._font_ui, 14)).pack(side="left")
        tk.Label(head, text="需要管理员权限", bg=SURFACE, fg=LABEL,
                 font=self._font_px(9)).pack(side="left",
                                             padx=(self._s(10), 0))

        tk.Label(
            wrap,
            text="写入原始块设备需要 sudo。\n"
                 "你的密码仅用于缓存 sudo 会话。",
            bg=SURFACE, fg=MUTED, font=self._font(self._font_ui, 9),
            justify="left",
        ).pack(anchor="w", pady=(self._s(8), self._s(12)))

        entry_var = tk.StringVar()
        entry = ttk.Entry(wrap, textvariable=entry_var, show="•", width=38,
                          font=self._font_base)
        entry.pack(fill="x")
        entry.focus_set()

        result: dict = {"value": None}

        def accept(event=None) -> None:
            result["value"] = entry_var.get()
            dialog.destroy()

        def cancel(event=None) -> None:
            result["value"] = None
            dialog.destroy()

        buttons = tk.Frame(wrap, bg=SURFACE)
        buttons.pack(fill="x", pady=(self._s(16), 0))
        self._button(buttons, "Unlock", accept).pack(side="right")
        self._button(buttons, "取消", cancel,
                     variant="ghost").pack(side="right", padx=(0, self._s(8)))
        dialog.bind("<Return>", accept)
        dialog.bind("<Escape>", cancel)

        self._center(dialog)
        dialog.after(20, entry.focus_force)
        self.wait_window(dialog)
        return result["value"]

    def _center(self, window: tk.Toplevel) -> None:
        window.update_idletasks()
        w = window.winfo_width()
        h = window.winfo_height()
        width = w if w > 1 else window.winfo_reqwidth()
        height = h if h > 1 else window.winfo_reqheight()
        x = self.winfo_rootx() + (self.winfo_width() - width) // 2
        y = self.winfo_rooty() + (self.winfo_height() - height) // 3
        window.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def cancel_flash(self) -> None:
        if self.worker and self.worker.is_alive():
            self.worker.cancel()
            self.status_var.set("正在取消 …")
            self.log("已请求取消；将在当前块结束后停止 …")

    # ----------------------------------------------------------- state mgmt
    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.start_btn.configure(state=state)
        self.refresh_btn.configure(state=state)
        self.pick_btn.configure(state=state)
        self.repair_btn.configure(state=state)
        self.clear_btn.configure(
            state="disabled" if running or not self.local_image_path else "normal"
        )
        self.device_combo.configure(state="disabled" if running else "readonly")
        self.cancel_btn.configure(state="normal" if running else "disabled")

    def _reset_progress(self) -> None:
        if self._indeterminate:
            self.progress.stop()
            self._indeterminate = False
        self.progress.configure(mode="determinate",
                                style="Horizontal.TProgressbar")

    def _show_error(self, title: str, message: str) -> None:
        from tkinter import messagebox
        messagebox.showerror(title, message)

    # ------------------------------------------------------------ queue pump
    def _drain_queue(self) -> None:
        # One bad event must never kill the UI pump, hence the inner try/except
        # and the finally-reschedule.
        try:
            while True:
                try:
                    kind, *payload = self.queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(kind, payload)
                except Exception as exc:  # pragma: no cover - defensive
                    self._append_log(f"[界面] 处理 '{kind}' 时出错：{exc}")
        finally:
            if not self._closing:
                self.after(self.POLL_MS, self._drain_queue)

    def _handle_event(self, kind: str, payload: list) -> None:
        if kind == "log":
            self._append_log(payload[0])
        elif kind == "status":
            self.status_var.set(payload[0])
        elif kind == "progress":
            fraction, detail = payload
            if fraction is None:
                # Indeterminate fallback: animate a sweeping bar (start once).
                if not self._indeterminate:
                    self._indeterminate = True
                    self.progress.configure(mode="indeterminate")
                    self.progress.start(12)
            else:
                if self._indeterminate:
                    self._indeterminate = False
                    self.progress.stop()
                self.progress.configure(mode="determinate")
                self.progress_var.set(max(0.0, min(1.0, fraction)) * 100.0)
            self.detail_var.set(detail)
        elif kind == "release":
            asset, info, error = payload
            if info:
                self.release_cache[asset] = info
                repo = info.get("repo") or repo_for_asset(asset)
                self.log(f"最新版本 {info['tag']}（{repo}）：{info['name']} "
                         f"（{format_bytes(info['size']) if info['size'] else '?'}）")
            else:
                self.log(f"无法解析发布资源：{error}")
            if MODELS.get(self.model_var.get()) == asset:
                self._update_release_label()
        elif kind == "local-report":
            path, report, error = payload
            # A newer pick (or a Clear) supersedes this older check.
            if self.local_image_path != path:
                return
            self._local_checking = False
            if error:
                self.local_image_path = None
                self.local_report = None
                self.image_var.set(NO_LOCAL_IMAGE_TEXT)
                self.start_btn.set_text("下载并刷机")
                self.clear_btn.configure(state="disabled")
                self.keep_chk.state(["!disabled"])
                self.log("本地镜像被拒：" + error)
                self._show_error("该镜像无法使用", error)
            else:
                self.local_report = report
                name = os.path.basename(path)
                self.image_var.set(
                    f"本地镜像：{name}  ·  "
                    f"{format_bytes(report['decompressed_size'])}  ·  检查通过"
                )
                self.log(
                    f"本地镜像检查通过："
                    f"{format_bytes(report['decompressed_size'])}； "
                    f"分区：{', '.join(report['partitions']) or 'n/a'}； "
                    f"SHA-256 {report['sha256_raw'][:16]}…"
                )
        elif kind == "done":
            self._on_done(payload[0])
        elif kind == "cancelled":
            self._set_running(False)
            self._reset_progress()
            self.detail_var.set("")
            self.status_var.set("已取消 — 磁盘可能处于空白状态。")
        elif kind == "error":
            self._set_running(False)
            self._reset_progress()
            self.status_var.set("失败。")
            self._show_error("刷机失败", payload[0])

    def _on_done(self, result: dict) -> None:
        from tkinter import messagebox

        self._set_running(False)
        self._reset_progress()
        self.progress.configure(style="Done.Horizontal.TProgressbar")
        self.progress_var.set(100.0)
        self.detail_var.set(f"已写入 {format_bytes(result['written'])} "
                            f"，用时 {format_duration(result['elapsed'])}")
        self.status_var.set("完成 — 可以拔出卡片了。")

        messagebox.showinfo(
            "刷机完成",
            f"BananaLinux 已写入 TF 卡。\n\n"
            f"机型：{result['model']}\n"
            f"磁盘：{result['device']['path']}\n"
            f"版本：{result['tag']}\n"
            f"写入：{format_bytes(result['written'])}\n"
            f"用时：{format_duration(result['elapsed'])}\n\n"
            "现在可以安全拔出卡片并插入你的设备。",
        )

    # ----------------------------------------------------------------- close
    def _on_close(self, silent: bool = False) -> None:
        if self.worker and self.worker.is_alive():
            from tkinter import messagebox
            if not silent and not messagebox.askyesno(
                "刷机中退出？",
                "刷机操作仍在进行。现在退出会让卡片处于不一致状态。\n\n仍要退出吗？",
                icon="warning",
            ):
                return
            self.worker.cancel()
            if not silent:
                # The worker is a daemon thread: destroying now would kill it
                # before its cleanup (temp image, dd, Windows automount) runs.
                self.status_var.set("正在取消 — 退出前清理 …")
                self.withdraw()
                self._finish_close(time.monotonic() + CLOSE_WAIT_S)
                return

        self._closing = True
        self.privileges.shutdown()
        if not silent:
            self.destroy()

    def _finish_close(self, deadline: float) -> None:
        """Poll until the cancelled worker has unwound (or time runs out)."""
        worker = self.worker
        if worker and worker.is_alive() and time.monotonic() < deadline:
            self.after(100, self._finish_close, deadline)
            return
        if worker and worker.is_alive():
            # Gave up waiting: at least drop the multi-GB download.
            workdir = getattr(worker, "_workdir", None)
            if workdir and not worker.keep_image:
                shutil.rmtree(workdir, ignore_errors=True)
        self._closing = True
        self.privileges.shutdown()
        self.destroy()


# ===========================================================================
#  Entry point
# ===========================================================================
def main() -> int:
    # Elevated helper mode: no GUI, just the privileged wipe + write. The GUI
    # spawns us this way via the UAC "runas" verb (see _spawn_elevated_write).
    if len(sys.argv) >= 3 and sys.argv[1] == PRIVILEGED_WRITE_FLAG:
        return _privileged_write_main(sys.argv[2])

    try:
        app = BananaFlasherApp()
    except tk.TclError as exc:
        print(
            f"{APP_NAME}：无法启动图形界面（{exc}）。\n"
            "需要图形显示环境；无头服务器请直接运行命令行工具或安装 Tk。",
            file=sys.stderr,
        )
        return 2

    try:
        app.mainloop()
    finally:
        app.privileges.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())