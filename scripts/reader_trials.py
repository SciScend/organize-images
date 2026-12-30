"""The reader of text that docs/search-and-tagging-design.md chooses (section 4.2), as it was measured. Nothing here is used by the gallery.

    uv run --with onnxruntime==1.32.0 --with rapidocr==3.10.1 python scripts/reader_trials.py          # what is not read yet
    uv run --with onnxruntime==1.32.0 --with rapidocr==3.10.1 python scripts/reader_trials.py 12 34    # only these images

The texts go to data/search-eval/cache/ocr/recipe/, a file for every image, as the models read them: the letters are
corrected later (`bulgarian_letters` in scripts/search_trials.py). `python scripts/search_eval.py reader app recipe`
says how many words of the checked pages are found. The trials of the search and of the tags read a copy of these texts,
cache/ocr/ppocr/.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import NamedTuple

import numpy as np
from PIL import Image, ImageOps

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

import search_eval as ev  # noqa: E402
from gallery import db  # noqa: E402

SIDE = 2000    # longer side of a page in pixels; 3000 reads nothing more
STANDS = 1.5   # a line this many times higher than it is wide stands upright
TURNED = 0.4   # with more than this share of the characters in such lines the page may be on its side
LINES = "PaddlePaddle/PP-OCRv6_small_det_onnx", "28fe5895c24fd108c19eb3e8479f4ab385fbfc62"
LETTERS = "PaddlePaddle/cyrillic_PP-OCRv5_mobile_rec_onnx", "2cef88145434beb8afa9dd82d77d799eb1ad7b29"


class Page(NamedTuple):
    lines: list[str]
    letters: float  # how many there are, each one counted as far as the model is sure of its line
    turned: float   # share of the characters in lines that stand upright


def open_page(path: str, rotation: int = 0) -> Image.Image:
    """Grey and turned the way the user sees it, as for Tesseract, but with its own contrast."""
    with Image.open(path) as im:
        im.draft("L", (SIDE, SIDE))
        im = db.turn(ImageOps.exif_transpose(im), rotation).convert("L")
    im.thumbnail((SIDE, SIDE))
    return im


def load(models: Path, keys: Path):
    """keys: a file that is made here, with the characters that the model knows, one on a line."""
    import yaml
    from huggingface_hub import hf_hub_download
    from rapidocr import LangDet, LangRec, ModelType, OCRVersion, RapidOCR

    def file(model: tuple[str, str], name: str) -> str:
        return hf_hub_download(model[0], name, revision=model[1], cache_dir=models)

    characters = yaml.safe_load(Path(file(LETTERS, "inference.yml")).read_text("utf-8"))["PostProcess"]["character_dict"]
    keys.write_text("".join(f"{c}\n" for c in characters), "utf-8")
    return RapidOCR(params={
        "Global.max_side_len": SIDE, "Global.log_level": "warning", "EngineConfig.onnxruntime.intra_op_num_threads": 4,
        "Det.ocr_version": OCRVersion.PPOCRV6, "Det.lang_type": LangDet.CH, "Det.model_type": ModelType.SMALL, "Det.model_path": file(LINES, "inference.onnx"),
        "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.lang_type": LangRec.CYRILLIC, "Rec.model_type": ModelType.MOBILE,
        "Rec.model_path": file(LETTERS, "inference.onnx"), "Rec.rec_keys_path": str(keys),
        "Rec.rec_batch_num": 1})  # in a group the short lines are filled up to the longest one and are read worse


def read_once(engine, im: Image.Image) -> Page:
    found = engine(np.asarray(im.convert("RGB")))
    lines, sure, boxes = list(found.txts or ()), found.scores or (), () if found.boxes is None else found.boxes
    standing = sum(len(line) for box, line in zip(boxes, lines) if np.linalg.norm(box[0] - box[3]) > STANDS * np.linalg.norm(box[0] - box[1]))
    return Page(lines, sum(len(re.findall(r"[^\W\d_]", line)) * s for line, s in zip(lines, sure)), standing / max(1, sum(map(len, lines))))


def read(engine, im: Image.Image) -> str:
    page = read_once(engine, im)
    if page.turned > TURNED:
        page = max(page, *(read_once(engine, im.rotate(angle, expand=True)) for angle in (90, 270)), key=lambda p: p.letters)
    return "\n".join(page.lines)


def to_read(folder: Path) -> dict[int, tuple[str, int]]:
    """Image -> path and rotation: the pages with a checked text, and the images whose text nobody has checked."""
    pages = {int(row["image"]) for row in ev.read_tsv(folder / "pages.tsv")}
    with contextlib.closing(sqlite3.connect(f"file:{folder / 'corpus' / 'gallery.db'}?mode=ro", uri=True)) as conn:
        return {i: (path, rotation) for i, path, rotation, own in conn.execute(
            "SELECT id, path, rotation, file_mtime IS NULL FROM images JOIN ocr ON image_id = id ORDER BY id") if own or i in pages}


def main(argv: list[str] | None = None) -> int:
    from gallery.__main__ import DEFAULT_DATA

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("images", nargs="*", type=int, help="numbers of images; without them all that the evaluation needs")
    p.add_argument("--data", type=Path, default=DEFAULT_DATA / "search-eval")
    p.add_argument("--reader", default="recipe", help="name of the folder in cache/ocr for the texts")
    args = p.parse_args(argv)
    known, out = to_read(args.data), args.data / "cache" / "ocr" / args.reader
    if unknown := set(args.images) - set(known):
        raise SystemExit(f"nothing to read in {sorted(unknown)}")
    todo = [i for i in args.images or known if not (out / f"{i}.txt").is_file()]
    if not todo:
        print("everything is read")
        return 0
    out.mkdir(parents=True, exist_ok=True)
    engine = load((args.data / "corpus" / "models").resolve(), out.parent / "characters.txt")
    for n, i in enumerate(todo, 1):
        start = time.perf_counter()
        (out / f"{i}.txt").write_text(read(engine, open_page(*known[i])), "utf-8")
        print(f"{n}/{len(todo)}  image {i}  {time.perf_counter() - start:.1f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
