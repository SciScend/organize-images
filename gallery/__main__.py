"""Entry point of the program: `gallery [FOLDER]` or `python -m gallery`.

Only light modules are imported at the top. Whatever fails after that can still
be shown to the user, who may have no terminal.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import ipaddress
import json
import os
import sqlite3
import sys
import threading
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from . import window
from .lang import chosen, joined, said, tr

ROOT = Path(__file__).resolve().parent.parent


def default_data(root: Path = ROOT) -> Path:
    """Where the data is when nobody says: in the home folder, so that deleting the
    program does not delete the tags. A data folder next to the code, as older
    versions made it, is used as before."""
    if chosen := os.environ.get("GALLERY_DATA"):
        return Path(chosen)
    old = root / "data"
    return old if old.is_dir() else Path.home() / ".local" / "share" / window.APP_ID / "data"


DEFAULT_DATA = default_data()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="gallery",
        description="Проста галерия със снимки, тагове и търсене. Отваря се в собствен прозорец.",
    )
    p.add_argument("folders", nargs="*", help="папка със снимки, която да се отвори. Още папки само се добавят в списъка")
    p.add_argument("--data", type=Path, default=DEFAULT_DATA, help=f"къде се пазят базата и миниатюрите (по подразбиране {DEFAULT_DATA})")
    p.add_argument("--host", default="127.0.0.1", help="адрес, на който работи. Друг освен 127.0.0.1 отваря снимките към мрежата без парола")
    p.add_argument("--port", type=int, default=8765, help="порт. Ако е зает, се опитват следващите 20")
    p.add_argument("--no-browser", action="store_true", help="не отваряй прозорец и работи до Ctrl+C")
    p.add_argument("--no-scan", action="store_true", help="не пресканирай познатите папки при отваряне")
    p.add_argument("--no-auto", action="store_true", help="без автоматично тагване")
    p.add_argument("--tag-only", action="store_true", help="само сканирай и тагни автоматично (с прогрес), без да пускаш галерията")
    p.add_argument("--model", default=None, help="модел от Hugging Face (по подразбиране google/siglip2-base-patch16-224)")
    p.add_argument("--install", action="store_true", help="добави галерията в менюто и командата gallery")
    p.add_argument("--uninstall", action="store_true", help="махни ги. Снимките и таговете остават")
    args = p.parse_args(argv)
    window.language = lambda: chosen(args.data / "gallery.db")

    if args.install or args.uninstall:
        from . import desktop

        return desktop.install(ROOT, args.data) if args.install else desktop.uninstall()
    if args.tag_only:
        return _tag_only(args)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        window.log(traceback.format_exc())
        return _fail(tr("Галерията не можа да се стартира: {why}", why=_reason(e)), args)


def _reason(e: Exception) -> str:
    if isinstance(e, ImportError):
        return tr("липсва част от програмата ({name}).", name=e.name)
    if isinstance(e, OSError) and e.filename:
        return f"{e.strerror} ({e.filename})."
    return joined("", [said(e), "."])


def _fail(text: str, args) -> int:
    window.log(text)
    print(text, file=sys.stderr)
    if not args.no_browser:
        window.show_error(joined("\n\n", [text, tr("Подробности: {path}", path=window.log_path())]))
    return 1


# ---------------------------------------------------------------- the gallery

def _run(args) -> int:
    folders = [str(Path(f).expanduser().resolve()) for f in args.folders]
    url_file = args.data / "gallery.url"
    if url := _running(url_file):
        return _hand_over(url, folders, args)

    from . import db
    from .server import serve
    from .session import Session

    args.data.mkdir(parents=True, exist_ok=True)
    db_path = args.data / "gallery.db"
    conn = db.connect(db_path)
    for folder in folders[1:]:
        try:
            print("Добавена папка:", db.add_root(conn, folder))
        except ValueError as e:
            print(e, file=sys.stderr)
    backup_error = _safety_copy(conn, db_path)
    conn.close()
    if not _is_local(args.host):
        print(f"Внимание: с --host {args.host} всеки в мрежата може да вижда снимките и да променя таговете, без парола.", file=sys.stderr)

    tagger = None
    if not args.no_auto:
        from .autotag import AutoTagger

        tagger = AutoTagger(db_path, args.data / "models", args.model)
    session = Session(db_path, tagger, rescan=not args.no_scan, log=window.log)
    session.backup_error = backup_error

    httpd = None
    for port in range(args.port, args.port + 20):
        try:
            httpd = serve(db_path, args.data / "thumbs", args.host, port, session)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            url = f"http://{args.host}:{port}/"
            if _is_this_gallery(url, args.data):  # started a moment ago, by a double click
                return _hand_over(url, folders, args)
            print(f"Порт {port} е зает от друга програма, опитвам {port + 1}...", flush=True)
    if httpd is None:
        return _fail(tr("Няма свободен порт между {first} и {last}. Задайте друг с --port.", first=args.port, last=port), args)

    url = f"http://{args.host}:{httpd.server_address[1]}/"
    url_file.write_text(url, "utf-8")
    if tagger is not None:
        tagger.start()
        if not tagger.ok:
            print(tagger.status["message"], file=sys.stderr)
    if folders:
        try:
            db.check_folder(folders[0])
        except ValueError as e:
            print(e, file=sys.stderr)
        session.open(folders[0])  # the window shows the same problem
    print(f"Галерията работи на {url}  (Ctrl+C за спиране)", flush=True)
    if not args.no_browser:
        threading.Thread(target=_show, args=(url + ("start#opening" if folders else ""), session, args), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nСпряно.")
    finally:
        session.ended.set()
        url_file.unlink(missing_ok=True)
        httpd.server_close()
        session.cancel()
        session.finder.stop()
        if tagger:
            tagger.stop()
    return 0


def _is_local(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _safety_copy(conn, db_path: Path) -> str:
    """The copy at the start. Without it the gallery still opens, but says so."""
    from . import backup

    try:
        backup.at_start(conn, db_path)
        return ""
    except (OSError, sqlite3.Error) as e:
        window.log(traceback.format_exc())
        text = tr("Резервното копие на таговете не можа да се направи: {why}", why=_reason(e))
        print(text, file=sys.stderr)
        return text


def _show(url: str, session, args) -> None:
    """Open the window, then stop the program when it is closed."""
    try:
        if not window.open_window(url, args.data.resolve() / "window"):
            return _no_window(url, session, args)
        session.watch(
            session.stop,
            on_busy=lambda: window.notify(tr("Снимките още се обработват. Програмата ще спре сама, когато свърши.")),
            on_no_window=lambda: _no_window(url, session, args),
        )
    except Exception:
        window.log(traceback.format_exc())
        _no_window(url, session, args)


def _no_window(url: str, session, args) -> None:
    text = f"Прозорецът на галерията не се отвори. Отворете {url} в браузър."
    if sys.stdout is not None and sys.stdout.isatty() or not window.has_display():
        print(text, file=sys.stderr, flush=True)  # someone is there, or the browser is on another computer
        return
    _fail(tr("Прозорецът на галерията не се отвори. Нужен е браузър, например Chrome, Brave или Firefox."), args)
    session.stop()


# ---------------------------------------------------------------- a copy that already runs

def _ask(url: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers={"Content-Type": "application/json"},
                                 data=None if body is None else json.dumps(body).encode())
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3) as r:
        return json.loads(r.read())


def _is_this_gallery(url: str, data: Path) -> bool:
    """True when a copy of this program with the same data answers there."""
    try:
        got = _ask(url + "api/running")
        return got["program"] == window.APP_ID and got["data"] == str(data.resolve())
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return False


def _running(url_file: Path) -> str | None:
    try:
        url = url_file.read_text("utf-8").strip()
    except OSError:
        return None
    return url if url.startswith("http://") and _is_this_gallery(url, url_file.parent) else None


def _hand_over(url: str, folders: list[str], args) -> int:
    print(f"Галерията вече работи на {url}")
    if folders:
        _ask(url + "api/open", {"path": folders[0]})
    if not args.no_browser:
        window_url = url + ("start#opening" if folders else "")
        if not window.open_window(window_url, args.data.resolve() / "window"):
            if window.has_display():
                return _fail(tr("Прозорецът на галерията не се отвори. Отворете {url} в браузър.", url=window_url), args)
            print(f"Отворете {window_url} в браузър.")
    return 0


# ---------------------------------------------------------------- tagging in the terminal

def _tag_only(args) -> int:
    import time

    from . import db, kinds, meaning, ocr
    from .ai import DEFAULT_MODEL, NoModel, get_model
    from .autotag import embed_pending, retag
    from .models import Models

    args.data.mkdir(parents=True, exist_ok=True)
    conn = db.connect(args.data / "gallery.db")
    _safety_copy(conn, args.data / "gallery.db")
    for folder in args.folders:
        try:
            print("Добавена папка:", db.add_root(conn, folder))
        except ValueError as e:
            print(e, file=sys.stderr)
    if not args.no_scan:
        print("Сканиране...", flush=True)
        stats = db.scan_all(conn, progress=lambda n: print(f"  {n} файла...", flush=True))
        print(f"Готово: {stats['seen']} снимки, нови {stats['added']}, променени {stats['updated']}, "
              f"преместени {stats['moved']}, изчезнали {stats['missing']}.", flush=True)
    print("Зареждане на модела (първия път се изтегля около 1,5 GB)…", flush=True)
    try:
        model = get_model(args.model or DEFAULT_MODEL, args.data / "models")
    except NoModel as e:
        conn.close()
        return print(e, file=sys.stderr) or 1
    t0 = time.time()

    def progress(done, total):
        if done % 160 == 0 or done == total:
            rate = done / max(time.time() - t0, 1e-6)
            left = (total - done) / rate / 60 if rate else 0
            print(f"  {done}/{total} снимки, остават ~{left:.0f} мин", flush=True)

    n = embed_pending(conn, model, progress)
    ocr.sync_files(conn)
    kinds.classify(conn, model)
    settings, models = db.get_settings(conn), Models(args.data / "models", args.model or DEFAULT_MODEL)
    said = lambda d, t: print(f"  {d}/{t} снимки", flush=True) if d % 24 == 0 or d == t else None
    if (by := ocr.chosen(settings, models)) and (total := ocr.count_pending(conn, settings, by=by)):
        print(f"Разпознаване на текста на {total} снимки...", flush=True)
        ocr.run_pending(conn, said, models=models)
        kinds.classify(conn, model)
    if settings["meaning_enabled"] == "1" and models.searches and (total := len(meaning.pending(conn))):
        print(f"Подготовка на {total} текста за търсене по смисъл...", flush=True)
        with models.use("text") as text:
            meaning.usual(conn, text)
            meaning.embed_texts(conn, text, said)
    stats = retag(conn, model, models)
    print(f"Обработени {n} снимки. Автоматични тагове: {stats['auto']}, от папки: {stats['folder']}, "
          f"по текста: {stats['text']}, от прочетени документи: {stats['file']}.")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
