"""`python -m umbra extension {install,uninstall}`: register the native host."""

from __future__ import annotations

import base64
import hashlib
import json
import shlex
import sys
from pathlib import Path

HOST_NAME = "com.umbra.bridge"
EXTENSION_DIR = Path(__file__).parent / "extension"

_CONFIG_DIRS = {
    "linux": (".config", ("google-chrome", "google-chrome-beta", "google-chrome-unstable",
                          "chromium", "BraveSoftware/Brave-Browser", "microsoft-edge", "vivaldi")),
    "darwin": ("Library/Application Support", (
        "Google/Chrome", "Google/Chrome Beta", "Google/Chrome Canary", "Chromium",
        "BraveSoftware/Brave-Browser", "Microsoft Edge", "Vivaldi")),
}


def extension_id() -> str:
    """Chrome's id for the `key` in our manifest."""
    key = base64.b64decode(json.loads((EXTENSION_DIR / "manifest.json").read_text())["key"])
    return "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(key).hexdigest()[:32])


def browser_dirs() -> list[Path]:
    """Config folders of the Chromium browsers this user has run."""
    if sys.platform not in _CONFIG_DIRS:
        raise SystemExit(f"the extension bridge supports Linux and macOS, not {sys.platform}")
    base, names = _CONFIG_DIRS[sys.platform]
    return [d for n in names if (d := Path.home() / base / n).is_dir()]


def install(dirs: list[Path]) -> list[Path]:
    launcher = Path.home() / ".umbra" / "bridge" / "host.sh"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    host = Path(__file__).parent / "host.py"
    launcher.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(host))}\n")
    launcher.chmod(0o700)
    manifest = json.dumps({
        "name": HOST_NAME, "description": "umbra bridge", "path": str(launcher), "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id()}/"]}, indent=2)
    written = []
    for d in dirs:
        target = d / "NativeMessagingHosts" / f"{HOST_NAME}.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(manifest)
        written.append(target)
    return written


def main(argv: list[str]) -> int:
    if argv == ["install"]:
        written = install(browser_dirs())
        if not written:
            print("no Chromium-based browser profile found", file=sys.stderr)
            return 1
        print("registered:", *written, sep="\n  ")
        print(f"\nnow, in chrome://extensions: turn on Developer mode, click 'Load unpacked', pick\n"
              f"  {EXTENSION_DIR}\n"
              "for upload_file, also turn on 'Allow access to file URLs' in the extension's details")
        return 0
    if argv == ["uninstall"]:
        for d in browser_dirs():
            (d / "NativeMessagingHosts" / f"{HOST_NAME}.json").unlink(missing_ok=True)
        print("unregistered; remove the extension itself in chrome://extensions")
        return 0
    print("usage: python -m umbra extension {install,uninstall}", file=sys.stderr)
    return 2
