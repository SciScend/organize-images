"""Local image model (SigLIP 2) used for automatic tagging.

Runs on the CPU. Nothing leaves the computer: the model is downloaded once from
Hugging Face into the data folder and then used offline.
"""

from __future__ import annotations

import importlib.util
import os
import threading
from contextlib import contextmanager

import numpy as np
from PIL import Image, ImageOps

from .lang import tr

DEFAULT_MODEL = "google/siglip2-base-patch16-224"
DOWNLOAD_SIZE = 1_500_000_000  # bytes, about


class NoModel(Exception):
    """The model is not on this computer and cannot be downloaded."""


class ImageModel:
    """Thin wrapper: normalized image/text embeddings plus SigLIP's sigmoid score."""

    def __init__(self, name: str = DEFAULT_MODEL, cache_dir: str | os.PathLike | None = None, on_download=None):
        import torch
        from transformers import AutoModel, AutoProcessor

        torch.set_num_threads(min(8, max(1, (os.cpu_count() or 2) - 1)))  # more are not faster here
        self.torch = torch
        self.name = name
        try:  # offline once downloaded
            self.model = AutoModel.from_pretrained(name, cache_dir=cache_dir, local_files_only=True)
            self.processor = AutoProcessor.from_pretrained(name, cache_dir=cache_dir, local_files_only=True)
        except OSError:
            with _watch_download(cache_dir, on_download), online():
                try:
                    self.model = AutoModel.from_pretrained(name, cache_dir=cache_dir)
                    self.processor = AutoProcessor.from_pretrained(name, cache_dir=cache_dir)
                except OSError as e:
                    raise NoModel(tr("Моделът за разпознаване не може да се изтегли. Нужни са интернет и около 1,5 GB място. После опитайте отново.")) from e
        self.model.eval()
        self.scale = float(self.model.logit_scale.detach().exp())
        self.bias = float(self.model.logit_bias.detach())
        self._text_cache: dict[str, np.ndarray] = {}
        self._lock = threading.Lock()

    @staticmethod
    def load_image(path: str, size: int = 448) -> Image.Image | None:
        try:
            with Image.open(path) as im:
                im.draft("RGB", (size, size))
                im = ImageOps.exif_transpose(im)
                im.thumbnail((size, size))
                return im.convert("RGB")
        except (OSError, ValueError, Image.DecompressionBombError):
            return None

    def embed_images(self, images: list[Image.Image]) -> np.ndarray:
        with self._lock, self.torch.inference_mode():
            inputs = self.processor(images=images, return_tensors="pt")
            feats = self.model.get_image_features(**inputs)
            feats = getattr(feats, "pooler_output", feats)
        return _normalize(feats.float().numpy())

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """Embeddings for descriptions, cached (the vocabulary rarely changes)."""
        todo = [t for t in dict.fromkeys(texts) if t not in self._text_cache]
        if todo:
            for t, v in zip(todo, self._embed_texts(todo)):
                self._text_cache[t] = v
        return np.stack([self._text_cache[t] for t in texts]) if texts else np.zeros((0, 1), np.float32)

    def _embed_texts(self, texts: list[str]) -> np.ndarray:
        with self._lock, self.torch.inference_mode():
            # SigLIP was trained with max_length padding; other padding hurts accuracy.
            inputs = self.processor(text=texts, padding="max_length", max_length=64,
                                    truncation=True, return_tensors="pt")
            feats = self.model.get_text_features(**inputs)
            feats = getattr(feats, "pooler_output", feats)
        return _normalize(feats.float().numpy())

    def probs(self, image_vecs: np.ndarray, text_vecs: np.ndarray) -> np.ndarray:
        """Independent per-label probabilities, shape (images, texts)."""
        return 1.0 / (1.0 + np.exp(-(image_vecs @ text_vecs.T * self.scale + self.bias)))


_online = 0
_online_lock = threading.Lock()


@contextmanager
def online():
    """Only in this block may the library of Hugging Face go to its server (see gallery/__init__.py)."""
    global _online
    from huggingface_hub import constants

    with _online_lock:
        _online += 1
        constants.HF_HUB_OFFLINE = False
    try:
        yield
    finally:
        with _online_lock:
            _online -= 1
            constants.HF_HUB_OFFLINE = _online == 0


def _size(folder: str | os.PathLike) -> int:
    """Bytes on the disk, also in files that are still being written."""
    total = 0
    for path, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.lstat(os.path.join(path, name)).st_blocks * 512
            except OSError:
                pass  # renamed meanwhile
    return total


@contextmanager
def _watch_download(folder: str | os.PathLike | None, on_download, every: float = 1.0):
    """Call on_download(bytes so far) while the block runs. The growing folder tells more simply
    than the progress bars of the library, which change from version to version."""
    if folder is None or on_download is None:
        yield
        return
    before, end = _size(folder), threading.Event()

    def watch():
        while not end.is_set():
            on_download(max(0, _size(folder) - before))
            end.wait(every)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        end.set()
        thread.join()


def _normalize(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


_models: dict[str, ImageModel] = {}
_models_lock = threading.Lock()


def get_model(name: str = DEFAULT_MODEL, cache_dir: str | os.PathLike | None = None, on_download=None) -> ImageModel:
    with _models_lock:
        if name not in _models:
            _models[name] = ImageModel(name, cache_dir, on_download)
        return _models[name]


def to_blob(vec: np.ndarray) -> bytes:
    return vec.astype(np.float16).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float16).astype(np.float32)


def available() -> tuple[bool, str]:
    # only looked for: importing them takes seconds, and the window must open at once
    for name in ("torch", "transformers"):
        if importlib.util.find_spec(name) is None:
            return False, tr("Липсва библиотека за автоматично тагване: {name}", name=name)
    return True, ""

