"""Small stand-ins for the models of the search by meaning, for the tests and for scripts/ui_check.py.

They know a few things, each under several names. A text is near to a search when both name the same thing, and a photo
when it has the colour of the thing."""

from __future__ import annotations

import numpy as np
from PIL import Image

THINGS = [  # the beginnings of the words for one thing
    ("лод", "корабче", "плавателен", "boat"), ("велосипед", "колело", "bicycle"), ("наем", "под наем", "rent"), ("гаранци", "сервиз", "warranty"),
    ("рецепт", "кекс", "сладкиш", "cake"), ("концерт", "музика", "concert"), ("ток", "електричество", "electricity"), ("хладилник", "уред", "fridge"),
]
COLORS = ("red", "green", "blue")
ENGLISH = {"червен": "red", "зелен": "green", "гора": "green", "син": "blue", "море": "blue"}


def _unit(v) -> np.ndarray:
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


# The closeness of things that have nothing to do with each other, and of the same thing, is about the one of the real models.

class Text:
    def __init__(self):
        self.asked: list[str] = []

    def vector(self, text: str) -> np.ndarray:
        self.asked.append(text)
        own = np.zeros(1024)
        for n, names in enumerate(THINGS):
            own[n] = any(name in text.lower() for name in names)
        if not own.any():
            own[100 + sum(text.encode()) % 900] = 1
        own = _unit(own) * 0.75 ** 0.5
        own[1023] = 0.25 ** 0.5  # what all texts have in common
        return _unit(own)


class English:
    def english(self, text: str) -> str:
        return " ".join(["A", *(to for word, to in ENGLISH.items() if word in text.lower())]) + "."


class Look:
    name, scale, bias = "google/siglip2-base-patch16-224", 112.0, -16.0

    def __init__(self):
        self.asked: list[str] = []

    @staticmethod
    def load_image(path: str, size: int = 448) -> Image.Image | None:
        try:
            with Image.open(path) as im:
                return im.convert("RGB")
        except OSError:
            return None

    def embed_images(self, images: list[Image.Image]) -> np.ndarray:
        out = np.zeros((len(images), 6))
        out[:, 0] = 0.5
        for row, im in zip(out, images):
            rgb = np.asarray(im, np.float32).mean(axis=(0, 1))
            main = int(rgb.argmax())
            row[1 + main if rgb[main] > np.delete(rgb, main).max() * 1.5 else 4] = 0.75 ** 0.5
        return _unit(out)

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        self.asked += texts
        return _unit([[0.06, *(0.17 * (color in t.lower().split()) for color in COLORS), 0, 1] for t in texts])


class Reader:
    """Reads what `texts` says for the name of the file; an exception there is raised."""

    def __init__(self, texts: dict | None = None):
        self.texts, self.asked = texts or {}, []

    def read(self, path: str, rotation: int = 0) -> str:
        self.asked.append(path)
        text = self.texts.get(path.rsplit("/", 1)[-1], "")
        if isinstance(text, Exception):
            raise text
        return text


def given() -> dict:
    """For gallery.models.Models(folder, given=...)"""
    return {"text": Text, "english": English, "look": Look}
