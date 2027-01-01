"""The program on the desktop: its own window, messages and the log file."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from .lang import DEFAULT, say, tr

APP_ID = "organize-images"  # name of the menu entry and class of the window, so that the desktop connects them
APP_NAME = tr("Галерия")

# Browsers that open a page in a window of its own, without tabs and address bar
BROWSERS = ("brave-browser", "brave", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
            "microsoft-edge", "vivaldi")
LOG_LIMIT = 1_000_000
ICON = Path(__file__).parent / "icons" / "48.png"
language = lambda: DEFAULT  # of the messages on the desktop, asked for each one; __main__.py knows where the choice is


# ---------------------------------------------------------------- log, messages

def log_path() -> Path:
    """In the home folder, not with the data: it must work when the data cannot be reached."""
    return Path.home() / ".local" / "state" / APP_ID / "gallery.log"


def log(text: str) -> None:
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            os.replace(path, path.with_suffix(".old.log"))
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text.rstrip()}\n")
    except OSError:
        pass  # the terminal still has the message


def has_display() -> bool:
    return not sys.platform.startswith("linux") or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _run(*command: str) -> subprocess.Popen | None:
    """Start a program that outlives this one and does not write in its terminal."""
    try:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None


def show_error(text: str) -> None:
    """A message that stays on the desktop until it is read."""
    if not has_display():
        return
    text, name = say(text, language()), say(APP_NAME, language())
    if shutil.which("zenity"):
        _run("zenity", "--error", "--no-markup", "--width=440", f"--title={name}", f"--window-icon={ICON}", f"--text={text}")
    elif shutil.which("notify-send"):
        _run("notify-send", "--urgency=critical", f"--icon={ICON}", f"--app-name={name}", name, text)


def notify(text: str) -> None:
    """A message that goes away by itself."""
    if has_display() and shutil.which("notify-send"):
        name = say(APP_NAME, language())
        _run("notify-send", f"--icon={ICON}", f"--app-name={name}", name, say(text, language()))


# ---------------------------------------------------------------- the window

def open_window(url: str, profile: Path, wait: float = 1.5) -> bool:
    """Open the page in a window of its own, or in a tab when no browser here can do that.

    The profile is separate from the user's, so that the browser is a process of
    its own. Only then does it take the class, and with it the name and the icon
    in the task bar. Returns False when no browser started."""
    if not has_display():
        return False
    tried = set()
    for name in BROWSERS:
        exe = shutil.which(name)
        if not exe or os.path.realpath(exe) in tried:  # one browser may have two names
            continue
        tried.add(os.path.realpath(exe))
        # each browser has its own profile folder, they cannot read each other's
        p = _run(exe, f"--app={url}", f"--user-data-dir={profile / name}", f"--class={APP_ID}", "--window-size=1440,900",
                 "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-background-mode",
                 "--password-store=basic")  # or a new profile may ask for the password of the keyring
        if p is None:
            continue
        # code 0 means that a browser with this profile already runs and took the page over
        end = time.monotonic() + wait
        while time.monotonic() < end and p.poll() is None:
            time.sleep(.05)
        if not p.returncode:
            threading.Thread(target=p.wait, daemon=True).start()  # no zombie while the program runs
            return True
        log(f"{exe} не отвори прозорец, код {p.returncode}")
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False
