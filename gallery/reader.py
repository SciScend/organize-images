"""Reading the text of a page with PP-OCR, through ONNX Runtime. It finds more words than Tesseract on photos of documents.

The numbers were chosen by measuring, see docs/search-and-tagging-design.md. ocr.py decides which images are read, and when.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import numpy as np
from PIL import Image, ImageOps

from . import db

NAME = "ppocr-1"       # who has read a text, in the table ocr; another one after a change here means: read everything again
SECONDS_PER_PAGE = 8.0
SIDE = 2000            # longer side of a page in pixels; 3000 reads nothing more
STANDS = 1.5           # a line this many times higher than it is wide stands upright
TURNED = 0.4           # with more than this share of the characters in such lines the page may be on its side

LOOK_ALIKE = str.maketrans("ABEKMHOPCTXYaeopcxykmhtbu", "АВЕКМНОРСТХУаеорсхукмнтьи")
NOT_BULGARIAN = str.maketrans("ыэё", "ъее")


def bulgarian_letters(text: str) -> str:
    """Corrects what a reader of Cyrillic that was not made for Bulgarian mixes up: Latin letters inside Cyrillic words,
    letters that Bulgarian does not have, and the soft sign, which in Bulgarian stands only before "о"."""

    def word(m: re.Match) -> str:
        w = m[0]
        if not re.search("[а-яА-Я]", w):
            return w
        w = re.sub("Ь(?![оО])", "Ъ", re.sub("ь(?![оО])", "ъ", w.translate(LOOK_ALIKE)))
        return w.translate(NOT_BULGARIAN)

    return re.sub(r"[^\W\d_]+", word, text)


def open_page(path: str, rotation: int = 0) -> Image.Image:
    """Gray, and turned the way the user sees it. Raises OSError or another error of Pillow when the file cannot be opened."""
    with Image.open(path) as im:
        im.draft("L", (SIDE, SIDE))  # fast JPEG downscale
        im = db.turn(ImageOps.exif_transpose(im), rotation).convert("L")
    im.thumbnail((SIDE, SIDE))
    return im


class Page(NamedTuple):
    lines: list[str]
    letters: float  # how many there are, each one counted as far as the model is sure of its line
    turned: float   # share of the characters in lines that stand upright


class PageReader:
    """lines, letters: the files of the two models. known: the file that names the characters which the second one knows."""

    def __init__(self, lines: Path, letters: Path, known: Path, made: Path):
        """made: where to write these characters, one on a line, as the library wants them."""
        import yaml
        from rapidocr import LangDet, LangRec, ModelType, OCRVersion, RapidOCR

        characters = yaml.safe_load(known.read_text("utf-8"))["PostProcess"]["character_dict"]
        made.write_text("".join(f"{c}\n" for c in characters), "utf-8")
        self.engine = RapidOCR(params={
            "Global.max_side_len": SIDE, "Global.log_level": "warning", "EngineConfig.onnxruntime.intra_op_num_threads": 4,
            "Det.ocr_version": OCRVersion.PPOCRV6, "Det.lang_type": LangDet.CH, "Det.model_type": ModelType.SMALL, "Det.model_path": str(lines),
            "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.lang_type": LangRec.CYRILLIC, "Rec.model_type": ModelType.MOBILE,
            "Rec.model_path": str(letters), "Rec.rec_keys_path": str(made),
            "Rec.rec_batch_num": 1})  # in a group the short lines are filled up to the longest one and are read worse

    def _once(self, im: Image.Image) -> Page:
        found = self.engine(np.asarray(im.convert("RGB")))
        lines, sure, boxes = list(found.txts or ()), found.scores or (), () if found.boxes is None else found.boxes
        standing = sum(len(line) for box, line in zip(boxes, lines) if np.linalg.norm(box[0] - box[3]) > STANDS * np.linalg.norm(box[0] - box[1]))
        return Page(lines, sum(len(re.findall(r"[^\W\d_]", line)) * s for line, s in zip(lines, sure)), standing / max(1, sum(map(len, lines))))

    def read(self, path: str, rotation: int = 0) -> str:
        im = open_page(path, rotation)
        page = self._once(im)
        if page.turned > TURNED:
            page = max(page, *(self._once(im.rotate(angle, expand=True)) for angle in (90, 270)), key=lambda p: p.letters)
        return bulgarian_letters("\n".join(page.lines)).strip()
