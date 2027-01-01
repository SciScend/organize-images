"""Menu entry, icons and the `gallery` command: `gallery --install` and `--uninstall`.

Nothing is copied: the installed files start the program from the folder where
the command was run. The launcher is a shell script, because it must be able to
say what is wrong when that folder or its Python is gone.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from .lang import FILE, chosen, say, tr
from .window import APP_ID, APP_NAME

ICONS = Path(__file__).parent / "icons"
SVG = Path(__file__).parent / "static" / "favicon.svg"
SIZES = (16, 24, 32, 48, 64, 128, 256)

LAUNCHER = """#!/bin/sh
# Starts the photo gallery. Made by `gallery --install`, removed by `gallery --uninstall`.
ROOT={root}
PYTHON={python}
[ -n "$GALLERY_DATA" ] || GALLERY_DATA={data}
export GALLERY_DATA
export PYTHONPATH="$ROOT${{PYTHONPATH:+:$PYTHONPATH}}"
LOG="$HOME/.local/state/{app}/gallery.log"
CHOSEN=$(cat "$GALLERY_DATA/{file}" 2>/dev/null)  # the language of the gallery

fail() {{  # in Bulgarian, in English
    NAME={name} DETAILS={details}
    if [ "$CHOSEN" = en ]; then shift; NAME={name_en} DETAILS={details_en}; fi
    mkdir -p "$(dirname "$LOG")" && echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG"
    echo "$1" >&2
    if [ -n "$DISPLAY$WAYLAND_DISPLAY" ]; then
        zenity --error --no-markup --width=440 --title="$NAME" --text="$1

$DETAILS: $LOG" 2>/dev/null || notify-send --urgency=critical "$NAME" "$1"
    fi
    exit 1
}}

[ -f "$ROOT/gallery/__main__.py" ] || fail {no_root}
[ -x "$PYTHON" ] || fail {no_python}
ERROR=$("$PYTHON" -c "import gallery.__main__" 2>&1) || fail {no_load}
exec "$PYTHON" -m gallery "$@"
"""

DETAILS = tr("Подробности")
# the script has them in both languages, in double quotes, so that the shell puts the values in
PROBLEMS = {
    "no_root": tr("Папката на програмата липсва: {root}. Ако е на друг диск, свържете го. Ако сте я преместили, пуснете там пак: uv run gallery --install", root="$ROOT"),
    "no_python": tr("Средата на програмата липсва: {python}. Отворете терминал в {root} и пуснете: uv run gallery --install", python="$PYTHON", root="$ROOT"),
    "no_load": tr("Програмата не може да се зареди. {error}", error="$ERROR"),
}

ENTRY = """[Desktop Entry]
Type=Application
Version=1.0
Name={name}
GenericName={generic}
Comment={comment}
Exec={launcher}
Icon={app}
Terminal=false
Categories=Graphics;Photography;Viewer;
Keywords=gallery;photos;tags;images;снимки;галерия;тагове;
StartupNotify=true
StartupWMClass={app}
"""


def _paths() -> dict[str, Path]:
    share = Path.home() / ".local" / "share"
    icons = share / "icons" / "hicolor"
    return {
        "launcher": share / APP_ID / "gallery",
        "entry": share / "applications" / f"{APP_ID}.desktop",
        "command": Path.home() / ".local" / "bin" / "gallery",
        "svg": icons / "scalable" / "apps" / f"{APP_ID}.svg",
        **{f"png{s}": icons / f"{s}x{s}" / "apps" / f"{APP_ID}.png" for s in SIZES},
    }


def _exec_quote(path: Path) -> str:
    """A path as the Exec key wants it: quoted, escaped once for the quotes and once for the file."""
    text = str(path)
    for c in '\\"`$':
        text = text.replace(c, "\\" + c)
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


def _is_ours(command: Path, launcher: Path) -> bool:
    return command.is_symlink() and Path(os.readlink(command)) == launcher


def _refresh(icons: Path) -> None:
    """A newer date on the folder tells the desktop that its icon cache is old."""
    try:
        os.utime(icons)
    except OSError:
        pass


def install(root: Path, data: Path) -> int:
    """The name in the menu is in the language that is chosen now. It does not change by itself later."""
    if not (root / "pyproject.toml").is_file():
        print(f"Пуснете командата от папката на програмата: uv run gallery --install. Тук е само нейно копие: {root}", file=sys.stderr)
        return 1
    language = chosen(data / "gallery.db")
    name = say(APP_NAME, language)
    paths = _paths()
    launcher, command = paths["launcher"], paths["command"]
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(LAUNCHER.format(
        root=shlex.quote(str(root)), python=shlex.quote(os.path.abspath(sys.executable)),
        data=shlex.quote(str(data.resolve())), app=APP_ID, file=FILE, name=shlex.quote(APP_NAME), name_en=shlex.quote(say(APP_NAME, "en")),
        details=shlex.quote(DETAILS), details_en=shlex.quote(say(DETAILS, "en")),
        **{key: f'"{text}" "{say(text, "en")}"' for key, text in PROBLEMS.items()}), "utf-8")
    launcher.chmod(0o755)
    paths["svg"].write_bytes(SVG.read_bytes())
    for s in SIZES:
        paths[f"png{s}"].write_bytes((ICONS / f"{s}.png").read_bytes())
    paths["entry"].write_text(ENTRY.format(
        name=name, generic=say(tr("Снимки и тагове"), language), comment=say(tr("Разглеждане, тагване и търсене на снимки"), language), launcher=_exec_quote(launcher), app=APP_ID), "utf-8")
    _refresh(paths["svg"].parents[2])
    print(f'Готово. "{name}" е в менюто, в "Графика".')
    if _is_ours(command, launcher) or not os.path.lexists(command):
        command.unlink(missing_ok=True)
        command.symlink_to(launcher)
        print(f"Командата gallery е в {command}")
        if str(command.parent) not in os.environ.get("PATH", "").split(os.pathsep):
            print(f"Папката {command.parent} не е в PATH, затова командата няма да се намери по име.")
    else:
        print(f"Командата gallery не е добавена: {command} е на друга програма и остава непроменен.")
    print(f"Програмата се пуска от {root}, а данните са в {data.resolve()}")
    return 0


def uninstall() -> int:
    paths = _paths()
    if not _is_ours(paths["command"], paths["launcher"]):
        del paths["command"]
    found = [p for p in paths.values() if os.path.lexists(p)]
    for p in found:
        p.unlink()
    launcher_dir = paths["launcher"].parent
    if launcher_dir.is_dir() and not any(launcher_dir.iterdir()):
        launcher_dir.rmdir()
    _refresh(paths["svg"].parents[2])
    print("Галерията е махната от менюто. Снимките, таговете и програмата остават." if found else "Няма какво да се маха.")
    return 0
