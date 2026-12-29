"""Stealth Chrome launcher.

Wires the umbra stealth pipeline onto a nodriver-managed real Chrome process:

    Chrome flags  →  nodriver/uc patches the binary tells (cdc_, navigator.webdriver)
                  →  umbra stealth payload (Page.addScriptToEvaluateOnNewDocument)
                  →  CDP timezone / locale / UA-client-hints override
                  →  Fetch.enable + tracker blocklist

Why this stack and not just a stealth library: we need every layer because
detectors stack their checks. Chrome flags fix process-level tells, nodriver
fixes the bigger automation properties, our payload fixes the per-page
fingerprint surfaces (canvas/audio/WebGL noise, isTrusted, ICE filter), and
the network layer kills the trackers that would otherwise re-fingerprint.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import nodriver as uc

from umbra.nodriver_patch import apply as _apply_nodriver_patches
from umbra.orphans import install_pdeathsig as _install_pdeathsig
from umbra.stealth.blocklist import is_blocked
from umbra.stealth.inject import install as install_stealth
from umbra.tailscale import ExitNode


# Chrome dies with this server however it ends (SIGKILL, a closed SSH session): no
# orphan left burning CPU. Once, before any per-browser wrapper (the LD_PRELOAD shim's
# saves and restores the spawner around itself).
_install_pdeathsig()

# Patch nodriver before any Connection or Cookie object is created.
# Fixes: (1) listener task dying on parser exceptions, (2) Cookie.from_json
# requiring the dropped sameParty field. See umbra/nodriver_patch.py.
_apply_nodriver_patches()

log = logging.getLogger("umbra.browser")


# Silence cosmetic CDP-schema-lag warnings from nodriver.
# Chrome 146+ added new fields (privateNetworkRequestPolicy, etc.) to events
# nodriver hasn't updated its parser for. The events still arrive and parse
# correctly except for those new fields — nodriver logs a KeyError per event
# but no functionality breaks. Suppress at the source so the log stays
# readable. If you hit a real CDP issue, remove this filter to debug.
class _NodriverSchemaFilter(logging.Filter):
    _NOISY_KEYS = ("privateNetworkRequestPolicy",)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        return not any(k in msg for k in self._NOISY_KEYS)


_nodriver_log = logging.getLogger("nodriver.core.connection")
_nodriver_log.addFilter(_NodriverSchemaFilter())


def _windows_exe_version(path: str) -> str | None:
    """File version of a Windows exe (e.g. '146.0.7680.177'), without running it."""
    try:
        import ctypes
        from ctypes import wintypes

        ver = ctypes.WinDLL("version")
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return None
        ptr, length = ctypes.c_void_p(), wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return None
        # VS_FIXEDFILEINFO: dwFileVersionMS / dwFileVersionLS are the 3rd and 4th DWORDs.
        info = ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD * 4)).contents
        ms, ls = info[2], info[3]
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except (OSError, AttributeError, ValueError):
        return None


def _detect_chrome_version(chrome_path: str | None) -> str:
    """Run `chrome --version` to get the actual installed Chromium version.

    Returns a string like '146.0.7339.16'. Falls back to '146.0.7339.16' if
    detection fails — keeps us on a recent stable that won't trip
    version-too-old heuristics. We MUST match the version we claim in our
    UA + UA-CH headers to whatever the underlying Chromium ships, otherwise
    detectors compare e.g. UA=146 vs an internal API surface that screams
    "this is actually 145".
    """
    fallback = "146.0.7339.16"
    if os.name == "nt":
        # On Windows `chrome.exe --version` prints nothing and opens a visible
        # browser window instead, so read the version from the exe's resource.
        if not chrome_path:  # stock: the browser nodriver is about to launch
            with contextlib.suppress(Exception):
                chrome_path = uc.core.config.find_chrome_executable()
        version = _windows_exe_version(chrome_path) if chrome_path else None
        if version:
            return version
        log.warning("could not detect Chrome version, falling back to %s", fallback)
        return fallback
    candidates = [chrome_path] if chrome_path else [
        "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
        "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
    ]
    for c in candidates:
        if not c:
            continue
        try:
            out = subprocess.run([c, "--version"], capture_output=True, text=True, timeout=3)
            m = re.search(r"(\d+)\.(\d+)\.(\d+)\.(\d+)", out.stdout)
            if m:
                return ".".join(m.groups())
        except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
            continue
    log.warning("could not detect Chrome version, falling back to %s", fallback)
    return fallback


def _ensure_display() -> None:
    """Point a headed Chrome at the desktop when the server has no display env.

    A server started from a tty/ssh/systemd session inherits no DISPLAY or
    WAYLAND_DISPLAY, so a headed Chrome has nowhere to draw even though the
    user's desktop is right there. Borrow the desktop's X server (XWayland
    included) or, failing that, its Wayland socket.
    """
    if os.name == "nt":  # no X/Wayland: windows open on the desktop directly
        return
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return
    with contextlib.suppress(OSError):
        xs = sorted(n for n in os.listdir("/tmp/.X11-unix") if re.fullmatch(r"X\d+", n))
        if xs:
            os.environ["DISPLAY"] = ":" + xs[0][1:]
            log.info("no display in env — using X display %s", os.environ["DISPLAY"])
            return
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    with contextlib.suppress(OSError):
        ws = sorted(n for n in os.listdir(rt) if re.fullmatch(r"wayland-\d+", n))
        if ws:
            os.environ["WAYLAND_DISPLAY"] = ws[0]
            log.info("no display in env — using Wayland socket %s", ws[0])
            return
    log.warning("headed Chrome requested but no X or Wayland display found")


_LAUNCH_TIMEOUT = 30.0


async def _start_chrome(browser: uc.Browser) -> None:
    """Start Chrome, giving a slow one up to _LAUNCH_TIMEOUT to open its port.

    nodriver polls the debug port for under 3 seconds and then raises "Failed to
    connect to browser ... running as root", with Chrome still starting. On a
    busy machine a headed Chrome routinely needs longer than that.
    """
    try:
        await browser.start()
        return
    except Exception:
        proc = browser._process
        if proc is None or browser.info:  # never launched, or failed after connecting
            raise
    cfg = browser.config
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LAUNCH_TIMEOUT
    while proc.returncode is None and loop.time() < deadline:
        try:
            _, writer = await asyncio.open_connection(cfg.host, cfg.port)
        except OSError:
            await asyncio.sleep(0.1)
            continue
        writer.close()
        # host/port are set by now, so with no process nodriver's start()
        # connects to the running Chrome instead of launching another.
        pid = browser._process_pid
        browser._process = browser._process_pid = None
        try:
            await browser.start()
        finally:
            browser._process, browser._process_pid = proc, pid
        return
    if proc.returncode is not None:
        raise RuntimeError(f"Chrome exited with code {proc.returncode} during startup")
    raise RuntimeError(f"Chrome did not open its debug port within {_LAUNCH_TIMEOUT:.0f}s")


def _assert_profile_free(user_data_dir: str) -> None:
    """Refuse to launch on a profile another Chrome already holds.

    Chrome guards a profile with a SingletonLock symlink; a second process
    pointed at the same directory either bounces the request to the running
    instance or dies, and nodriver then waits on a debug port that never
    opens. Failing here says which directory is busy instead.
    """
    lock = os.path.join(user_data_dir, "SingletonLock")
    if not os.path.islink(lock) and not os.path.exists(lock):
        return
    holder = ""
    with contextlib.suppress(OSError):
        holder = os.readlink(lock)          # "hostname-<pid>"
    pid = holder.rsplit("-", 1)[-1] if "-" in holder else ""
    if pid.isdigit() and os.path.exists(f"/proc/{pid}"):
        raise RuntimeError(
            f"profile {user_data_dir!r} is in use by a running Chrome (pid {pid}) "
            f"— close that Chrome, or copy the profile directory and point at "
            f"the copy"
        )
    log.info("stale SingletonLock in %s (no live holder) — launching anyway",
             user_data_dir)


def _windows_platform_version(build: int) -> str:
    """UA-CH platformVersion for a Windows build.

    Chrome reports the UniversalApiContract version here, not the NT version:
    13 and up means Windows 11.
    """
    for min_build, contract in ((26100, 19), (22621, 15), (22000, 14)):
        if build >= min_build:
            return f"{contract}.0.0"
    return "10.0.0"


def _build_ua(version: str) -> str:
    """Chrome UA for this OS and the detected version. No 'HeadlessChrome'."""
    system = "Windows NT 10.0; Win64; x64" if sys.platform == "win32" else "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({system}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version} Safari/537.36"
    )


def _ua_brands(version: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """(brands, fullVersionList) as Chrome itself builds them for this version.

    The placeholder brand, its version and the order all depend on the major version:
    see GenerateBrandVersionList in Chromium's components/embedder_support/user_agent_utils.cc.
    """
    major = version.split(".")[0]
    seed = int(major)
    chars = (" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_")
    placeholder = f"Not{chars[seed % 11]}A{chars[(seed + 1) % 11]}Brand"
    placeholder_version = ("8", "99", "24")[seed % 3]
    order = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))[seed % 6]

    def ordered(placeholder_v: str, v: str) -> list[dict[str, str]]:
        out: list[dict[str, str]] = [{}, {}, {}]
        for slot, brand, brand_v in zip(order, (placeholder, "Chromium", "Google Chrome"),
                                        (placeholder_v, v, v)):
            out[slot] = {"brand": brand, "version": brand_v}
        return out

    return ordered(placeholder_version, major), ordered(f"{placeholder_version}.0.0.0", version)


def _ua_metadata(version: str) -> dict[str, Any]:
    """Build UA-Client-Hints metadata matching the version.

    Sent via CDP `Network.setUserAgentOverride` so getHighEntropyValues()
    returns values consistent with the UA string. Mismatch here is the
    single biggest cross-check detectors run.
    """
    brands, full_version_list = _ua_brands(version)
    platform, platform_version = "Linux", ""  # Chrome sends no version on Linux
    if sys.platform == "win32":
        platform = "Windows"
        platform_version = _windows_platform_version(sys.getwindowsversion().build)
    return {
        "brands": brands,
        "fullVersionList": full_version_list,
        "fullVersion": version,
        "platform": platform,
        "platformVersion": platform_version,
        "architecture": "x86",
        "model": "",
        "mobile": False,
        "bitness": "64",
        "wow64": False,
    }


# Realistic Chrome flag set — every flag here either fixes an automation tell
# OR is a flag a real Chrome install would have. NOT included on purpose:
#   --headless / --headless=new : `headless=new` still has detectable tells in
#       Chrome 120+ (see github.com/berstend/puppeteer-extra/issues/740). Run
#       under Xvfb in containers instead.
#   --disable-gpu : real Chrome has a GPU process. Absence is a tell.
#   --no-sandbox  : added conditionally only when running as root/in Docker.
#   --single-process : real Chrome is multi-process. Major tell.
#   --mute-audio : real Chrome doesn't mute itself.

_BASE_FLAGS: tuple[str, ...] = (
    # The single most important automation-tell fix. Drops the cdc_ markers
    # Chromium adds when launched under DevTools control.
    "--disable-blink-features=AutomationControlled",
    # First-run wizards & defaults UI — never appear on a real used profile.
    "--no-first-run",
    "--no-default-browser-check",
    "--no-service-autorun",
    "--disable-default-apps",
    # Avoid OS-level credential prompts that would freeze the process.
    "--password-store=basic",
    "--use-mock-keychain",
    # Disable features that send telemetry or change behavior in ways
    # detectable to fingerprinting scripts. Big union of what's safe to
    # disable without changing user-visible behavior.
    "--disable-features="
    "Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider,"
    "CalculateNativeWinOcclusion,InterestFeedContentSuggestions,"
    "CertificateTransparencyComponentUpdater,AutofillServerCommunication,"
    "PrivacySandboxSettings4,ChromeWhatsNewUI,SidePanelPinning",
    # Keep network in-process to avoid an extra service worker that some
    # detectors enumerate. Same behavior real Chrome has by default.
    "--enable-features=NetworkService,NetworkServiceInProcess",
    # Without Vulkan, Cloudflare Turnstile fails a fresh profile with 600010
    # before the checkbox ever shows (seen on Linux, Intel/Mesa); with it the
    # challenge goes interactive and passes on a human click.
    "--enable-features=Vulkan",
    # Behavioral: don't throttle backgrounded tabs (we automate them).
    "--disable-ipc-flooding-protection",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-background-timer-throttling",
    # Color profile consistency — varies per OS, force srgb to avoid leaks.
    "--force-color-profile=srgb",
    # Metrics: opt out without disabling the subsystem (which itself is a tell).
    "--metrics-recording-only",
)

# Headless mode that uses REAL GPU via ANGLE/Vulkan — no SwiftShader fallback.
# Adding `--headless=new` (Chrome 109+) plus the ANGLE backend forces Chrome to
# open offscreen contexts on the actual GPU device. Result: WebGL UNMASKED_*
# returns the host GPU (not "SwiftShader Device"), eliminating the only
# headless tell sannysoft caught us on. Auto-applied when headless=True.
_HEADLESS_GPU_FLAGS: tuple[str, ...] = (
    "--headless=new",
    "--use-gl=angle",
    "--use-angle=vulkan",
    # Fallback for systems without Vulkan: ANGLE auto-degrades to GL
    "--enable-features=VulkanFromANGLE",
)

# Memory-conscious flag set — opt-in via `low_memory=True`. Cuts ~80-150MB of
# resident RAM by disabling features whose absence isn't detectable. Trade-off:
# slightly slower page loads (back/forward cache off, prefetch off). Stealth
# impact: zero — these features being off is plausible for a low-end laptop.
# Things we deliberately do NOT disable here because they ARE detectable:
#   --single-process / --renderer-process-limit=1  → real Chrome is multi-process
#   --js-flags=--max-old-space-size=64             → performance.memory leaks it
#   --disable-gpu                                  → real Chrome has GPU process
_LOW_MEMORY_FLAGS: tuple[str, ...] = (
    "--disable-features="
    "BackForwardCache,InterestFeedV2,GlobalMediaControls,InterestFeedContentSuggestions,"
    "MediaRouter,DialMediaRouteProvider,Translate,OptimizationHints,"
    "WebUITabStrip,SidePanelPinning,ChromeWhatsNewUI",
    # Realistic V8 heap cap (low-end laptop). 512MB is plausible — performance.memory
    # reports it but a "real low-end Chrome" would too. Below ~256MB starts looking
    # constrained; 512 is the sweet spot.
    "--js-flags=--max-old-space-size=512",
    # Kill BFC explicitly (some Chrome versions ignore the disable-features list
    # for this one). 50-100MB savings on tabs that navigate.
    "--disable-back-forward-cache",
    # No prefetch / preload — fewer speculative network requests, less RAM.
    "--disable-features=NetworkPrediction",
    # Disable the partition allocator overhead path (small win).
    "--disable-features=ScrollbarColor,PartitionAllocLargeEmptySlotSpanRing",
)


# Chromium keeps only the LAST occurrence of a switch, so two
# `--enable-features=` flags silently drop the first list. These list-valued
# switches are merged instead; each maps to its opposite.
_LIST_SWITCHES: dict[str, str] = {
    "--enable-features": "--disable-features",
    "--disable-features": "--enable-features",
    "--enable-blink-features": "--disable-blink-features",
    "--disable-blink-features": "--enable-blink-features",
}


def finalize_flags(flags: list[str]) -> list[str]:
    """Resolve a flag list so that LATER flags win, explicitly:

    - list switches (--enable-features, --disable-features, blink variants)
      are merged into one occurrence each; naming a feature in the opposite
      list later removes it from the earlier one
    - any other repeated `--switch[=value]` keeps only its last occurrence
    - `!--switch` drops every earlier occurrence of `--switch`
    """
    lists: dict[str, list[str]] = {}
    out: list[str] = []
    for f in flags:
        if f.startswith("!--"):
            name = f[1:].partition("=")[0]
            out = [o for o in out if o.partition("=")[0] != name]
            lists.pop(name, None)
            continue
        name, _, value = f.partition("=")
        if name in _LIST_SWITCHES:
            if name not in lists:
                lists[name] = []
                out.append(name)  # placeholder, filled below
            other = lists.get(_LIST_SWITCHES[name], [])
            for item in value.split(","):
                if not item:
                    continue
                if item in other:
                    other.remove(item)
                if item not in lists[name]:
                    lists[name].append(item)
            continue
        if name.startswith("--"):
            out = [o for o in out if o.partition("=")[0] != name]
        out.append(f)
    return [
        (f"{o}={','.join(lists[o])}" if o in lists else o)
        for o in out
        if not (o in lists and not lists[o])
    ]


@dataclass
class StealthOptions:
    """Configuration for a stealth Chrome session."""

    # Identity
    user_agent: str | None = None  # None = let nodriver pick the matching real Chrome UA
    timezone: str | None = None    # IANA, e.g. "America/New_York"
    locale: str = "en-US"
    accept_languages: str = "en-US,en;q=0.9"

    # Network
    proxy: str | None = None       # e.g. "http://user:pass@host:port" or "socks5://..."
    exit_node: str | None = None   # Tailscale exit node, see umbra.tailscale
    block_trackers: bool = True
    block_resources: tuple[str, ...] = ()  # e.g. ("Image", "Media", "Font") for fast scraping

    # Proxy pool — when set, takes precedence over `proxy`. Pool picks one
    # entry per browser; creds (if any) are wired via CDP Fetch.authRequired
    # (Chrome's --proxy-server flag strips inline auth, so we can't put them
    # in the URL).
    proxy_pool: Any = None         # ProxyPool | None — Any to avoid import cycle
    proxy_country: str | None = None  # ISO-3166 alpha-2 filter when picking
    proxy_tag: str | None = None      # tag filter (e.g. "residential")

    # Stealth payload mode:
    #   "minimal" (default) → only fix automation tells, mimic vanilla Chrome.
    #     Best for production bot evasion (CF, DataDome, creepjs ~0%/0%).
    #   "full" → minimal + canvas/audio/WebGL/font/WebRTC per-session noise.
    #     Best for anti-tracking / privacy where uniqueness matters more than
    #     looking-like-vanilla-Chrome.
    stealth_mode: str = "minimal"

    # Process
    headless: bool = False          # default False — most stealth assumes a display
    user_data_dir: str | None = None
    # Which profile inside user_data_dir to open ('Default', 'Profile 1', …).
    # Chrome's own flag name, kept verbatim so it matches what users see in
    # chrome://version under "Profile Path".
    profile_directory: str | None = None
    # Short names from umbra.extensions.KNOWN ('ublock-lite'). Loading one
    # forces a visible window — Chrome ignores --load-extension in headless.
    extensions: list[str] = field(default_factory=list)
    # Headed only: group every tab under this name in the tab strip (via a
    # generated extension). Ignored headless — there's no tab strip to show.
    tab_group: str | None = None
    chrome_path: str | None = None  # nodriver auto-detects if None
    extra_args: list[str] = field(default_factory=list)
    window_size: tuple[int, int] = (1920, 1080)

    # Chromium binary selection:
    #   "cloak"  (default) → CloakBrowser patched build (canvas/audio/webgl/
    #            font/gpu/webrtc/screen/timing C++ patches). Auto-downloaded
    #            on first spawn into ~/.umbra/cloak/<tag>/. Beats JS shims.
    #   "stock" → use the system chromium (chrome_path or auto-detect).
    #   "<path>" → absolute path to a chromium binary (overrides chrome_path).
    # Env overrides:
    #   UMBRA_NO_CLOAK=1   → force stock even if chromium="cloak"
    #   UMBRA_CLOAK_BINARY=<path> → use this binary as cloak (skip DL)
    # Unsupported platforms (mac-x64, win-arm64, exotic arches) fall back to
    # stock with a warning instead of raising.
    chromium: str = "cloak"

    # Performance / footprint
    #   low_memory=True: cut ~80-150MB resident RAM via plausible feature
    #     disables. Stealth-neutral. Use for parallel session farms or
    #     resource-constrained hosts.
    low_memory: bool = False
    #   ld_preload_shim: path to libumbra_shim.so (built via `make` in
    #     umbra/native/). When set, applied as LD_PRELOAD on the Chrome
    #     subprocess to block dlopen of unused libs (libcups, libsmbclient,
    #     etc) and intercept getenv probes that leak headless presence.
    ld_preload_shim: str | None = None


class StealthBrowser:
    """One Chrome process, one stealth pipeline."""

    def __init__(self, options: StealthOptions | None = None):
        self.options = options or StealthOptions()
        # Flags umbra passed to Chrome (after merging), set by start().
        self.launch_flags: list[str] = []
        self._browser: uc.Browser | None = None
        self._tabs: list[Any] = []
        # The tab Chrome opens on launch (already stealth-configured). The
        # first new_tab() claims it instead of leaving an empty tab behind.
        self._launch_tab: Any = None
        self._chrome_version: str | None = None
        self._ua: str | None = None
        self._ua_meta: dict[str, Any] | None = None
        # Proxy-pool plumbing — populated in start() when options.proxy_pool set.
        self._pool_browser_id: str | None = None
        self._pool_entry: Any = None      # ProxyEntry held for this session
        self._proxy_creds: tuple[str, str] | None = None  # (user, pass) for CDP auth
        self._exit_node: ExitNode | None = None
        # Set during start() — True when chrome_path was resolved from cloak
        # cache (or env). Read by _configure_tab → inject.install to skip JS
        # shims that overlap with cloak's native patches.
        self._cloak_active: bool = False

    @property
    def browser(self) -> uc.Browser:
        if self._browser is None:
            raise RuntimeError("StealthBrowser not started — call await start() first")
        return self._browser

    def is_alive(self) -> bool:
        """True when Chrome is still usable for opening tabs.

        Chrome exits once its LAST tab closes, so a browser with zero targets
        is dead even though `_process.returncode` is often still None (nobody
        reaped it). Reusing one raises ConnectionRefusedError on the next CDP
        call, so callers must re-launch instead.
        """
        b = self._browser
        if b is None or b.stopped:
            return False
        if self._exit_node is not None and not self._exit_node.is_alive():
            return False
        return bool(b.tabs)

    @staticmethod
    def _cloak_prompt_install() -> bool:
        """Ask the user (TTY only) whether to install cloak now.

        Returns True iff the user agreed and the install succeeded. Persists
        a `.declined` marker in the cache root when the user says no, so we
        don't prompt again on subsequent spawns. Non-interactive callers
        (no TTY, MCP/HTTP server, CI) silently return False.
        """
        import sys as _sys
        from umbra.cloak import CloakUnavailable, install_latest
        from umbra.cloak.loader import cache_root

        root = cache_root()
        declined = root / ".declined"
        if declined.exists():
            return False
        if not (_sys.stdin.isatty() and _sys.stderr.isatty()):
            return False
        try:
            print(
                "\nCloakBrowser is not installed. It's a patched chromium build "
                "that beats JS-shim stealth via native C++ patches.",
                file=_sys.stderr,
            )
            print(
                "Install now? (~80 MB download, cached to ~/.umbra/cloak/) [Y/n] ",
                end="", file=_sys.stderr, flush=True,
            )
            ans = _sys.stdin.readline().strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if ans not in ("", "y", "yes"):
            try:
                root.mkdir(parents=True, exist_ok=True)
                declined.write_text(
                    "user declined cloak install — remove this file to re-prompt\n"
                )
                print(
                    "skipping cloak — to install later: `python -m umbra --setup`",
                    file=_sys.stderr,
                )
            except OSError:
                pass
            return False
        print("downloading CloakBrowser ...", file=_sys.stderr, flush=True)
        try:
            install_latest()
        except CloakUnavailable as e:
            print(f"cloak install failed: {e}", file=_sys.stderr)
            return False
        return True

    def _resolve_chromium_binary(self) -> Any:
        """Pick the chromium binary per `chromium=` option + env overrides.

        Returns a pathlib.Path (or None when caller should leave the existing
        chrome_path / nodriver auto-detect in place).

        Resolution order, highest priority first:
          1. env UMBRA_NO_CLOAK=1                  → stock (None)
          2. opts.chromium = "<absolute path>"     → that path
          3. opts.chromium = "stock"               → stock (None)
          4. env UMBRA_CLOAK_BINARY=<path>         → that path (no DL)
          5. opts.chromium = "cloak" (default)     → resolve+install cloak
        On any cloak failure (unsupported platform / DL error) we log a
        warning and return None so the caller falls back to stock.
        """
        if os.environ.get("UMBRA_NO_CLOAK"):
            log.info("UMBRA_NO_CLOAK set — using stock chromium")
            return None

        choice = (self.options.chromium or "cloak").strip()
        # Treat an absolute / explicit path as a manual override.
        if choice not in ("cloak", "stock") and choice:
            from pathlib import Path as _P
            p = _P(choice).expanduser()
            if not p.is_file():
                log.warning("chromium=%r not found — falling back to stock", choice)
                return None
            return p

        if choice == "stock":
            return None

        # cloak path.
        try:
            from umbra.cloak import CloakUnavailable, resolve_cloak_binary
        except Exception as e:  # noqa: BLE001
            log.warning("cloak loader import failed (%s) — using stock", e)
            return None
        # No silent auto-download. Try the cache first; if empty AND we're on
        # an interactive TTY, prompt the user once. Non-TTY callers (MCP/HTTP
        # server, CI) get a warn-and-fall-back so spawn doesn't hang.
        try:
            return resolve_cloak_binary(auto_download=False)
        except CloakUnavailable:
            pass
        if self._cloak_prompt_install():
            try:
                return resolve_cloak_binary(auto_download=False)
            except CloakUnavailable as e:
                log.warning("cloak install reported ok but resolve failed: %s", e)
                return None
        log.warning(
            "CloakBrowser not installed — using stock chromium. "
            "Run `python -m umbra --setup` to fetch the patched build.",
        )
        return None

    async def start(self) -> uc.Browser:
        if not self.options.exit_node:
            return await self._launch()
        if self.options.proxy or self.options.proxy_pool is not None:
            raise ValueError("exit_node and proxy can't be combined")
        self._exit_node = ExitNode(self.options.exit_node, self.options.tab_group or "browser")
        try:
            await self._exit_node.start()
            return await self._launch()
        except BaseException:
            await self.stop()
            raise

    async def _launch(self) -> uc.Browser:
        opts = self.options
        flags: list[str] = list(_BASE_FLAGS)

        # Headless mode: force --headless=new with ANGLE/Vulkan so the GPU
        # process uses the host's REAL GPU (not SwiftShader). Eliminates the
        # WebGL Renderer headless tell that sannysoft and creepjs catch.
        if opts.headless:
            flags.extend(_HEADLESS_GPU_FLAGS)

        # Memory-conscious flags (opt-in).
        if opts.low_memory:
            flags.extend(_LOW_MEMORY_FLAGS)

        # Resolve chromium binary selection. cloak wins by default — its C++
        # patches against canvas/audio/webgl/font/gpu/webrtc surfaces beat our
        # JS shims because detectors check the underlying API surface, not
        # property values. JS shims are layered on top only for tells that
        # live purely in JS-land (navigator.webdriver etc.); the per-surface
        # noise is short-circuited when cloak is active so we don't
        # double-fingerprint the page.
        cloak_path = self._resolve_chromium_binary()
        if cloak_path is not None:
            # Override chrome_path; downstream detect_chrome_version + nodriver
            # use this path.
            opts.chrome_path = str(cloak_path)
            self._cloak_active = True
        else:
            self._cloak_active = False

        # Detect actual Chrome version → build matching UA + UA-CH metadata.
        # We MUST pin all three (UA string, UA-CH brands, UA-CH fullVersionList)
        # to the same version, or detectors flag the inconsistency.
        self._chrome_version = _detect_chrome_version(opts.chrome_path)
        self._ua = opts.user_agent or _build_ua(self._chrome_version)
        self._ua_meta = _ua_metadata(self._chrome_version)
        flags.append(f"--user-agent={self._ua}")
        log.info("Chrome %s detected; UA pinned (low_memory=%s)", self._chrome_version, opts.low_memory)

        # LD_PRELOAD shim: block chrome from dlopen'ing libs it doesn't need
        # (libcups, libsmbclient, libsecret, libcanberra, libnotify, libpci...).
        # Cuts another 20-40MB resident RAM. Caller must point this at a built
        # libumbra_shim.so — see umbra/native/ for source + Makefile.
        #
        # Implementation: nodriver calls create_subprocess_exec without an
        # explicit env= parameter. asyncio inherits os.environ in that case
        # by default, BUT in practice LD_PRELOAD does not always propagate
        # to the chrome process tree (asyncio internals or chrome-sandbox
        # scrubbing). We monkey-patch the asyncio spawner to pass env
        # explicitly while a shim is active. Patch is restored on stop().
        if opts.ld_preload_shim:
            existing = os.environ.get("LD_PRELOAD", "")
            new_preload = f"{opts.ld_preload_shim}:{existing}".rstrip(":")
            os.environ["LD_PRELOAD"] = new_preload
            self._orig_subprocess_spawner = asyncio.create_subprocess_exec

            async def _spawn_with_env(*args: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("env", os.environ.copy())
                return await self._orig_subprocess_spawner(*args, **kwargs)

            asyncio.create_subprocess_exec = _spawn_with_env  # type: ignore[assignment]
            log.info("LD_PRELOAD shim: %s", opts.ld_preload_shim)
        if opts.locale:
            flags.append(f"--lang={opts.locale}")
        # Proxy: pool wins over single-proxy. Pool gives us a creds-stripped
        # URL for the flag (Chrome strips inline auth anyway) + a (user, pass)
        # tuple we install via CDP Fetch.authRequired in _configure_tab.
        if opts.proxy_pool is not None:
            bid = self._pool_browser_id or f"sb-{id(self):x}"
            self._pool_browser_id = bid
            entry = await opts.proxy_pool.acquire(
                bid, country=opts.proxy_country, tag=opts.proxy_tag,
            )
            self._pool_entry = entry
            flags.append(f"--proxy-server={entry.chrome_flag_url()}")
            user = entry.effective_username()
            if user and entry.password:
                self._proxy_creds = (user, entry.password)
            log.info("proxy pool acquired entry %s (country=%s)",
                     entry.id, entry.country or "?")
        elif self._exit_node is not None:
            flags.append(f"--proxy-server={self._exit_node.proxy}")
            # WebRTC's UDP can't use the proxy and would show the real address.
            flags.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        elif opts.proxy:
            # Chrome's --proxy-server doesn't accept inline `user:pass@`. If
            # we pass a creds-bearing URL it silently fails the CONNECT and
            # the tab ends at chrome-error://chromewebdata/. Strip creds for
            # the flag, route them through CDP Fetch.authRequired instead
            # (same path as the pool — see chrome_flag_url() symmetry).
            try:
                import urllib.parse as _up_local
                p = _up_local.urlparse(opts.proxy)
                if p.username and p.password:
                    self._proxy_creds = (p.username, p.password)
                if p.hostname:
                    netloc = p.hostname + (f":{p.port}" if p.port else "")
                    stripped = _up_local.urlunparse(
                        (p.scheme or "http", netloc, "", "", "", "")
                    )
                    flags.append(f"--proxy-server={stripped}")
                else:
                    flags.append(f"--proxy-server={opts.proxy}")
            except Exception:  # noqa: BLE001
                flags.append(f"--proxy-server={opts.proxy}")
        if opts.window_size:
            w, h = opts.window_size
            flags.append(f"--window-size={w},{h}")

        # Container/root detection — sandboxing must be off in those envs.
        in_container = os.path.exists("/.dockerenv") or os.environ.get("UMBRA_CONTAINER")
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        if in_container or is_root:
            flags.append("--no-sandbox")
            flags.append("--disable-dev-shm-usage")
            log.info("Container/root detected — sandbox disabled")

        headed = not opts.headless or bool(opts.extensions)  # extensions force a window
        if opts.extensions or (opts.tab_group and headed):
            from umbra.extensions import ensure as _ensure_ext, tab_group_dir
            paths = [str(_ensure_ext(n)) for n in opts.extensions]
            if opts.tab_group and headed:
                paths.append(str(tab_group_dir(opts.tab_group)))
            flags.append("--load-extension=" + ",".join(paths))
            # Real Chrome ships this on; the base flag set turned it off, and
            # a blocker that never runs is worse than none.
            flags[:] = [f for f in flags if f != "--disable-extensions"]
            if opts.extensions and opts.headless:
                log.warning("extensions %s requested — headless disabled, Chrome "
                            "drops --load-extension without a window",
                            opts.extensions)
                opts.headless = False
                flags[:] = [f for f in flags if f not in _HEADLESS_GPU_FLAGS]

        if opts.user_data_dir:
            _assert_profile_free(opts.user_data_dir)
            if opts.profile_directory:
                flags.append(f"--profile-directory={opts.profile_directory}")

        # User flags go last so they override anything umbra set above.
        flags[:] = finalize_flags(flags + list(opts.extra_args))
        self.launch_flags = list(flags)
        config = uc.Config(
            headless=opts.headless,
            user_data_dir=opts.user_data_dir,
            sandbox=not (in_container or is_root),
            browser_executable_path=opts.chrome_path,
            browser_args=flags,
        )
        # `!--switch` also strips nodriver's own defaults (e.g. its
        # --disable-blink-features=AutomationControlled), so any flag can go.
        drops = {a[1:].partition("=")[0] for a in opts.extra_args if a.startswith("!--")}
        if drops:
            config._default_browser_args = [
                a for a in config._default_browser_args if a.partition("=")[0] not in drops
            ]
        if not opts.headless:
            _ensure_display()
        log.info("Launching Chrome (headless=%s, args=%d)", opts.headless, len(flags))
        self._browser = uc.Browser(config)
        # nodriver auto-creates a temp profile when user_data_dir=None and
        # KILLS the chrome process on stop() but never rmtrees it (see
        # nodriver/core/browser.py:667). Track so we can clean on stop().
        self._owned_profile_dir: str | None = None
        if not opts.user_data_dir:
            with contextlib.suppress(Exception):
                if not config.uses_custom_data_dir:
                    self._owned_profile_dir = config.user_data_dir
        try:
            await _start_chrome(self._browser)
        except BaseException:
            # The caller never gets this browser, so nobody else would stop it.
            proc = self._browser._process
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            await self.stop()
            raise
        # Install stealth on the default tab opened at launch. Subsequent
        # navigations on this tab will re-run the payload (CDP guarantees that
        # for addScriptToEvaluateOnNewDocument).
        if self._browser.tabs:
            await self._configure_tab(self._browser.tabs[0])
            self._launch_tab = self._browser.tabs[0]
        return self._browser

    async def new_tab(self, url: str = "about:blank") -> Any:
        """Open a new tab with the stealth pipeline installed BEFORE navigation.

        Flow: open at about:blank → install payload (registers preload hook) →
        navigate to target. The CDP `addScriptToEvaluateOnNewDocument` only
        fires on the NEXT navigation, so we always navigate after install
        (reloading about:blank if no other URL was requested) to guarantee
        the payload has actually run before the caller does anything.

        The very first call claims the tab Chrome already opened at launch —
        otherwise every browser is left with a stray blank tab in front.
        """
        if self._launch_tab is not None:
            tab, self._launch_tab = self._launch_tab, None  # already configured
        else:
            tab = await self.browser.get("about:blank", new_tab=True)
            await self._configure_tab(tab)
        # Trigger the preload by (re)navigating. For a real target URL this is
        # a normal navigation; for about:blank we reload to fire the hook.
        if url and url != "about:blank":
            await tab.get(url)
        else:
            await tab.reload()
        self._tabs.append(tab)
        return tab

    async def _configure_tab(self, tab: Any) -> None:
        """Install stealth payload + apply CDP overrides on a tab."""
        opts = self.options
        # If cloak is active, force minimal payload regardless of user setting.
        # Cloak's C++ patches already noise canvas/audio/webgl/font/etc at the
        # API surface — layering JS-side noise on top would (a) double-jitter
        # the fingerprint (cloak applies once, JS applies again), and (b) the
        # JS hooks themselves are detectable as stealth-lib signatures.
        # Minimal payload only strips automation tells — orthogonal to cloak.
        effective_mode = opts.stealth_mode
        if self._cloak_active and effective_mode != "minimal":
            log.info(
                "cloak active — overriding stealth_mode=%r → 'minimal' "
                "(cloak handles per-surface noise natively)",
                effective_mode,
            )
            effective_mode = "minimal"
        await install_stealth(
            tab,
            timezone=opts.timezone,
            chrome_version=self._chrome_version,
            mode=effective_mode,  # type: ignore[arg-type]
            # Pass UA-CH only when cloak is active — stock chromium honors
            # Network.setUserAgentOverride below correctly, so a JS-side
            # redefinition there would be unnecessary noise (and an extra
            # detectable hook). With cloak, its internal UA-CH stub clobbers
            # CDP's override → we re-assert from JS via defineProperty so
            # navigator.userAgentData matches the UA string we pinned.
            ua_metadata=self._ua_meta if self._cloak_active else None,
        )

        cdp = uc.cdp

        # Network.setUserAgentOverride pins UA-CH values that getHighEntropyValues()
        # returns. Without this, the JS-side UA-CH may report a different version
        # from our --user-agent flag (Chrome computes UA-CH from internals, not
        # from the flag). Send before any navigation runs. Not for a caller's own
        # user_agent: this metadata describes the local Chrome, not that UA.
        if self._ua and self._ua_meta and not opts.user_agent:
            try:
                await tab.send(cdp.network.set_user_agent_override(
                    user_agent=self._ua,
                    # Chrome adds the q-values itself here.
                    accept_language=",".join(
                        lang.split(";")[0].strip()
                        for lang in opts.accept_languages.split(",")) or None,
                    # from_json: nodriver's fields are snake_case, ours are CDP's names.
                    user_agent_metadata=cdp.emulation.UserAgentMetadata.from_json(self._ua_meta),
                ))
            except Exception as e:  # noqa: BLE001
                log.warning("could not set the UA client hints: %s", e)

        if opts.timezone:
            with contextlib.suppress(Exception):
                await tab.send(cdp.emulation.set_timezone_override(timezone_id=opts.timezone))
        if opts.locale:
            with contextlib.suppress(Exception):
                await tab.send(cdp.emulation.set_locale_override(locale=opts.locale))
        if opts.accept_languages:
            with contextlib.suppress(Exception):
                await tab.send(cdp.network.set_extra_http_headers(
                    headers=cdp.network.Headers({"Accept-Language": opts.accept_languages})
                ))

        # Wire Fetch domain if either blocking is on OR we have proxy creds
        # to answer (auth challenges fire on the same domain).
        if opts.block_trackers or opts.block_resources or self._proxy_creds:
            await self._wire_blocking(tab)

        # Console + network buffers — populated by event handlers, drained
        # via driver.utils.get_console_logs / get_network_requests.
        tab._umbra_logs = deque(maxlen=200)
        tab._umbra_requests = deque(maxlen=200)
        await self._wire_observers(tab)

    async def _wire_observers(self, tab: Any) -> None:
        """Register console + network event handlers that fill the buffers."""
        cdp = uc.cdp
        with contextlib.suppress(Exception):
            await tab.send(cdp.runtime.enable())
        with contextlib.suppress(Exception):
            await tab.send(cdp.network.enable())

        def on_console(event: Any) -> None:
            try:
                args = []
                for arg in getattr(event, "args", []) or []:
                    val = getattr(arg, "value", None)
                    if val is None:
                        val = getattr(arg, "description", "")
                    args.append(str(val)[:300])
                tab._umbra_logs.append({
                    "level": getattr(event, "type_", "log"),
                    "text": " ".join(args)[:500],
                    "ts": getattr(event, "timestamp", None),
                })
            except Exception:  # noqa: BLE001
                pass

        def on_request(event: Any) -> None:
            try:
                req = event.request
                tab._umbra_requests.append({
                    "id": str(getattr(event, "request_id", "")),
                    "url": req.url[:300],
                    "method": req.method,
                    "type": str(getattr(event, "type_", "")),
                    "ts": getattr(event, "timestamp", None),
                })
            except Exception:  # noqa: BLE001
                pass

        # Native alert/confirm/prompt/beforeunload dialogs block the renderer:
        # every Runtime.evaluate hangs until one is answered, and none of it
        # shows in the DOM or a CDP screenshot. Track it so the server can
        # surface it and answer via Page.handleJavaScriptDialog.
        tab._umbra_dialog = None

        def on_dialog_open(event: Any) -> None:
            tab._umbra_dialog = {
                "type": str(getattr(event.type_, "value", event.type_)),
                "message": (event.message or "")[:1000],
                "url": (event.url or "")[:300],
                "default_prompt": event.default_prompt,
            }

        def on_dialog_closed(_event: Any) -> None:
            tab._umbra_dialog = None

        with contextlib.suppress(Exception):
            tab.add_handler(cdp.runtime.ConsoleAPICalled, on_console)
        with contextlib.suppress(Exception):
            tab.add_handler(cdp.network.RequestWillBeSent, on_request)
        with contextlib.suppress(Exception):
            tab.add_handler(cdp.page.JavascriptDialogOpening, on_dialog_open)
            tab.add_handler(cdp.page.JavascriptDialogClosed, on_dialog_closed)
        with contextlib.suppress(Exception):
            await tab.send(cdp.page.enable())

    async def _wire_blocking(self, tab: Any) -> None:
        """Enable Fetch.enable interception and drop tracker / blocked-type requests.

        Also handles proxy auth challenges via the same Fetch domain — we
        only enable handle_auth_requests when proxy creds are set, so the
        no-proxy hot path stays event-cheap.
        """
        cdp = uc.cdp
        creds = self._proxy_creds

        # Register handlers BEFORE Fetch.enable, otherwise the first events
        # fire while we're mid-await and get dropped → tab hangs on chrome
        # error w/ no auth challenge ever delivered.
        if creds:
            user, pwd = creds

            async def _on_auth(event: Any) -> None:
                try:
                    await tab.send(cdp.fetch.continue_with_auth(
                        request_id=event.request_id,
                        auth_challenge_response=cdp.fetch.AuthChallengeResponse(
                            response="ProvideCredentials", username=user, password=pwd,
                        ),
                    ))
                except Exception as e:  # noqa: BLE001
                    log.warning("auth response failed: %s", e)

            tab.add_handler(cdp.fetch.AuthRequired, _on_auth)

        block_types = {t.lower() for t in self.options.block_resources}
        check_trackers = self.options.block_trackers

        async def _on_request(event: Any) -> None:
            # Defer to RouteEngine if it has taken ownership (server.py routes/HAR
            # tools install RouteEngine which integrates tracker+resource blocking).
            if getattr(tab, "_umbra_route_engine_owns", False):
                return
            req = event.request
            url = req.url
            # event.resource_type is a CDP enum (not str); coerce safely.
            rt_obj = getattr(event, "resource_type", None)
            rtype = str(rt_obj).lower() if rt_obj else ""
            try:
                if check_trackers and is_blocked(url):
                    await tab.send(cdp.fetch.fail_request(
                        request_id=event.request_id, error_reason=cdp.network.ErrorReason.BLOCKED_BY_CLIENT
                    ))
                    return
                if rtype and rtype in block_types:
                    await tab.send(cdp.fetch.fail_request(
                        request_id=event.request_id, error_reason=cdp.network.ErrorReason.BLOCKED_BY_CLIENT
                    ))
                    return
                await tab.send(cdp.fetch.continue_request(request_id=event.request_id))
            except Exception as e:  # noqa: BLE001
                log.debug("fetch handler error: %s", e)

        tab.add_handler(cdp.fetch.RequestPaused, _on_request)
        # Enable AFTER all handlers are registered — early events would be
        # dropped otherwise (chrome-error on first navigation).
        await tab.send(cdp.fetch.enable(handle_auth_requests=bool(creds)))

    async def stop(self) -> None:
        """Stop the browser process."""
        # Release proxy-pool binding before tearing down (so the entry is
        # immediately re-pickable for the next browser).
        if self._pool_entry is not None and self.options.proxy_pool is not None:
            with contextlib.suppress(Exception):
                await self.options.proxy_pool.release(self._pool_browser_id or "")
            self._pool_entry = None
            self._proxy_creds = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                self._browser.stop()
            self._browser = None
            self._tabs.clear()
            self._launch_tab = None
        if self._exit_node is not None:
            await self._exit_node.stop()
            self._exit_node = None
        # rmtree nodriver-created temp profile (it doesn't, see start()).
        owned = getattr(self, "_owned_profile_dir", None)
        if owned:
            import shutil
            with contextlib.suppress(Exception):
                shutil.rmtree(owned, ignore_errors=True)
            self._owned_profile_dir = None
        # Restore monkey-patched spawner so other code in this process gets
        # vanilla asyncio behavior again.
        if hasattr(self, "_orig_subprocess_spawner"):
            asyncio.create_subprocess_exec = self._orig_subprocess_spawner  # type: ignore[assignment]
            del self._orig_subprocess_spawner

    async def __aenter__(self) -> "StealthBrowser":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()


@contextlib.asynccontextmanager
async def stealth_browser(**kwargs: Any) -> AsyncIterator[StealthBrowser]:
    """One-shot context-managed stealth Chrome.

    Example:
        async with stealth_browser(timezone="America/New_York") as b:
            tab = await b.new_tab("https://bot.sannysoft.com")
            # ... interact ...
    """
    opts = kwargs.pop("options", None) or StealthOptions(**kwargs)
    browser = StealthBrowser(opts)
    try:
        await browser.start()
        yield browser
    finally:
        await browser.stop()
