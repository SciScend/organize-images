"""Walk through every screen of the gallery in a real browser and measure it.

    uv run --no-project --with playwright python scripts/ui_check.py --out /tmp/ui

It makes its own sample photos, tags, suggestions, texts, folders and copies in OUT/work, starts the
gallery on them (with its own HOME and --data, so real data is never touched, and with small stand-ins for
the models of the search, scripts/fake_models.py), goes to every screen and
state in six window sizes and both themes, and writes:

- OUT/shots/<screen>-<size>-<theme>.jpg   what it looks like;
- OUT/report.json                         everything that was measured;
- the problems, on the screen.

The exit code is 0 when there is nothing to fix, 1 when there are two scroll bars inside or next to each
other, a page that scrolls sideways, too little contrast, an error in the page, a button that no
scrolling can bring into the window, or a text in the other language, and 2 when a screen could not be reached.
Clipped text, covered or small buttons and missing names are printed too, but do not change the code.

--language en does the same with the interface in English (without it: in Bulgarian), and looks also for
Bulgarian words on every screen that are not the user's: a text that is not translated is a problem to fix.

Options for a part of it: --size 1440x900 --theme dark --screen viewer (part of a name; each may repeat).
Without --size and --theme the dark theme is looked at in two of the sizes, and every kind of button also
under the pointer and with the focus; some screens also in 720x450, which is 200% zoom. It takes about
four minutes, --quick a little over one.
Google Chrome must be installed. docs/ui-audit.md says how the numbers were judged.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from gallery.lang import LANGUAGES, render, say, tr  # noqa: E402  (this needs nothing but Python)

SIZES = ["1920x1080", "1440x900", "1280x720", "1024x768", "768x1024", "390x844"]
NARROW = 900           # px: up to here the side is a drawer, so a screen is reached in another way (gallery.css)
THEMES = ["light", "dark"]
BOTH_AT = {"1440x900", "390x844"}  # a run of everything looks at the dark theme only here: the colors are the same in every size
CYRILLIC = re.compile("[\u0400-\u04ff]")
TEXT, EDGE = 4.5, 3.0  # the least contrast of texts and icons, and of field borders and focus (docs/ui-design.md)
STATES_AT = "1440x900"  # here every kind of button is also measured under the pointer and with the focus
TOUCHED = {"start-known", "start-choose-folder", "gallery", "search-groups", "search-no-models", "gallery-side", "view-kind-side", "view-review", "view-review-sure", "view-review-by-tag", "select-one", "tags", "tags-picked",
           "tag-photos", "viewer-many-tags", "text-to-check", "settings-suggestions", "settings-rules", "settings-search", "help-window"}  # enough for the size of every button
ZOOM = "720x450"       # what is left of 1440x900 when the browser is zoomed to 200%
ZOOMED = {"start-known", "gallery", "search-groups", "search-no-models", "gallery-side", "view-kind-side", "view-review", "view-review-sure", "view-review-by-tag", "select-all", "tags", "tags-picked", "tags-merge",
          "tag-photos", "viewer-long-text", "text-to-check", "settings-rules", "settings-data", "help-window"}
BESIDE = 120           # px between two bars that run next to each other
UNDER = 200            # px between two bars one under the other in the same column
MANY_WORDS = "протокол за приемане и предаване на строителни работи по покрива и фасадата на вилата"
LONG_WORD = "електроразпределение-югоизток-фактура-за-достъп-до-мрежата"
FOLDERS = ["Телефон Samsung/Camera", "Стар телефон/Camera", "Документи",
           "Вила", "Пътуване до Родопите, Пампорово и Смолянските езера с приятели, лято 2023"]

GONE = "Външен диск"   # was there when the photos were read, and is not any more


# ================================================================ sample data (in the environment of the project)

def seed(work: Path) -> None:
    """Runs with the Python of the project, because it needs Pillow and the gallery itself."""
    import random
    from datetime import datetime, timedelta

    from PIL import Image, ImageDraw, ImageFont

    import fake_models
    from gallery import autotag, db, meaning, ocr, server, verify

    rnd = random.Random(7)
    photos, data = work / "Снимки", work / "data"
    for f in [*FOLDERS, "Архив 2015", "Сканирани"]:
        (photos / f).mkdir(parents=True)
    for i in range(45):
        (work / "home" / f"Папка {i + 1:02} с работни файлове").mkdir(parents=True)
    (work / "home" / LONG_WORD / "Вътре").mkdir(parents=True)

    def font(size):
        try:
            return ImageFont.truetype("DejaVuSans.ttf", size)
        except OSError:
            return ImageFont.load_default(size)

    ramp = Image.linear_gradient("L")
    made = datetime(2023, 8, 20, 18, 0)

    def save(im, path, n):
        im.save(path, quality=80)
        t = (made - timedelta(hours=n * 7)).timestamp()
        os.utime(path, (t, t))

    def scene(path, n, size):
        c = [tuple(rnd.randrange(30, 235) for _ in range(3)) for _ in range(4)]
        im = Image.composite(Image.new("RGB", size, c[0]), Image.new("RGB", size, c[1]), ramp.resize(size))
        d, (w, h) = ImageDraw.Draw(im), size
        d.ellipse([w * .65, h * .12, w * .65 + h * .2, h * .32], fill=(250, 235, 190))
        d.polygon([(0, h), (w * .3, h * .45), (w * .6, h)], fill=c[2])
        d.polygon([(w * .35, h), (w * .7, h * .55), (w, h * .9), (w, h)], fill=c[3])
        save(im, path, n)

    def sheet(path, n, title, lines, size=(800, 1131)):
        im = Image.new("RGB", size, (252, 252, 250))
        d = ImageDraw.Draw(im)
        d.text((60, 60), title, fill=(20, 20, 20), font=font(30))
        for k, text in enumerate(lines[:46]):
            d.text((60, 130 + k * 20), text[:80], fill=(45, 45, 45), font=font(14))
        save(im, path, n)

    long_text = ["ДОГОВОР ЗА НАЕМ НА ЖИЛИЩЕ", ""]
    for k in range(1, 60):
        long_text += [f"Чл. {k}. Наемателят плаща месечен наем до {k % 28 + 1} число на текущия месец по банкова сметка, а консумативите според показанията на уредите.",
                      f"   сметка {k:03}    {k * 37 % 900:>6},00 лв.    ток, вода и парно", ""]
    long_text = "\n".join(long_text)
    short_text = "Гаранционна карта\nБойлер 80 л\nСериен номер 0012345"

    n = 0
    shapes = [(640, 480), (640, 480), (480, 640), (640, 360), (900, 300), (300, 900), (640, 640)]
    for folder, count in zip(FOLDERS, (120, 40, 0, 50, 40)):
        for k in range(count):
            n += 1
            when = made - timedelta(hours=n * 7)
            scene(photos / folder / f"IMG_{when:%Y%m%d}_{n:04}.jpg", n, shapes[n % len(shapes)])
    for k in range(30):
        n += 1
        sheet(photos / "Документи" / f"Фактура ток {k + 1:02}.jpg", n, f"ФАКТУРА № {1000 + k}", ["Електроенергия, дневна и нощна тарифа"] * 14)
    special = {
        "Договор наем Младост.jpg": lambda p: sheet(p, 1, "ДОГОВОР ЗА НАЕМ", long_text.splitlines()),
        "Гаранция бойлер.jpg": lambda p: sheet(p, 2, "ГАРАНЦИОННА КАРТА", short_text.splitlines(), (900, 640)),
        "Проверка на текст.jpg": lambda p: sheet(p, 3, "ЗАЯВЛЕНИЕ", long_text.splitlines()[:30]),
        "Повредена.jpg": lambda p: scene(p, 4, (640, 480)),
        "Етикети много.jpg": lambda p: scene(p, 5, (640, 480)),
        "Панорама.jpg": lambda p: scene(p, 6, (2400, 500)),
        "Плакат.jpg": lambda p: sheet(p, 7, "ПЛАКАТ", ["Концерт на открито"], (640, 640)),
        "Картичка.jpg": lambda p: sheet(p, 8, "ЧЕСТИТ ПРАЗНИК", ["С много обич"], (700, 480)),
        ("Протокол за приемане и предаване на строително-монтажни работи, покрив и фасада, "
         "окончателен вариант след корекции 2023-08-20 подписан.jpg"): lambda p: sheet(p, 9, "ПРОТОКОЛ", ["Днес се състави този протокол"] * 20),
        f"{LONG_WORD}-{LONG_WORD}.jpg": lambda p: sheet(p, 10, "ФАКТУРА", ["Достъп"] * 5),
    }
    for name, make in special.items():
        make(photos / "Документи" / name)
    for k in range(4):  # exact copies
        src = sorted((photos / FOLDERS[0]).glob("*.jpg"))[k]
        shutil.copy2(src, photos / FOLDERS[1] / f"Копие {k + 1} {src.name}")
    shutil.copy2(photos / "Документи" / "Договор наем Младост.jpg", photos / "Вила" / "Договор наем (копие).jpg")
    scene(photos / "Архив 2015" / "стара.jpg", n + 1, (640, 480))
    scene(photos / "Сканирани" / "скан.jpg", n + 2, (640, 480))
    for name in ("IMG_1.heic", "IMG_2.heic", "клип.mp4", "отчет.pdf"):
        (photos / FOLDERS[0] / name).write_bytes(b"x")

    data.mkdir()
    conn = db.connect(data / "gallery.db")
    gone = photos / GONE
    gone.mkdir()
    scene(gone / "далеч.jpg", 1, (640, 480))
    for f in [*FOLDERS, "Архив 2015", "Сканирани", gone.name]:
        db.add_root(conn, str(photos / f))
    db.scan_all(conn)
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM images")}
    every = [r[0] for r in conn.execute("SELECT id FROM images WHERE path LIKE ? ORDER BY id", (f"%{'/Снимки/'}%",))]

    words = ("вила море планина баня кухня бойлер ремонт покрив градина куче котка кола рожден_ден сватба училище детска_градина "
             "екскурзия Родопи Смолян Пампорово Рила Витоша залез сняг дъжд цветя дърво плаж лодка мост църква музей концерт "
             "торта играчка палатка огън езеро река панел ключ кабел мивка "
             "данъци_вила данъци_апартамент фактура ток вода парно интернет договор гаранция застраховка").split()
    names = [w.replace("_", " ").lower() for w in words]
    rows = []
    for i in every:
        if rnd.random() < .12:
            continue
        rows += [(i, t) for t in {names[min(int(rnd.expovariate(.055)), len(names) - 1)] for _ in range(rnd.choice([1, 1, 2, 3, 5]))}]
    by_tag: dict[str, list[int]] = {}
    for i, t in rows:
        by_tag.setdefault(t, []).append(i)
    for t, some in by_tag.items():
        db.add_tags(conn, some, [t])
    rich = ids["Етикети много.jpg"]
    db.add_tags(conn, [rich], [*names[:14], MANY_WORDS, LONG_WORD])

    def suggest(image, tag, source, score=None, note=None):
        with conn:
            conn.execute("INSERT OR IGNORE INTO image_tags(image_id, tag_id, source, score, note) VALUES (?, ?, ?, ?, ?)",
                         (image, db._tag_id(conn, tag), source, score, note))

    for i in rnd.sample(every, 90):
        for t in rnd.sample(names[:40], rnd.choice([1, 1, 2, 3])):
            suggest(i, t, *rnd.choice([("auto", .93), ("auto", .52), ("folder",), ("auto", .71, "прилича на снимки, които сте тагнали така")]))
    for k in range(1, 31):
        suggest(ids[f"Фактура ток {k:02}.jpg"], "електроенергия", "text", .87, "в текста има „електроенергия“, „тарифа“, „фактура“, „нощна“, „дневна“")
    for k, t in enumerate([*names[20:27], "протокол за огледа на имота преди покупка", "водоснабдяване-и-канализация-северозапад"]):
        suggest(rich, t, "auto", .95 - k * .06)
    suggest(ids["Договор наем Младост.jpg"], "договор за наем", "file", None, "от файла с текста")
    suggest(ids["Договор наем Младост.jpg"], "младост", "text", .64, "в текста има „наемател“, „консумативи“")

    with conn:
        docs = [i for name, i in ids.items() if name.startswith(("Фактура", "Договор", "Гаранция", "Проверка", "Протокол", LONG_WORD))]
        conn.executemany("UPDATE images SET kind = 'document' WHERE id = ?", [(i,) for i in docs])
        conn.executemany("UPDATE images SET kind = 'other' WHERE id = ?", [(ids["Плакат.jpg"],), (ids["Картичка.jpg"],)])
        conn.execute("UPDATE images SET kind_by = 'auto'")
        conn.execute("UPDATE images SET kind_by = 'manual' WHERE id = ?", (ids["Плакат.jpg"],))
        for name, text in (("Договор наем Младост.jpg", long_text), ("Гаранция бойлер.jpg", short_text), ("Плакат.jpg", "")):
            conn.execute("INSERT INTO ocr(image_id, mtime, text, norm) SELECT id, mtime, ?, ? FROM images WHERE id = ?", (text, ocr.normalize(text), ids[name]))
        conn.executemany("INSERT INTO text_rules(words, tag) VALUES (?, ?)", [
            ("ЕВН, електроенергия", "ток"), ("топлофикация, парно, топлинна енергия, радиатор", "парно"), (MANY_WORDS, LONG_WORD),
            *[(f"дума {k}, друга дума {k}", names[k * 3]) for k in range(9)]])
        conn.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", [("opus_enabled", "1"), ("ocr_enabled", "1"), ("suggested_by", "signals")])
    check = conn.execute("SELECT path FROM images WHERE id = ?", (ids["Проверка на текст.jpg"],)).fetchone()[0]
    for root, body in ((ocr.texts_root(conn), long_text[:1800]), (None, long_text[:900])):
        f = ocr.text_file(root, check) if root else verify.previous_file(data / "gallery.db", check)
        f.parent.mkdir(parents=True)
        f.write_text(f"---\nmethod: tesseract\nextracted_by: Opus-5.5\nreview: true\n---\n\n{body}\n", "utf-8")
    ocr.sync_files(conn)
    text = fake_models.Text()
    autotag.embed_pending(conn, fake_models.Look())
    meaning.embed_texts(conn, text)
    meaning.usual(conn, text)
    db.set_last_folders(conn, [str(photos / f) for f in FOLDERS])

    for i, path, mtime in conn.execute("SELECT id, path, mtime FROM images").fetchall():
        server.make_thumb(path, data / "thumbs" / f"{i // 1000}" / f"{i}.jpg", mtime)
    broken = photos / "Документи" / "Повредена.jpg"  # it was good when it was scanned
    st = broken.stat()
    broken.write_bytes(b"\0" * st.st_size)
    os.utime(broken, ns=(st.st_atime_ns, st.st_mtime_ns))
    (data / "thumbs" / f"{ids[broken.name] // 1000}" / f"{ids[broken.name]}.jpg").unlink()
    shutil.rmtree(gone)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    (data / "backups").mkdir()
    for k in range(14):
        copy = sqlite3.connect(data / "backups" / f"gallery-202608{28 - k:02}-0915{k:02}-{('auto', 'hand', 'restore')[k % 3]}.db")
        conn.backup(copy)
        copy.close()
    conn.close()


# ================================================================ measuring (in the page)

MEASURE = r"""
(opt) => {
  const vw = innerWidth, vh = innerHeight, out = { scroll: [], page: null, contrast: [], clipped: [], covered: [], unreachable: [], small: [], names: [], tiny: [], cyrillic: [], lang: document.documentElement.lang };
  const dialog = [...document.querySelectorAll('dialog[open]')].pop();
  const active = (e) => !e.closest('[inert]') && (!dialog || dialog.contains(e));
  const shown = (e) => e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
  const round = (r) => [r.left, r.top, r.width, r.height].map(Math.round);
  // a name that finds the element again: the nearest id, then tags with classes
  const name = (e) => {
    const parts = [];
    for (let x = e; x && x !== document.body; x = x.parentElement) {
      if (x.id && !/^(dlg|into)/.test(x.id)) { parts.unshift('#' + x.id); break; }
      const c = [...x.classList].filter((k) => !['muted', 'small', 'grow', 'spin'].includes(k));
      if (c.length || x === e) parts.unshift(x.tagName.toLowerCase() + c.map((k) => '.' + k).join(''));
      if (x.tagName === 'DIALOG') break;
    }
    return parts.slice(0, 1).concat(parts.slice(1).slice(-3)).join(' ');
  };
  const words = (e) => (e.getAttribute('aria-label') || e.textContent || e.value || '').trim().replace(/\s+/g, ' ').slice(0, 50);

  const hasText = (e) => { for (let n = e.firstChild; n; n = n.nextSibling) if (n.nodeType === 3 && n.data.trim()) return true; return false; };

  // ---- colors
  const rgba = (s) => {
    const n = (s.match(/-?[\d.]+(e-?\d+)?/g) || [0, 0, 0, 0]).map(Number);
    if (s.startsWith('color(')) return [n[0] * 255, n[1] * 255, n[2] * 255, n[3] ?? 1];
    return [n[0], n[1], n[2], n[3] ?? 1];
  };
  const over = (a, b) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3])).concat(1);
  const light = (c) => { const f = (v) => { v /= 255; return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }; return .2126 * f(c[0]) + .7152 * f(c[1]) + .0722 * f(c[2]); };
  const ratio = (a, b) => { const [x, y] = [light(a), light(b)].sort((p, q) => q - p); return (x + .05) / (y + .05); };
  const hex = (c) => '#' + c.slice(0, 3).map((v) => Math.round(v).toString(16).padStart(2, '0')).join('');
  const behind = (e) => {  // the color under an element, with every see-through layer
    const layers = [];
    for (let x = e; x; x = x.parentElement) { const c = rgba(getComputedStyle(x).backgroundColor); if (c[3]) layers.push(c); if (c[3] >= 1) break; }
    let base = [255, 255, 255, 1];
    for (const c of layers.reverse()) base = over(c, base);
    return base;
  };
  const faded = (e) => { let o = 1; for (let x = e; x; x = x.parentElement) o *= +getComputedStyle(x).opacity; return o; };
  const off = (e) => !!e.closest(':disabled, [aria-disabled=true]');
  const onTop = (e, r) => {  // seen, not under something else and not scrolled away
    const x = Math.min(vw - 1, Math.max(0, r.left + r.width / 2)), y = Math.min(vh - 1, Math.max(0, r.top + r.height / 2));
    if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) return false;
    let box = e; while (box && getComputedStyle(box).pointerEvents === 'none') box = box.parentElement;
    const hit = document.elementFromPoint(x, y);
    return !!hit && !!box && (box === hit || box.contains(hit) || hit.contains(box));
  };
  const lines = (e) => {  // the texts, icons and borders inside
    const list = [];
    for (const x of [e, ...e.querySelectorAll('*')]) {
      const text = hasText(x), field = x.matches('input:not([type=checkbox], [type=radio]), textarea, select');
      if (!text && !field && x.tagName !== 'svg' && !x.matches('.kbd')) continue;
      const r = x.getBoundingClientRect();
      if (!r.width || !r.height || r.bottom <= 0 || r.top >= vh || !shown(x) || off(x) || !active(x)) continue;
      const cs = getComputedStyle(x);
      if (!onTop(x, r)) continue;
      const under = behind(x), alpha = faded(x), at = { el: name(x), text: words(x) || words(x.parentElement) };
      const add = (kind, color, need, ground = under) => {
        const c = rgba(color); c[3] *= alpha;
        if (c[3] < .02) return;  // drawn only in another state
        const seen = over(c, ground), n = ratio(seen, ground);
        list.push({ ...at, kind, ratio: Math.floor(n * 100) / 100, need, color: hex(seen), ground: hex(ground) });
      };
      if (text || field) {
        add('text', cs.color, opt.text);
        if (x.placeholder && !x.value) add('placeholder', getComputedStyle(x, '::placeholder').color, opt.text);
      }
      if (x.tagName === 'svg' && !x.closest('.check:not([aria-checked=true]), .mark:not([aria-checked=true])')) add('icon', cs.color, opt.text);
      if (x.matches('.field, .kbd') && parseFloat(cs.borderTopWidth)) {
        add('border inside', cs.borderTopColor, opt.edge);
        add('border outside', cs.borderTopColor, opt.edge, behind(x.parentElement));
      }
    }
    return list;
  };
  if (opt.element) {  // one element after the pointer or the focus came to it
    const e = opt.element, cs = getComputedStyle(e), res = { lines: lines(e), el: name(e), text: words(e) };
    if (opt.focus) {
      const w = cs.outlineStyle === 'none' ? 0 : parseFloat(cs.outlineWidth), o = parseFloat(cs.outlineOffset);
      const ground = o < 0 ? behind(e) : behind(e.parentElement), c = rgba(cs.outlineColor);
      res.ring = { visible: e.matches(':focus-visible'), width: w, ratio: w ? Math.floor(ratio(over(c, ground), ground) * 100) / 100 : 0 };
      const r = e.getBoundingClientRect(), more = w + Math.max(o, -w);
      let cut = 0, by = null;
      for (let x = e.parentElement; x; x = x.parentElement) {
        const k = getComputedStyle(x); if (k.overflowX === 'visible' && k.overflowY === 'visible') continue;
        const b = x.getBoundingClientRect(), left = b.left + x.clientLeft, top = b.top + x.clientTop;
        const d = Math.max(left - (r.left - more), top - (r.top - more), r.right + more - left - x.clientWidth, r.bottom + more - top - x.clientHeight);
        if (d > cut) { cut = d; by = name(x); }
      }
      res.ring.cut = Math.round(cut * 10) / 10; res.ring.by = by;
    }
    return res;
  }

  // ---- scrolling
  const regions = [];
  for (const e of document.querySelectorAll('*')) {
    const y = e.scrollHeight - e.clientHeight, x = e.scrollWidth - e.clientWidth;
    if (y <= 1 && x <= 1 || e.closest('svg') || !shown(e)) continue;
    const root = e === document.documentElement || e === document.body, cs = getComputedStyle(e);
    const can = (v) => /auto|scroll/.test(v) || (root && e === document.scrollingElement && v === 'visible');
    const sy = y > 1 && can(cs.overflowY), sx = x > 1 && can(cs.overflowX);
    if (!sy && !sx || (root && e !== document.scrollingElement)) continue;
    const r = root ? { left: 0, top: 0, right: vw, bottom: vh, width: vw, height: vh } : e.getBoundingClientRect();
    if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw || !r.width) continue;
    const bar = root ? innerWidth - e.clientWidth : e.offsetWidth - e.clientWidth - e.clientLeft * 2;
    regions.push({ e, el: root ? 'page' : name(e), rect: round(r), y: sy ? y : 0, x: sx ? x : 0, bar, active: active(e) });
  }
  out.scroll = regions.map(({ e, ...r }) => r);
  out.pairs = [];
  const bars = regions.filter((r) => r.y && r.active);
  bars.forEach((a, i) => bars.slice(i + 1).forEach((b) => {
    const right = (r) => r.rect[0] + r.rect[2], bottom = (r) => r.rect[1] + r.rect[3];
    const dx = Math.max(0, Math.abs(right(a) - right(b)) - Math.max(a.bar, b.bar)), dy = Math.max(0, Math.max(a.rect[1], b.rect[1]) - Math.min(bottom(a), bottom(b)));
    const how = a.e.contains(b.e) || b.e.contains(a.e) ? 'inside' : !dy && dx <= opt.beside ? 'beside' : dy && dx <= 40 && dy <= opt.under ? 'under' : null;
    if (how) out.pairs.push({ how, a: a.el, b: b.el, dx, dy, rects: [a.rect, b.rect] });
  }));
  const wide = document.scrollingElement.scrollWidth - innerWidth;
  if (wide > 0) out.page = wide;

  // ---- colors of everything on the screen
  const seen = new Set();
  for (const l of lines(document.body)) if (l.ratio < l.need) { const k = l.el + l.kind + l.color; if (!seen.has(k)) { seen.add(k); out.contrast.push(l); } }

  // ---- Bulgarian words in the English interface, also in what is hidden now; walk() leaves out those of the user
  if (opt.language !== 'bg') {
    const bulgarian = (e, text, how) => { if (/[\u0400-\u04ff]/.test(text || '')) out.cyrillic.push({ el: name(e), how, text: text.trim().replace(/\s+/g, ' ') }); };
    bulgarian(document.body, document.title, 'title of the page');
    for (const e of document.body.querySelectorAll('*:not(script, style)')) {
      if (e.closest('[lang=bg], .vedit, .vtext, .found')) continue;  // the name of the language, and pieces of documents
      for (const a of ['title', 'aria-label', 'aria-description', 'aria-valuetext', 'placeholder', 'alt']) bulgarian(e, e.getAttribute(a), a);
      for (const n of e.childNodes) if (n.nodeType === 3) bulgarian(e, n.data, 'text');
    }
  }

  if (opt.colors) return out;  // the rest is the same in both themes

  // ---- buttons under the edge of the window, with nothing that scrolls to them
  for (const e of document.querySelectorAll('button, a[href], input, select, textarea')) {
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height || r.bottom <= vh + 1 || !shown(e) || !active(e)) continue;
    let way = false;
    for (let x = e.parentElement, still = getComputedStyle(e).position === 'fixed'; x; x = x.parentElement) {
      const cs = getComputedStyle(x), root = x === document.scrollingElement;
      if (x.scrollHeight - x.clientHeight > 1 && (root ? !still : /auto|scroll/.test(cs.overflowY))) { way = true; break; }
      if (cs.position === 'fixed') still = true;
    }
    if (!way) out.unreachable.push({ el: name(e), text: words(e), by: Math.round(r.bottom - vh) });
  }

  // ---- clipped, covered, small, without a name
  const press = 'button, a[href], input, select, textarea, summary, [tabindex="0"]';
  for (const e of document.body.querySelectorAll('*')) {
    const r = e.getBoundingClientRect(), text = hasText(e);
    if (!r.width || !r.height || r.bottom <= 0 || r.top >= vh || !text && !e.matches(press) || e.closest('svg') || !shown(e) || !active(e)) continue;
    const cs = getComputedStyle(e);
    const cut = e.scrollWidth - e.clientWidth, low = e.scrollHeight - e.clientHeight;
    const at = { el: name(e), text: words(e) };
    if (text && /hidden|clip/.test(cs.overflowX) && cut > 1) out.clipped.push({ ...at, how: cs.textOverflow === 'ellipsis' ? 'dots' : 'cut', by: cut, title: !!e.closest('[title]') });
    else if (e.matches('button, .btn') && (cut > 1 || low > 1) && cs.overflowX === 'visible') out.clipped.push({ ...at, how: 'spills', by: Math.max(cut, low) });
    {
      let room = false, box = null;
      for (let x = e.parentElement; x; x = x.parentElement) { const o = getComputedStyle(x).overflowX; if (/auto|scroll/.test(o)) { room = true; break; } if (o !== 'visible' && !box) box = x; }
      const edge = box ? Math.min(vw, box.getBoundingClientRect().right) : vw;
      if (!room && (r.right > edge + 1 || r.left < -1)) out.clipped.push({ ...at, how: 'outside', by: Math.round(Math.max(r.right - edge, -r.left)) });
      if (parseFloat(cs.fontSize) < 12.99 && text) out.small.push({ ...at, size: cs.fontSize });
    }
    if (!e.matches(press) || off(e)) continue;
    if (e.placeholder && !e.value) {  // the hint in an empty field
      const pen = document.createElement('canvas').getContext('2d'); pen.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
      const over = pen.measureText(e.placeholder).width - (r.width - ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth'].reduce((n, k) => n + parseFloat(cs[k]), 0));
      if (over > 1) out.clipped.push({ ...at, how: 'hint', by: Math.round(over) });
    }
    const label = (e.labels && [...e.labels].map((l) => l.textContent).join(' ')) || '';
    if (!(e.getAttribute('aria-label') || e.getAttribute('aria-labelledby') || label.trim() || (e.tagName !== 'SELECT' && e.innerText?.trim()) || e.title)) out.names.push(at);
    if (Math.min(r.width, r.height) < opt.least) out.tiny.push({ ...at, size: `${Math.round(r.width)}x${Math.round(r.height)}` });
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (x > 0 && x < vw && y > 0 && y < vh) {
      const hit = document.elementFromPoint(x, y);
      let clip = false;  // scrolled away inside its own list
      for (let p = e.parentElement; p; p = p.parentElement) { if (getComputedStyle(p).overflowY === 'visible') continue; const b = p.getBoundingClientRect(); if (y < b.top || y > b.bottom || x < b.left || x > b.right) clip = true; }
      if (hit && !clip && !e.contains(hit) && !hit.contains(e)) out.covered.push({ ...at, by: name(hit) });
    }
  }
  const all = [...document.querySelectorAll('[id]')].map((e) => e.id), twice = all.filter((id, i) => all.indexOf(id) !== i);
  for (const id of new Set(twice)) out.names.push({ el: '#' + id, text: 'the id is there twice' });
  return out;
}
"""


# ================================================================ the way to every screen

class Walk:
    """A page, with the few moves that the screens are reached by."""

    def __init__(self, page, url: str, work: Path, language: str):
        self.p, self.url, self.work, self.language = page, url, work, language
        self.typed: list[str] = []  # what was searched for: the page repeats it
        self.photos = work / "Снимки"

    def go(self, path: str = "/", wait: str = "#grid .card, #empty:not([hidden])"):
        self.p.goto(self.url + path, wait_until="domcontentloaded")
        self.p.wait_for_selector(wait)

    def change(self, path: str, edit):
        """The server answers as usual, and `edit` changes the answer: for states that are hard to get."""
        def answer(route):
            res = route.fetch()
            body = res.json()
            route.fulfill(response=res, json=render(edit(body) or body, self.language))
        self.p.route(re.compile(re.escape(self.url + path) + r"(\?.*)?$"), answer)

    def say(self, path: str, status: int, body: dict):
        self.p.route(re.compile(re.escape(self.url + path) + r"(\?.*)?$"), lambda r: r.fulfill(status=status, json=render(body, self.language)))

    def hold(self, path: str):
        self.p.route(re.compile(re.escape(self.url + path)), lambda r: None)

    def has(self, what: str, text: str) -> str:
        """For wait_for_function: this element says this text of texts.py."""
        return f"document.querySelector({what!r}).textContent.includes({json.dumps(say(tr(text), self.language))})"

    def click(self, what: str, **kw):
        self.p.locator(what).first.click(**kw)

    def press(self, what: str):
        """Also when the button is out of the window: that is reported on its own."""
        self.p.locator(what).first.dispatch_event("click")

    def side(self):
        """The side is a drawer in a narrow window."""
        for b in ("#sideOpen", "#tmSide"):
            if self.p.locator(b).is_visible():
                return self.click(b)

    def view(self, name: str):
        self.side()
        self.click(f'#views [data-view="{name}"]')
        self.p.wait_for_function("n => document.querySelector(`#views [data-view='${n}']`).getAttribute('aria-current') === 'true'", arg=name)
        self.p.wait_for_selector("#grid .card, #empty:not([hidden])")

    def kind(self, name: str):
        self.side()
        with self.p.expect_response(re.compile("/api/images")):
            self.click(f'#kinds [data-kind="{name}"]')
        self.p.wait_for_selector(f'#kinds [data-kind="{name}"][aria-pressed=true]', state="attached")
        self.p.wait_for_selector("#grid:not([inert]) .card, #empty:not([hidden])")

    def called(self, *names: str):
        """The heading names the list: the kind, the view, or both."""
        first, *rest = (say(tr(n), self.language) for n in names)
        want, now = " - ".join([first, *(n.lower() for n in rest)]), self.p.inner_text("#viewTitle")
        assert now == want, f"the heading is {now!r} and not {want!r}"

    def search(self, words: str):
        self.typed += [words, *words.split()]
        with self.p.expect_response(re.compile("/api/images")):
            self.p.fill("#q", words)
            self.p.press("#q", "Enter")
        self.p.wait_for_function(f"""() => !document.querySelector('#grid').inert && !{self.has("#count", "Още се търси по смисъл")}
            && document.querySelector('#grid .card, #empty:not([hidden])')""")

    def photo(self, words: str):
        self.search(words)
        self.click(".card .open")
        self.p.wait_for_selector("#viewer:not([hidden]) #vText > *")

    def text(self, words: str):
        self.photo(words)
        self.click("#vDoc")
        self.p.wait_for_selector(".viewer.doc .vedit")

    def tags(self):
        self.side()
        self.click("#openTags")
        self.p.wait_for_selector(".tagcard")

    def setting(self, tab: str):
        self.side()
        self.press("#openSettings")
        self.click(f"#tab_{tab}")
        self.p.wait_for_selector(f"#panel_{tab}:not([hidden])")

    def start(self):
        self.go("/start", "#screen > *")


SCREENS = []


def screen(settle=True):
    def keep(f):
        SCREENS.append((f.__name__.replace("_", "-"), f, settle))
        return f
    return keep


# ---- start screen

@screen()
def start_known(w):
    w.start()


@screen()
def start_first(w):
    w.change("/api/start", lambda d: d.update(folders=[], last=[], default=[], open=[]))
    w.start()


@screen()
def start_one_folder(w):
    w.change("/api/start", lambda d: d.update(folders=d["folders"][:1], last=[], default=[d["folders"][0]["path"]], open=[]))
    w.start()


@screen()
def start_nothing_ticked(w):
    w.start()
    while w.p.locator(".known input:checked").count():
        w.p.locator(".known input:checked").first.click()


@screen()
def start_missing(w):
    def edit(d):
        gone = [f for f in d["folders"] if not f["exists"]]
        d.update(last=[gone[0]["path"]], default=[gone[0]["path"]], open=[])
    w.change("/api/start", edit)
    w.start()


@screen()
def start_opening(w):
    w.say("/api/open", 200, {"state": "scanning", "paths": ["/a"], "name": FOLDERS[4], "done": 3210, "total": 10200})
    w.start()


@screen()
def start_error(w):
    w.say("/api/open", 200, {"state": "error", "paths": ["/a"], "name": "Camera", "message": tr("В тази папка няма снимки: {path}", path=f"{w.photos}/{FOLDERS[4]}")})
    w.start()


@screen()
def start_no_server(w):
    w.p.route(re.compile("/api/open$"), lambda r: r.abort())
    w.start()


@screen()
def start_choose_folder(w):
    w.start()
    w.click(f"text={say(tr('Добави друга папка'), w.language)}")
    w.p.fill(".picker .path input", str(w.work / "home"))
    w.click(".picker .path .btn")
    w.p.wait_for_function("() => document.querySelectorAll('.picker .list button').length > 40")


@screen()
def start_choose_wrong(w):
    w.start()
    w.click(f"text={say(tr('Добави друга папка'), w.language)}")
    w.p.wait_for_selector(".picker .list button")
    w.p.fill(".picker .path input", "/няма/такава/папка")
    w.typed += ["/няма/такава/папка"]
    w.click(".picker .path .btn")
    w.p.wait_for_selector(".picker .info.bad")


@screen()
def start_forget(w):
    w.start()
    w.click(".known li .btn")
    w.p.wait_for_selector("dialog[open]")


# ---- gallery

@screen()
def gallery(w):
    w.go()


@screen()
def gallery_side(w):
    w.go()
    w.side()


@screen()
def gallery_side_folders(w):
    """One folder is closed from the side, without leaving the page, and has photos that wait.
    The server only seems to close it, because the next screens need it open."""
    boxes, closed = "#folder input:checked", []

    def edit(d):
        d["open"] = [p for p in d["open"] if p not in closed]
        for f in d["folders"]:
            f["waiting"] = 1234 if f["path"] in closed else 0
    w.change("/api/start", edit)
    w.say("/api/show", 200, {"ok": True})
    w.change("/api/auto", lambda d: d.update(folders=[p for p in d["folders"] if p not in closed]))
    w.go()
    w.side()
    w.p.evaluate("window.samePage = true")
    n, box = w.p.locator(boxes).count(), w.p.locator(boxes).first
    closed.append(box.get_attribute("value"))
    with w.p.expect_response(re.compile("/api/images")):
        box.click()
    w.p.wait_for_selector("#folder .closed .where:nth-child(3)")
    assert w.p.locator(boxes).count() == n - 1 and w.p.evaluate("window.samePage")


@screen()
def gallery_scrolled(w):
    w.go()
    w.p.evaluate("document.querySelector('#scroll').scrollTop = 1500")
    w.p.wait_for_timeout(150)


@screen(settle=False)
def gallery_loading(w):
    w.hold("/api/images")
    w.go(wait=".skeleton")


@screen()
def gallery_error(w):
    w.say("/api/images", 500, {"error": tr("Нещо се обърка в програмата. Подробностите са в дневника.")})
    w.go()


@screen()
def gallery_no_server(w):
    w.go()
    w.p.route(re.compile("/api/"), lambda r: r.abort())
    w.p.evaluate("import('/static/status.js').then((m) => m.poll())")
    w.p.wait_for_selector("#offline:not([hidden])")


@screen()
def gallery_nothing_found(w):
    w.go()
    w.search("няма такова нещо никъде")


@screen()
def gallery_long_search(w):
    w.go()
    w.search(f'"{MANY_WORDS}"')


@screen()
def gallery_two_tags(w):
    w.go()
    w.search('таг:"вила" таг:"море"')
    w.side()


# ---- search

NO_DOWNLOAD = "{name} не може да се изтегли. Нужни са интернет и място на диска. ({why})"
NONE_YET = [{"key": k, "name": n, "size": s, "state": "missing", "message": ""} for k, n, s in
            (("text", "bge-m3", 585539515), ("english", "opus-mt-bg-en", 309681498), ("look", "SigLIP 2", 1500000000))]


def models(w, models, download=None, done=9):
    """The gallery with these models. The search by meaning is without them, so it is by words."""
    w.change("/api/auto", lambda d: d.update(models=models, download=download))
    w.change("/api/images", lambda d: d.update(without="model") if d.get("mode") == "meaning" else None)


@screen()
def search_groups(w):
    w.go()
    w.search("вила баня море")
    w.p.wait_for_selector(".nearhead", state="attached")


@screen()
def search_beside(w):
    def other(d):
        for it in d["items"][-3:] if d.get("mode") == "meaning" else ():
            it["why"] = {"how": "beside", "text": "", "marks": []}

    w.change("/api/images", other)
    search_groups(w)


@screen()
def search_words(w):
    w.go()
    w.search("фактура за ток от папка документи")


@screen()
def search_exact(w):
    w.go()
    w.search("фактура ток")
    w.click('#searchMode [data-how="exact"]')
    w.p.wait_for_selector("#sort:not([hidden])")


@screen()
def search_not_sure(w):
    w.go()
    w.search("застраховка баня планина покрив")
    w.p.wait_for_selector("#searchNotes .note")


@screen()
def search_mistake(w):
    w.go()
    w.search("гаранцеонна карта за боилер")
    w.typed += ["гаранционна"]  # what is found instead
    w.p.wait_for_selector("#searchNotes .note")


@screen()
def search_loading(w):
    w.change("/api/images", lambda d: d.update(without="loading") if d.get("mode") == "meaning" else None)
    w.say("/api/search/ready", 200, {"without": "loading"})
    w.go()
    w.p.fill("#q", "фактура за ток")
    w.p.wait_for_function(f"() => {w.has('#count', 'Още се търси по смисъл')}")


@screen()
def search_preparing(w):
    w.change("/api/images", lambda d: d.update(ready={"done": 481, "total": 1490}) if d.get("mode") == "meaning" else None)
    w.change("/api/auto", lambda d: d.update(status={"state": "indexing", "done": 481, "total": 1490, "message": ""}, search={**d["search"], "texts": {"done": 481, "total": 1490}}))
    w.go()
    w.search("фактура за ток")


@screen()
def search_no_models(w):
    models(w, NONE_YET)
    w.go()
    w.search("фактура за ток")
    w.p.wait_for_selector("#searchNotes .btn")


@screen()
def search_download(w):
    models(w, [{**m, "state": "loading"} for m in NONE_YET], {"done": 612_000_000, "total": 2_395_221_013})
    w.go()
    w.search("фактура за ток")
    w.p.wait_for_selector("#searchNotes .progress")


@screen()
def search_model_error(w):
    models(w, [{**NONE_YET[0], "state": "error", "message": tr(NO_DOWNLOAD, name="bge-m3", why="LocalEntryNotFoundError")}, *NONE_YET[1:]])
    w.go()
    w.search("фактура за ток")
    w.p.wait_for_selector("#searchNotes .note.warn")


@screen()
def search_select(w):
    search_groups(w)
    w.click("#selAll")
    w.p.wait_for_selector("#bulk:not([hidden])")


@screen()
def search_opened(w):
    w.go()
    w.photo("rent of a flat")
    w.p.wait_for_selector("#vText .piece")


@screen()
def gallery_huge_numbers(w):
    w.change("/api/counts", lambda d: {k: 1234567 for k in d})
    w.change("/api/kinds", lambda d: {k: 1234567 for k in d})
    w.change("/api/tags", lambda d: [{**t, "count": 1234567} for t in d])
    w.change("/api/images", lambda d: d.update(total=1234567))
    w.go()


@screen()
def gallery_huge_numbers_side(w):
    gallery_huge_numbers(w)
    w.side()


@screen()
def gallery_no_photos(w):
    w.say("/api/images", 200, {"items": [], "total": 0, "marks": [], "news": 0})
    w.say("/api/tags", 200, [])
    w.change("/api/counts", lambda d: {k: 0 for k in d})
    w.change("/api/kinds", lambda d: {k: 0 for k in d})
    w.go()


@screen()
def gallery_notices(w):
    w.change("/api/start", lambda d: d.update(
        absent=[{"path": str(w.photos / GONE), "message": tr("Папката не съществува: {path}", path=w.photos / GONE)}],
        backup_error=tr("Резервното копие на таговете не можа да се направи: {why}", why="No space left on device (/home/data/backups).")))
    w.change("/api/auto", lambda d: d.update(kind_dropped=1234))
    w.go()
    w.p.wait_for_selector("#kindNotice:not([hidden])")


@screen()
def gallery_tagging(w):
    w.change("/api/auto", lambda d: d.update(status={"state": "embedding", "done": 1234, "total": 10200, "message": tr("Разпознаване на снимките…")}))
    w.go()
    w.p.wait_for_selector("#autoBar:not([hidden])", state="attached")
    w.side()


@screen()
def gallery_tagging_error(w):
    w.change("/api/auto", lambda d: d.update(status={"state": "error", "done": 0, "total": 0, "message": tr("Моделът за разпознаване не може да се изтегли. Нужни са интернет и около 1,5 GB място. После опитайте отново.")}))
    w.go()
    w.p.wait_for_selector("#autoStatus.err", state="attached")
    w.side()


@screen()
def gallery_skipped(w):
    w.go()
    w.side()
    w.click("#skipped")
    w.p.wait_for_selector("dialog[open]")


@screen()
def gallery_quit(w):
    w.change("/api/start", lambda d: d.update(busy=True))
    w.go()
    w.side()
    w.click("#quit")
    w.p.wait_for_selector("dialog[open]")


@screen()
def gallery_quit_done(w):
    w.say("/api/quit", 200, {})
    w.go()
    w.side()
    w.click("#quit")
    w.p.wait_for_selector("main.empty")


@screen()
def view_untagged(w):
    w.go()
    w.view("untagged")


@screen()
def view_review(w):
    w.go()
    w.view("review")


@screen()
def view_review_sure(w):
    """Only the sure suggestions are seen, and three clicks accept them."""
    w.go()
    w.view("review")
    w.click("#chance [data-chance=sure]")
    w.p.wait_for_selector("#chance [data-chance=sure][aria-pressed=true]")
    w.click("#selAll")
    w.p.wait_for_function("() => !document.querySelector('#bulkConfirm').disabled")
    seen = w.p.evaluate("[...document.querySelectorAll('#grid .suggestions .n')].filter((n) => n.classList.contains('low')).length")
    assert not seen, f"{seen} unsure suggestions among the sure ones"


@screen()
def view_review_to_check(w):
    w.go()
    w.view("review")
    w.click("#chance [data-chance=check]")
    w.p.wait_for_selector("#chance [data-chance=check][aria-pressed=true]")
    w.search("Договор")


@screen()
def view_review_none_sure(w):
    w.go()
    w.view("review")
    w.kind("photo")
    w.click("#chance [data-chance=sure]")
    w.p.wait_for_selector("#empty:not([hidden])")


@screen()
def view_review_many(w):
    w.go()
    w.view("review")
    w.search("Етикети")


@screen()
def view_review_by_tag(w):
    w.go()
    w.view("review")
    w.p.select_option("#byTag", "електроенергия")
    w.p.wait_for_function("() => document.querySelector('#decideOk').textContent.includes('30')")
    w.click(".card .open")


@screen()
def view_review_error(w):
    """With no photos on the screen there is nothing to review and to select."""
    w.go()
    w.view("review")
    w.p.wait_for_selector("#startReview:not([hidden])")
    w.say("/api/images", 500, {"error": tr("Нещо се обърка в програмата. Подробностите са в дневника.")})
    w.search("Етикети")
    w.p.wait_for_selector("#startReview", state="hidden")
    w.p.wait_for_selector("#selAll:disabled")


@screen()
def view_review_by_tag_error(w):
    """The answers in the bar are for the photos on the screen, not for the ones before them."""
    view_review_by_tag(w)
    w.say("/api/images", 500, {"error": tr("Нещо се обърка в програмата. Подробностите са в дневника.")})
    w.p.select_option("#byTag", index=2)
    w.p.wait_for_selector("#empty:not([hidden])")
    w.p.wait_for_selector("#decide", state="hidden")


@screen(settle=False)
def view_review_loading(w):
    w.go()
    w.view("review")
    w.hold("/api/images")
    w.p.select_option("#sort", "oldest")
    w.p.wait_for_selector(".skeleton")
    w.click("#startReview")  # nothing to open yet


@screen()
def view_check_text(w):
    w.go()
    w.view("check_text")


@screen()
def view_duplicates(w):
    w.go()
    w.view("duplicates")
    w.p.wait_for_selector(".card .copies")


@screen()
def view_documents(w):
    w.go()
    w.kind("document")
    w.p.wait_for_selector("#grid .card")
    w.called("Документи")


@screen()
def view_kind_and_view(w):
    """Both are in the heading, whichever was chosen first, and the side says what its numbers are of."""
    w.go()
    w.called("Всичко")
    w.view("untagged")
    w.called("Без тагове")
    w.kind("document")
    w.called("Документи", "Без тагове")
    w.view("check_text")
    w.called("Документи", "Текст за проверка")
    w.p.wait_for_function(f"() => {w.has('#viewsHead', 'Документи')}")


@screen()
def view_kind_side(w):
    w.go()
    w.kind("other")
    w.called("Други")
    w.side()


@screen()
def view_kind_in_drawer(w):
    """On a phone the choice closes the drawer, and only the heading says what is chosen."""
    w.p.set_viewport_size({"width": 390, "height": 844})
    w.go()
    for name, words in (("other", "Други"), ("other", "Други"), ("document", "Документи")):  # also the one that is chosen already
        w.kind(name)
        w.p.wait_for_selector("#sidebar", state="hidden")
        assert w.p.evaluate("!document.querySelector('#content').inert && document.querySelector('#shade').hidden"), "the photos are still behind the drawer"
        w.called(words)


@screen()
def view_others_none(w):
    w.go()
    w.kind("other")
    w.view("untagged")
    w.called("Други", "Без тагове")


@screen()
def view_similar(w):
    w.go()
    w.photo("Протокол приемане")
    w.click("#vLike")
    w.p.wait_for_selector("#likeStop:not([hidden])")
    w.p.wait_for_selector("#grid .card")


@screen()
def view_similar_back(w):
    """The way back calls the list by the same name as the heading did."""
    w.go()
    w.kind("document")
    w.view("review")
    name = w.p.inner_text("#viewTitle")
    w.click(".card .open")
    w.click("#vLike")
    w.p.wait_for_selector("#likeStop:not([hidden])")
    assert f'"{name}"' in w.p.get_attribute("#likeStop", "aria-label"), "the way back has another name"
    similar = w.p.inner_text("#viewTitle")
    w.kind("photo")
    assert w.p.inner_text("#viewTitle") == similar, "a kind took the name of the similar photos"


@screen()
def select_one(w):
    w.go()
    w.p.hover(".card .fit")
    w.click(".card .check")


@screen()
def select_all(w):
    w.go()
    w.click("#selAll")
    w.p.wait_for_function("() => document.querySelector('#selCount').textContent.includes('29')")


@screen()
def select_outside_list(w):
    w.go()
    w.click("#selAll")
    w.p.wait_for_function("() => document.querySelector('#selCount').textContent.includes('29')")
    w.search("Етикети")


@screen()
def select_all_tags(w):
    select_all(w)
    w.click("#bulkTags .rest")
    w.p.wait_for_selector("dialog[open] .tag")


# ---- tags

@screen()
def tags(w):
    w.go()
    w.tags()


@screen()
def tags_to_kind(w):
    """A kind chosen in the side leaves the tags for the photos, also when it is the one that was chosen."""
    w.go()
    for name, words in (("", "Всичко"), ("document", "Документи"), ("document", "Документи")):
        w.tags()
        w.kind(name)
        w.p.wait_for_selector("#tagPane", state="hidden")
        assert w.p.locator("#grid .card").first.is_visible(), "the photos are not seen"
        w.called(words)


@screen()
def tags_long_name(w):
    w.go()
    w.tags()
    w.p.fill("#tmFind", "про")


@screen()
def tags_not_found(w):
    w.go()
    w.tags()
    w.p.fill("#tmFind", "няма такъв")


@screen()
def tags_picked(w):
    w.go()
    w.tags()
    for i in range(3):
        w.p.locator(".tagcard .mark").nth(i).click()
    w.p.wait_for_function("() => document.querySelector('#tmTouched').textContent")


@screen()
def tags_picked_outside(w):
    w.go()
    w.tags()
    w.click("#tmAll")
    w.p.fill("#tmFind", "ток")
    w.p.wait_for_selector("#tmHidden:not([hidden])")


@screen()
def tags_rename(w):
    w.go()
    w.tags()
    w.p.locator(".tagcard .foot .btn").first.click()


@screen()
def tags_delete(w):
    w.go()
    w.tags()
    w.click("#tmAll")
    w.click("#tmDelete")
    w.p.wait_for_selector("dialog[open]")


@screen()
def tags_merge(w):
    w.go()
    w.tags()
    w.click("#tmAll")
    w.click("#tmMerge")
    w.p.wait_for_function("() => document.querySelector('dialog[open] .touched').textContent")


@screen()
def tags_merge_two(w):
    w.go()
    w.tags()
    for i in range(2):
        w.p.locator(".tagcard .mark").nth(i).click()
    w.click("#tmMerge")
    w.p.wait_for_function("() => document.querySelector('dialog[open] .touched').textContent")
    for _ in range(8):  # only with the keyboard: Tab comes to the button and changes nothing on the way
        if w.p.evaluate("document.activeElement.matches('dialog[open] footer .primary')"):
            return
        w.p.keyboard.press("Tab")
    raise AssertionError("Tab does not come to the button that merges")


@screen()
def tag_photos(w):
    w.go()
    w.tags()
    w.p.fill("#tmFind", "електроенергия")
    w.click(".tagcard .open")
    w.p.wait_for_selector("#tmGrid .card")


@screen()
def tag_photos_marked(w):
    tag_photos(w)
    for i in range(2):
        w.p.locator("#tmGrid .open").nth(i).click()


@screen()
def tag_photo_big(w):
    tag_photos(w)
    w.click("#tmGrid .under .btn")
    w.p.wait_for_selector("dialog[open] img")


# ---- opened photo

@screen()
def viewer(w):
    w.go()
    w.photo("Панорама")


@screen()
def viewer_many_tags(w):
    w.go()
    w.photo("Етикети")


@screen()
def viewer_long_text(w):
    w.go()
    w.photo("Договор Младост")


@screen()
def viewer_long_text_scrolled(w):
    viewer_long_text(w)
    w.p.evaluate("document.querySelector('.vtext').scrollIntoView({ block: 'center' })")


@screen()
def viewer_long_name(w):
    w.go()
    w.photo("Протокол приемане")


@screen()
def viewer_copy(w):
    w.go()
    w.photo("Договор Младост")
    w.click("#vCopiesList button")
    w.p.wait_for_function(f"() => {w.has('#vPos', 'извън списъка')}")


@screen()
def viewer_zoomed(w):
    w.go()
    w.photo("Гаранция бойлер")
    for _ in range(3):
        w.click("#vZoomIn")


@screen()
def viewer_broken(w):
    w.go()
    w.photo("Повредена")
    w.p.wait_for_selector("#vMsg.err")


@screen(settle=False)
def viewer_loading(w):
    w.go()
    w.hold("/image/")
    w.photo("Панорама")
    w.p.wait_for_selector("#vMsg:not([hidden])")


@screen()
def viewer_review(w):
    w.go()
    w.view("review")
    w.click("#startReview")
    w.p.wait_for_selector("#vText > *")


@screen()
def viewer_review_sure(w):
    w.go()
    w.view("review")
    w.click("#chance [data-chance=sure]")
    w.search("Младост")
    w.click("#startReview")
    w.p.wait_for_selector("#vOther p")


@screen()
def text_long(w):
    w.go()
    w.text("Договор Младост")


@screen()
def text_short(w):
    w.go()
    w.text("Гаранция бойлер")


@screen()
def text_none(w):
    """There is no text to put beside the photo, so the button does not look pressed and a message says why."""
    w.go()
    w.photo("Панорама")
    w.click("#vDoc")
    w.p.wait_for_selector(".toast span")


@screen()
def text_wide(w):
    """The border was dragged far to the left in a bigger window."""
    w.go()
    w.p.evaluate("document.querySelector('#viewer').style.setProperty('--textw', '1620px')")
    w.text("Договор Младост")


@screen()
def text_to_check(w):
    w.go()
    w.text("Проверка текст")
    w.p.focus(".vedit")
    w.p.keyboard.type("Нов ред ")


@screen()
def text_checked_by_opus(w):
    w.change("/api/text/*", lambda d: d)
    w.p.route(re.compile(r"/api/text/\d+$"), lambda r: r.fulfill(json={**r.fetch().json(), "verify": {
        "state": "error", "message": say(tr("Claude върна грешка: {why}", why="You have reached the limit"), w.language), "finished": time.time()}}))
    w.go()
    w.text("Проверка текст")


@screen()
def text_leave(w):
    text_to_check(w)
    w.click("#vNext" if w.p.locator("#vNext").is_enabled() else "#vClose")
    w.p.wait_for_selector("dialog[open]")


@screen()
def text_opus_question(w):
    w.go()
    w.text("Проверка текст")
    w.click(".vtextsec .btn:has-text('Opus')")
    w.p.wait_for_selector("dialog[open]")


# ---- settings, help, messages

@screen()
def settings_suggestions(w):
    w.go()
    w.setting("general")


@screen()
def settings_changed(w):
    w.go()
    w.setting("general")
    w.click("#s_folder_enabled")


@screen()
def settings_leave(w):
    settings_changed(w)
    w.click("#setClose")
    w.p.wait_for_selector("dialog.dialog:not(.settings)[open]")


@screen()
def settings_language(w):
    """Another language loads the page again, so it asks about what is not saved."""
    settings_changed(w)
    w.click("#language [aria-pressed=false]")
    w.p.wait_for_selector("dialog.dialog:not(.settings)[open]")


@screen()
def settings_vocabulary(w):
    w.go()
    w.setting("vocab")


@screen()
def settings_rules(w):
    w.go()
    w.setting("rules")


@screen()
def settings_text(w):
    w.go()
    w.setting("text")
    w.p.wait_for_function("() => document.querySelector('#ocrInfo').textContent")


@screen()
def settings_text_download(w):
    w.change("/api/auto", lambda d: d.update(download={"done": 7_300_000, "total": 17_936_302}))
    settings_text(w)


@screen()
def settings_text_no_reader(w):
    w.change("/api/auto", lambda d: d.update(ocr={**d["ocr"], "available": False, "reader": "", "tesseract": False,
        "message": tr("Tesseract не е инсталиран. Инсталирайте го с: sudo apt install tesseract-ocr tesseract-ocr-bul")}))
    w.go()
    w.setting("text")


@screen()
def settings_search(w):
    w.go()
    w.setting("search")


@screen()
def settings_search_missing(w):
    w.change("/api/auto", lambda d: d.update(models=[*NONE_YET[:2], {**NONE_YET[2], "state": "error", "message": tr(NO_DOWNLOAD, name="SigLIP 2", why="OSError")}],
                                             settings={**d["settings"], "ocr_enabled": "0"}, search={**d["search"], "texts": {"done": 12, "total": 1490}}))
    w.go()
    w.setting("search")


@screen()
def settings_data(w):
    w.go()
    w.setting("data")
    w.p.wait_for_selector("#copies .btn")


@screen()
def settings_restore(w):
    settings_data(w)
    w.click("#copies .btn")
    w.p.wait_for_selector("dialog.dialog:not(.settings)[open]")


@screen()
def help_window(w):
    w.go()
    w.side()
    w.press("#openHelp")
    w.p.wait_for_selector("#help[open]")


@screen()
def message(w):
    w.go()
    w.photo("Панорама")
    w.p.keyboard.press("k")
    w.p.wait_for_selector(".toast button")


# ================================================================ one browser

SETTLED = """() => document.fonts.status === 'loaded' && !document.querySelector('.skeleton') &&
  [...document.images].every((i) => i.complete || i.getBoundingClientRect().top > innerHeight || i.getBoundingClientRect().bottom < 0 || !i.checkVisibility())"""
NEXT_FRAME = "() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"
PRESS = "button, a[href], input, select, textarea, summary, [tabindex='0']"
# what makes one button look different from another: not its words, but its classes, state and place
LOOK = """(all) => { const seen = window.__looks ??= new Set(), top = [...document.querySelectorAll('dialog[open]')].pop(), out = [];
  all.forEach((e, i) => {
    const r = e.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (!e.checkVisibility() || e.disabled || e.closest('[inert]') || (top && !top.contains(e)) || x < 0 || y < 0 || x > innerWidth || y > innerHeight) return;
    const hit = document.elementFromPoint(x, y); if (!hit || !(e.contains(hit) || hit.contains(e))) return;
    const place = e.closest('.tag, .suggestions, .bulk, .vbar, .stage, .vpanel, .viewhead, .topbar, #tags, .sidebar, .dialog, .tagcard, .card, .toast, .note, .screen, .vtextsec');
    const state = ['aria-pressed', 'aria-current', 'aria-selected', 'aria-checked'].map((a) => e.getAttribute(a)).join();
    out.push([i, [e.tagName, e.type, e.className, state, e.checked, place && place.className, !!e.closest('.sel')].join('|')]);
  });
  return out; }"""


def start_server(work: Path, name: str, port: int):
    data = work / name
    shutil.copytree(work / "data", data)
    env = {**os.environ, "HOME": str(work / "home"), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("GALLERY_DATA", None)
    python = (work / "python").read_text()
    server = subprocess.Popen([python, str(Path(__file__).resolve()), "--serve", "--data", str(data), "--port", str(port), "--no-browser", "--no-auto"],
                              cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    said = ""
    for line in server.stdout:
        said += line
        if m := re.search(r"http://\S+", line):
            if "работи на" in line:
                return server, m[0].rstrip("/")
    raise RuntimeError(f"The gallery did not start:\n{said}")


def serve(args: list[str]) -> int:
    """The gallery itself, but with the stand-ins for the models. Runs with the Python of the project."""
    import fake_models
    from gallery import models, session
    from gallery.__main__ import main

    session.Models = lambda folder: models.Models(folder, given=fake_models.given())
    return main(args)


def ask(url: str, body=None):
    req = urllib.request.Request(url, headers={"Content-Type": "application/json"}, data=None if body is None else json.dumps(body).encode())
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
        return json.loads(r.read())


def open_folders(url: str, work: Path) -> None:
    ask(url + "/api/open", {"paths": [str(work / "Снимки" / f) for f in FOLDERS]})
    until = time.time() + 60
    while (now := ask(url + "/api/open"))["state"] != "ready":
        if time.time() > until or now["state"] == "error":
            raise RuntimeError(f"The folders did not open: {now}")
        time.sleep(.05)
    while ask(url + "/api/auto")["duplicates"]["working"]:
        time.sleep(.05)


def of_the_user(work: Path) -> set[str]:
    """Everything Bulgarian in the sample data: it stays Bulgarian in the English interface."""
    with sqlite3.connect(f"file:{work / 'data' / 'gallery.db'}?mode=ro", uri=True) as conn:
        found = {text for select in ("SELECT name FROM tags", "SELECT tag FROM vocab", "SELECT prompt FROM vocab", "SELECT words FROM text_rules", "SELECT tag FROM text_rules",
                                     "SELECT value FROM settings", "SELECT name FROM images", "SELECT path FROM roots", "SELECT text FROM ocr") for text, in conn.execute(select) if text}
        found |= {word for note, in conn.execute("SELECT note FROM image_tags WHERE note IS NOT NULL") for word in re.findall("„([^“]*)“", note)}
    found |= {line.strip() for text in found for line in text.splitlines()} | {f.stem for f in work.rglob("*")} | {GONE} | {part for f in FOLDERS for part in (f, f.split("/")[0])}
    return {text for text in found if CYRILLIC.search(text)}


def not_of_the_user(text: str, known: set[str]) -> bool:
    for theirs in sorted(known, key=len, reverse=True):
        text = text.replace(theirs, " ")
    return bool(CYRILLIC.search(text))


def walk(job: dict) -> list[dict]:
    """A part of the screens, in its own browser and with its own copy of the program and the data.
    Each screen is reached once, and then the window gets every size of the job."""
    from playwright.sync_api import sync_playwright

    work, shots = Path(job["work"]), Path(job["out"]) / "shots"
    sizes = [dict(zip(("width", "height"), map(int, s.split("x")))) for s in job["sizes"]]
    server, url = start_server(work, f"data-{job['port']}", job["port"])
    results = []
    try:
        open_folders(url, work)
        ask(url + "/api/settings", {"language": job["language"]})
        known = of_the_user(work)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--disable-gpu"], ignore_default_args=["--hide-scrollbars"])
            context = browser.new_context(viewport=sizes[0], locale="bg-BG", reduced_motion="reduce", has_touch=job["touch"], is_mobile=job["touch"])
            context.add_init_script("localStorage.clear(); sessionStorage.clear(); window.close = () => {};")
            context.set_default_timeout(8000)
            page = context.new_page()
            page.on("dialog", lambda d: d.accept())
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            looks: set = set()
            opt = {"text": TEXT, "edge": EDGE, "beside": BESIDE, "under": UNDER, "least": 36 if job["touch"] else 24, "language": job["language"]}
            for name, reach, settle in job["part"]:
                errors.clear()
                at, began = job["sizes"][0], time.time()
                try:
                    page.unroute_all(behavior="ignoreErrors")
                    page.emulate_media(color_scheme=job["themes"][at][0])
                    page.set_viewport_size(sizes[0])
                    page.mouse.move(0, 0)
                    walker = Walk(page, url, work, job["language"])
                    SCREENS[reach][1](walker)
                    for at, size in zip(job["sizes"], sizes):
                        got = {"screen": name, "size": at + ("-touch" if job["touch"] else ""), "themes": {}, "states": [], "failed": None}
                        page.set_viewport_size(size)
                        page.evaluate(NEXT_FRAME)
                        if settle:
                            page.wait_for_function(SETTLED)
                        for theme in job["themes"][at]:
                            page.emulate_media(color_scheme=theme)
                            if not job["touch"]:
                                page.mouse.move(0, 0)
                            page.screenshot(path=shots / f"{name}-{got['size']}-{theme}.jpg", type="jpeg", quality=88)
                            got["themes"][theme] = page.evaluate(MEASURE, {**opt, "colors": theme != job["themes"][at][0]})
                            got["themes"][theme]["cyrillic"] = [c for c in got["themes"][theme]["cyrillic"] if not_of_the_user(c["text"], known | {*walker.typed})]
                        if at == job["states"]:  # the last size, because this moves the focus
                            for theme in job["themes"][at]:
                                page.emulate_media(color_scheme=theme)
                                got["states"] += states(page, opt, theme, looks)
                        got["errors"], got["seconds"] = list(errors), round(time.time() - began, 2)
                        results.append(got)
                except Exception as e:  # the other screens are still worth seeing
                    results.append({"screen": name, "size": at, "themes": {}, "states": [], "errors": list(errors), "failed": f"{type(e).__name__}: {str(e).splitlines()[0]}"})
                    page.screenshot(path=shots / f"{name}-{at}-FAILED.jpg", type="jpeg")
            browser.close()
    except Exception:
        results.append({"screen": "-", "size": " ".join(job["sizes"]), "themes": {}, "states": [], "errors": [], "failed": traceback.format_exc()})
    finally:
        server.terminate()
        server.wait(10)
    return results


def states(page, opt: dict, theme: str, looks: set) -> list[dict]:
    """Every kind of button and field once under the pointer and once with the focus."""
    out = []
    everything = page.evaluate_handle("(press) => [...document.querySelectorAll(press)]", PRESS)  # one list: the page may change meanwhile
    for i, look in everything.evaluate(LOOK):
        if (theme, look) in looks:
            continue
        looks.add((theme, look))
        e = everything.evaluate_handle("(all, i) => all[i]", i).as_element()
        try:
            box = e.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            out.append({"theme": theme, "state": "hover", **page.evaluate(MEASURE, {**opt, "element": e})})
            page.mouse.move(0, 0)
            page.keyboard.press("Shift")  # so that the browser shows the focus, as after Tab
            e.evaluate("(e) => e.focus({ preventScroll: true })")
            if not e.is_enabled():  # the focus on another field switched it off
                continue
            out.append({"theme": theme, "state": "focus", **page.evaluate(MEASURE, {**opt, "element": e, "focus": True})})
        except Exception as err:
            out.append({"theme": theme, "state": "lost", "el": look, "text": str(err).splitlines()[0], "lines": []})
    return out


# ================================================================ what was found

def report(results: list[dict], language: str) -> int:
    found: dict[str, dict[str, list[str]]] = {}

    def add(kind: str, what: str, where: str):
        places = found.setdefault(kind, {}).setdefault(what, [])
        if where not in places:
            places.append(where)

    broken = [r for r in results if r["failed"]]
    for r in results:
        for e in r["errors"]:
            add("ERRORS IN THE PAGE", e, f"{r['screen']} {r['size']}")
        for theme, m in r["themes"].items():
            for c in m["cyrillic"]:
                add("NOT TRANSLATED", f"{c['how']}  {c['el']}  {c['text'][:120]}", f"{r['screen']} {r['size']}")
            if m["lang"] != language:
                add("LANGUAGE OF THE PAGE", m["lang"], f"{r['screen']} {r['size']}")
            at, wide = f"{r['screen']} {r['size']}", f"{r['screen']} {r['size']} {theme}"
            for p in m["pairs"]:
                add("SCROLL BARS", f"{p['a']}  {'contains' if p['how'] == 'inside' else 'is beside' if p['how'] == 'beside' else 'is above'}  {p['b']}", at)
            if m["page"]:
                add("PAGE SCROLLS SIDEWAYS", f"{m['page']} px", at)
            for c in m["contrast"]:
                add("CONTRAST", f"{c['ratio']}:1 instead of {c['need']}  {theme}  {c['kind']}  {c['el']}  {c['color']} on {c['ground']}", at)
            for c in m["unreachable"]:
                add("CANNOT BE REACHED", f"{c['el']}  {c['text']}", f"{at} ({c['by']} px under the window)")
            for s in m["scroll"]:
                if s["x"]:
                    add("sideways lists", f"{s['el']}", f"{at} ({s['x']} px hidden)")
            for c in m["clipped"]:
                if c["how"] != "dots" or not c["title"]:
                    add("clipped", f"{c['how']}  {c['el']}" + ("" if c["how"] != "dots" else "  without a title"), f"{at} ({c['by']} px)")
            for c in m["covered"]:
                add("covered", f"{c['el']}  by  {c['by']}", wide)
            for c in m["small"]:
                add("small text", f"{c['size']}  {c['el']}", at)
            for c in m["tiny"]:
                add("small target", c["el"], f"{at} ({c['size']})")
            for c in m["names"]:
                add("without a name", f"{c['el']}  {c['text']}", at)
        for s in r["states"]:
            at = f"{r['screen']} {r['size']}"
            if s["state"] == "lost":
                add("states not measured", s["el"], at)
            for c in s["lines"]:
                if c["ratio"] < c["need"]:
                    add("CONTRAST", f"{c['ratio']}:1 instead of {c['need']}  {s['theme']}  {s['state']}  {c['kind']}  {c['el']}  {c['color']} on {c['ground']}", at)
            if ring := s.get("ring"):
                if not ring["width"] or ring["ratio"] < EDGE:
                    add("CONTRAST", f"{ring['ratio']}:1 instead of {EDGE}  {s['theme']}  focus ring  {s['el']}", at)
                if 1 < ring["cut"] <= 8:  # with more the button itself is partly scrolled away
                    add("focus ring is cut", f"{s['el']}  by  {ring['by']}  ({ring['cut']} px)", at)
    for kind in sorted(found, key=lambda k: not k.isupper()):
        print(f"\n== {kind}: {len(found[kind])}")
        for what, places in sorted(found[kind].items(), key=lambda x: -len(x[1])):
            print(f"  {what}\n      {len(places)}x: {'; '.join(places[:4])}{' ...' if len(places) > 4 else ''}")
    for r in broken:
        print(f"\nNOT REACHED: {r['screen']} {r['size']}: {r['failed']}")
    fails = sum(len(v) for k, v in found.items() if k.isupper())
    print(f"\n{len(results)} screens measured, {fails} problems that must be fixed, {len(broken)} screens not reached.")
    return 2 if broken else 1 if fails else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, help="a folder of its own for the pictures and the report")
    p.add_argument("--size", action="append", choices=SIZES, help="only this window size")
    p.add_argument("--theme", action="append", choices=THEMES, help="only this theme")
    p.add_argument("--screen", action="append", help="only screens with this in the name")
    p.add_argument("--language", choices=LANGUAGES, default="bg", help="the language of the interface")
    p.add_argument("--quick", action="store_true", help="only 1440x900 in both themes and 390x844, for the time you work on something")
    p.add_argument("--port", type=int, default=8790)
    p.add_argument("--jobs", type=int, default=max(1, min(5, (os.cpu_count() or 4) // 2)), help="browsers at the same time")
    p.add_argument("--seed", type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.seed:
        seed(args.seed)
        return 0
    if not args.out:
        p.error("--out is needed")
    out = args.out.resolve()
    work, mark = out / "work", out / ".ui-check"
    if out.exists() and any(out.iterdir()) and not mark.exists():
        p.error(f"{out} has other files in it; give an empty folder")
    for old in (work, out / "shots"):
        shutil.rmtree(old, ignore_errors=True)
    for new in (work, out / "shots"):
        new.mkdir(parents=True)
    mark.touch()

    began = time.time()
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "GALLERY_DATA")}
    uv = ["uv", "run", "--project", str(ROOT), "python"]
    (work / "python").write_text(subprocess.run([*uv, "-c", "import sys; print(sys.executable, end='')"], check=True, capture_output=True, text=True, env=env).stdout)
    subprocess.run([*uv, str(Path(__file__).resolve()), "--seed", str(work)], check=True, env=env)
    print(f"Sample data: {time.time() - began:.0f} s", flush=True)

    screens = [(name, i, settle) for i, (name, _, settle) in enumerate(SCREENS) if any(x in name for x in args.screen or [""])]
    sizes, themes = args.size or SIZES, {s: args.theme or THEMES for s in SIZES}
    everything = not (args.size or args.theme or args.quick)
    if args.quick:
        sizes, themes = [STATES_AT, "390x844"], {**themes, "390x844": THEMES[:1]}
    elif everything:
        themes = {s: THEMES if s in BOTH_AT else THEMES[:1] for s in SIZES}
    wide, narrow = [s for s in sizes if int(s.split("x")[0]) > NARROW], [s for s in sizes if int(s.split("x")[0]) <= NARROW]
    wide.sort(key=lambda s: s == STATES_AT)
    base = {"work": str(work), "out": str(out), "themes": themes, "touch": False, "language": args.language, "states": STATES_AT if everything else None}
    plans = [({"sizes": wide}, screens, 4), ({"sizes": narrow}, screens, 2)]
    if everything:  # the narrow windows also under a finger
        plans.append(({"sizes": narrow, "touch": True, "themes": {s: THEMES[:1] for s in SIZES}}, [x for x in screens if x[0] in TOUCHED], 1))
        plans.append(({"sizes": [ZOOM], "themes": {ZOOM: THEMES[:1]}}, [x for x in screens if x[0] in ZOOMED], 1))
    jobs = [{**base, **plan, "part": part[k::parts]} for plan, part, parts in plans if plan["sizes"] for k in range(parts) if part[k::parts]]
    for i, job in enumerate(jobs):
        job["port"] = args.port + 20 * i
    with ProcessPoolExecutor(args.jobs, mp_context=multiprocessing.get_context("spawn")) as pool:
        results = [r for part in pool.map(walk, jobs) for r in part]
    (out / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), "utf-8")
    code = report(results, args.language)
    print(f"Pictures: {out / 'shots'}\nEverything measured: {out / 'report.json'}\nTime: {time.time() - began:.0f} s")
    return code


if __name__ == "__main__":
    sys.exit(serve(sys.argv[2:]) if sys.argv[1:2] == ["--serve"] else main())
