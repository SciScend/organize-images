"""Check the text of one document with Claude (Opus), on request.

Claude Code runs in the background (`claude -p`), looks at the photo in two
halves at high resolution and corrects only the wrong places in the .md file.
It is opt-in per document, from the viewer: a check costs far more than
reading with Tesseract, so it is never run on a whole archive.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image, ImageOps

from . import db, ocr
from .lang import Text, tr

MODEL = "claude-opus-5-6"  # pinned: the label written in the checked texts comes from it
TIMEOUT = 15 * 60
SIDE = 2400  # longer side of each half; Claude scales images down beyond ~2000 px anyway

_jobs: dict[int, dict] = {}
_lock = threading.Lock()

PROMPT = """Проверяваш и поправяш текст, прочетен от снимка на документ, най-често на български.
Намери и поправи грешките. Не преписвай текста наново.

1. Прочети с Read файла {md}.
2. Прочети с Read двете половини на снимката: {part1} и {part2}. Те се застъпват с около 10%.
3. Сравни текста със снимката ред по ред. Най-внимателно гледай цифрите, сумите, датите, телефоните,
   ЕГН, IBAN, номерата на документи и имената.
4. Поправяй с Edit, само на грешните места. Не пренаписвай целия файл с Write.
   - Грешна дума или цифра: поправи я.
   - `[?]` или `[нечетливо]`, които вече можеш да прочетеш ясно: замени ги с текста.
   - Място, което и ти не можеш да прочетеш със сигурност: сложи `[?]` или `[нечетливо]`. Никога не допълвай с догадки.
   - Пропуснат ред или блок: добави го на мястото му.
5. Във front matter (между редовете ---) допиши към `extracted_by:` текста `, checked by {label}`
   или добави `extracted_by: checked by {label}`, ако го няма. Сложи `vision_confidence:` (high, medium
   или low) и `unclear:` (броят на [?] и [нечетливо]) според твоята оценка, и `corrections: <брой поправки>`.
   Останалите редове на front matter не ги пипай.

Не отваряй други файлове и не пускай команди. Накрая отговори с един ред: броят на поправките."""


def label(model: str) -> str:
    """The model's name in `extracted_by`: claude-opus-4-1 -> Opus-4.1, claude-opus-4 -> Opus-4."""
    name, *version = model.removeprefix("claude-").split("-")
    return f"{name.capitalize()}-{'.'.join(version)}"


def available() -> tuple[bool, str]:
    if not shutil.which("claude"):
        return False, tr("Claude Code не е инсталиран (няма команда claude).")
    return True, ""


def status(image_id: int) -> dict | None:
    with _lock:
        job = _jobs.get(image_id)
        return dict(job) if job else None


def running() -> bool:
    with _lock:
        return any(j["state"] == "running" for j in _jobs.values())


def previous_file(db_path: Path, image_path: str) -> Path:
    """Where the text from before the last check is kept."""
    return ocr.text_file(Path(db_path).parent / "texts-previous", image_path)


def put_back(conn, image_id: int, db_path: Path) -> None:
    """Swap the text with the one from before the check. Doing it again swaps them back."""
    img = db.get_image(conn, image_id)
    if img is None:
        raise ValueError(tr("Няма такава снимка"))
    old, md = previous_file(db_path, img["path"]), ocr.text_file(ocr.texts_root(conn), img["path"])
    if not old.is_file() or not md.is_file():
        raise ValueError(tr("Няма запазен предишен текст"))
    if (status(image_id) or {}).get("state") == "running":
        raise ValueError(tr("Изчакайте да свърши проверката с Opus"))
    before, now = old.read_bytes(), md.read_bytes()
    front = ocr.parse_md(now.decode("utf-8"))[0]
    if front.get("tags_by"):  # the tags are not a part of the text, and stay when it goes back
        before = ocr.with_front(before.decode("utf-8"), {k: front.get(k, "") for k in ("tags", "tags_by")}).encode("utf-8")
    for path, data in ((old, now), (md, before)):
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    ocr._load_file(conn, img, md)


def _halves(src: str, rotation: int, work: Path) -> list[Path]:
    work.mkdir(parents=True, exist_ok=True)
    stem = f"{Path(src).stem}_{rotation}"
    parts = [work / f"{stem}_part1.jpg", work / f"{stem}_part2.jpg"]
    if all(p.exists() and p.stat().st_mtime >= os.stat(src).st_mtime for p in parts):
        return parts
    with Image.open(src) as im:
        im = db.turn(ImageOps.exif_transpose(im), rotation).convert("RGB")
    w, h = im.size
    boxes = [(0, 0, w, int(h * .55)), (0, int(h * .45), w, h)] if h >= w else \
            [(0, 0, int(w * .55), h), (int(w * .45), 0, w, h)]
    for p, box in zip(parts, boxes):
        q = im.crop(box)
        q.thumbnail((SIDE, SIDE))
        q.save(p, quality=90)
    return parts


def start(conn, image_id: int, db_path: Path) -> dict:
    """Start checking one photo's text. The text must be in a .md file already."""
    ok, why = available()
    if not ok:
        raise ValueError(why)
    img = db.get_image(conn, image_id)
    if img is None:
        raise ValueError(tr("Няма такава снимка"))
    md = ocr.text_file(ocr.texts_root(conn), img["path"])
    if not md.is_file():
        raise ValueError(tr("Първо запазете текста"))
    with _lock:
        if (_jobs.get(image_id) or {}).get("state") == "running":
            return dict(_jobs[image_id])
        _jobs[image_id] = {"state": "running", "started": time.time(), "message": tr("Opus проверява текста…")}
    work = Path(db_path).parent / "ocr-work" / "img"
    args = (img["path"], img["rotation"], md, work, image_id, db_path)
    threading.Thread(target=_run, args=args, daemon=True).start()
    return status(image_id)


def _run(src: str, rotation: int, md: Path, work: Path, image_id: int, db_path: Path) -> None:
    def done(state: str, message: str):
        with _lock:
            _jobs[image_id] = {"state": state, "finished": time.time(), "message": message}

    try:
        part1, part2 = _halves(src, rotation, work)
        prompt = PROMPT.format(md=md, part1=part1, part2=part2, label=label(MODEL))
        before = md.stat().st_mtime
        old = previous_file(db_path, src)
        old.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(md, old)
        r = subprocess.run(
            # the prompt goes on stdin: --add-dir takes several values and would swallow it
            ["claude", "-p", "--model", MODEL, "--allowedTools", "Read,Edit",
             "--permission-mode", "acceptEdits", "--add-dir", str(md.parent), "--add-dir", str(work)],
            input=prompt, capture_output=True, text=True, timeout=TIMEOUT, cwd=str(md.parent),
        )
    except subprocess.TimeoutExpired:
        return done("error", tr("Проверката отне твърде дълго и беше спряна."))
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        return done("error", tr("Проверката не можа да започне: {why}", why=e))
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [tr("неизвестна грешка")]
        return done("error", tr("Claude върна грешка: {why}", why=tail[0] if isinstance(tail[0], Text) else tail[0][:300]))
    conn = db.connect(db_path)
    try:
        img = db.get_image(conn, image_id)
        if img is not None and md.is_file():
            ocr._load_file(conn, img, md)
    finally:
        conn.close()
    changed = md.is_file() and md.stat().st_mtime != before
    answer = r.stdout.strip().splitlines()[-1:] or [""]
    done("done", tr("Opus провери текста. Поправки: {answer}", answer=answer[0][:80]) if changed else tr("Opus провери текста и не промени нищо."))
