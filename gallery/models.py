"""The models: which files they need, getting these, loading them and letting them go.

One object owns them all, and whoever needs a model borrows it for a while (`with models.use("text") as m`). A model
that nobody has borrowed for ten minutes leaves the memory. A search comes before the work in the background,
which stands still while somebody searches (give_way).

Nothing leaves the computer. The files come from Hugging Face once; every one is of an exact version and is
compared with its known fingerprint before it is used.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

from .ai import DEFAULT_MODEL, DOWNLOAD_SIZE, NoModel, _watch_download, online
from .lang import said, tr

IDLE = 600    # seconds after which a model that nobody uses leaves the memory
QUIET = 10    # seconds after a search in which the work in the background stands still
ENDING = 30   # seconds that the end of the program waits at most for whoever still works with a model


class File(NamedTuple):
    repo: str
    revision: str
    name: str
    size: int
    sha256: str

    def path(self, folder: Path) -> Path:
        """Where huggingface_hub keeps it."""
        return Path(folder) / f"models--{self.repo.replace('/', '--')}" / "snapshots" / self.revision / self.name

    def there(self, folder: Path) -> bool:
        try:
            return self.path(folder).stat().st_size == self.size
        except OSError:
            return False


_BGE = "Xenova/bge-m3", "4de13258303883538bd53b696b452bf8099f0858"
_OPUS = "Helsinki-NLP/opus-mt-bg-en", "8a944b4e892d77f7442095cb960d5c1a794766a5"
_LINES = "PaddlePaddle/PP-OCRv6_small_det_onnx", "28fe5895c24fd108c19eb3e8479f4ab385fbfc62"
_LETTERS = "PaddlePaddle/cyrillic_PP-OCRv5_mobile_rec_onnx", "2cef88145434beb8afa9dd82d77d799eb1ad7b29"
FILES = {
    "text": [
        File(*_BGE, "onnx/model_int8.onnx", 568_456_694, "a206e10e995aa2a833924bcd725ba5dd6c3425cd34bac3cf2b5677cd2a1c51d6"),
        File(*_BGE, "tokenizer.json", 17_082_821, "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790")],
    "english": [
        File(*_OPUS, "pytorch_model.bin", 305_545_233, "d70b781f5cbab570f3080916229145c007de823a264a424f6b0cf4340c4212ba"),
        File(*_OPUS, "source.spm", 996_555, "9202eec091ecf5fd631e32495baf1bf94d90051e9bf65d37586ba0ef05b5d2ee"),
        File(*_OPUS, "target.spm", 788_459, "51e135d125406df3634347bfd769ac5f3ab4716ed819068edc35c38802e008aa"),
        File(*_OPUS, "vocab.json", 2_349_535, "23c05161c798ab9dede197e7bd86103076d96bc13c423cff4cd780f252389b90"),
        File(*_OPUS, "config.json", 1_381, "9040d36f3fa8f83b4bd6d41f6e266e2dedec5caae6465df2f2950b4311038a98"),
        File(*_OPUS, "generation_config.json", 293, "9f17bc57f8892ad000fcde290129e3962a96a9df4514eb53c71e445b60097a3b"),
        File(*_OPUS, "tokenizer_config.json", 42, "0be2379925d2ca12cacb54599c7e12615eefbc4ba550064d67c4542bde478c6f")],
    "reader": [
        File(*_LINES, "inference.onnx", 9_880_512, "d73e0058b7a8086bbd57f3d10b8bcd4ff95363f67e06e2762b5e814fe9c9410e"),
        File(*_LETTERS, "inference.onnx", 8_048_799, "5371ee1ddaa7983cc62d0818d99e982b6804638c85e4f960d59a574094e172e5"),
        File(*_LETTERS, "inference.yml", 6_991, "5c76cc91fa98410178a09f498db10050d0ec1634a660053d3005ab7be581f501")],
}
SEARCH = ("text", "english", "look")  # what a search by meaning needs, all of them or none
NAMES = {"text": "bge-m3", "english": "opus-mt-bg-en", "look": "SigLIP 2", "reader": "PP-OCR"}


def _load_text(folder: Path, name: str, on_download):
    from .meaning import TextModel

    return TextModel(*(f.path(folder) for f in FILES["text"]))


def _load_english(folder: Path, name: str, on_download):
    from .meaning import Translator

    return Translator(FILES["english"][0].path(folder).parent)


def _load_look(folder: Path, name: str, on_download):
    from . import ai

    return ai.get_model(name, folder, on_download)


def _load_reader(folder: Path, name: str, on_download):
    from .reader import PageReader

    return PageReader(*(f.path(folder) for f in FILES["reader"]), Path(folder) / "ppocr-characters.txt")


LOADERS: dict[str, Callable] = {"text": _load_text, "english": _load_english, "look": _load_look, "reader": _load_reader}


class Models:
    """given: models that are already made, by key, in place of the real ones (for tests)."""

    def __init__(self, folder: str | os.PathLike, look: str = DEFAULT_MODEL, given: dict[str, Callable[[], object]] | None = None):
        self.folder, self.look, self.given = Path(folder), look, given
        self._loaded: dict[str, object] = {}
        self._loading: set[str] = set()
        self._locks = {key: threading.Lock() for key in NAMES}  # held while one is loaded
        self._state = threading.Lock()
        self._users: dict[str, int] = dict.fromkeys(NAMES, 0)
        self._used = time.monotonic()
        self._checked: set[File] = set()
        self._errors: dict[str, str] = {}
        self._searched = float("-inf")
        self._closed = False
        self._preparing: threading.Thread | None = None
        self._getting: threading.Thread | None = None
        self._watching: threading.Thread | None = None
        self.progress = {"done": 0, "total": 0}  # of the download, in bytes

    # ------------------------------------------------ files

    def there(self, key: str) -> bool:
        """Are all files of this model on the disk?"""
        if self.given is not None:
            return key in self.given
        if key == "look":
            made = self.folder / f"models--{self.look.replace('/', '--')}" / "snapshots"
            return any((s / "config.json").is_file() and any(s.glob("*.safetensors")) for s in made.glob("*"))
        return all(f.there(self.folder) for f in FILES[key])

    @property
    def searches(self) -> bool:
        """Is everything there that a search by meaning needs?"""
        return all(self.there(key) for key in SEARCH)

    def size(self, key: str) -> int:
        return DOWNLOAD_SIZE if key == "look" else sum(f.size for f in FILES[key])

    def states(self) -> list[dict]:
        """For the page. `message` says in words what went wrong."""
        getting = self.getting
        return [{"key": key, "name": NAMES[key], "size": self.size(key), "message": self._errors.get(key, ""),
                 "state": "loading" if key in self._loading or getting and not self.there(key) and key not in self._errors
                 else "error" if key in self._errors else "ready" if self.there(key) else "missing"} for key in NAMES]

    @property
    def getting(self) -> bool:
        return self._getting is not None and self._getting.is_alive()

    def download(self, keys: Iterable[str], then: Callable[[], None] = lambda: None) -> bool:
        """Get in the background what is missing of these models, and then call then(). False when that goes on already."""
        with self._state:
            if self.getting:
                return False
            keys = [key for key in keys if not self.there(key) or key in self._errors]
            for key in keys:
                self._errors.pop(key, None)
            self.progress = {"done": 0, "total": sum(map(self.size, keys))}
            self._getting = threading.Thread(target=self._download, args=(keys, then), name="download", daemon=True)
            self._getting.start()
            return True

    def _download(self, keys: list[str], then: Callable[[], None]) -> None:
        for key in keys:
            before = self.progress["done"]
            try:
                with _watch_download(self.folder, lambda n: self.progress.update(done=before + min(n, self.size(key)))):
                    if key == "look":
                        _fetch_look(self.look, self.folder)
                    else:
                        for file in FILES[key]:
                            self._checked.discard(file)
                            _fetch(file, self.folder)
                            self._check(file)
                self.progress["done"] = before + self.size(key)
            except NoModel as e:
                self._errors[key] = said(e)
            except Exception as e:  # no internet, no space: many libraries, each with its own errors
                logging.getLogger(__name__).warning("download of %s", key, exc_info=True)
                self._errors[key] = tr("{name} не може да се изтегли. Нужни са интернет и място на диска. ({why})", name=NAMES[key], why=type(e).__name__)
        then()

    def _check(self, file: File) -> None:
        """Once in every run of the program. A file that is not the known one goes away, so that it can be downloaded again."""
        if file in self._checked:
            return
        path = file.path(self.folder)
        with open(path, "rb") as f:
            right = hashlib.file_digest(f, "sha256").hexdigest() == file.sha256
        if not right:
            path.resolve().unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise NoModel(tr("Файлът {name} на модела е повреден и е изтрит. Изтеглете го отново.", name=file.name))
        self._checked.add(file)

    # ------------------------------------------------ in memory

    @contextlib.contextmanager
    def use(self, key: str, on_download: Callable[[int], None] | None = None):
        """Borrow a model. It is loaded when it is not in the memory, and stays there while it is borrowed.
        Raises NoModel when it is not on this computer. on_download: get `look` first when it is not there; told the bytes so far."""
        with self._state:
            if self._closed:
                raise NoModel(tr("Програмата спира."))
            self._users[key] += 1
        try:
            yield self._get(key, on_download)
        finally:
            with self._state:
                self._users[key] -= 1
                self._used = time.monotonic()

    def _get(self, key: str, on_download=None):
        with self._locks[key]:
            if key not in self._loaded:
                self._loading.add(key)
                try:
                    if self.given is not None:
                        if key not in self.given:
                            raise NoModel(tr("Моделът {name} не е изтеглен.", name=NAMES[key]))
                        self._loaded[key] = self.given[key]()
                    else:
                        if on_download is None and not self.there(key):
                            raise NoModel(tr("Моделът {name} не е изтеглен.", name=NAMES[key]))
                        for file in FILES.get(key, ()):
                            self._check(file)
                        self._loaded[key] = LOADERS[key](self.folder, self.look, on_download)
                    self._errors.pop(key, None)
                except Exception as e:
                    self._errors[key] = (said(e) if isinstance(e, NoModel) else
                                         tr("Липсва библиотека: {name}. Затворете галерията и пуснете в папката на програмата: uv sync", name=e.name)
                                         if isinstance(e, ImportError) and e.name else tr("Моделът {name} не може да се зареди: {why}", name=NAMES[key], why=said(e)))
                    raise
                finally:
                    self._loading.discard(key)
                self._watch()
            return self._loaded[key]

    def loaded(self, *keys: str) -> bool:
        return all(key in self._loaded for key in keys)

    def broken(self, *keys: str) -> bool:
        """Did loading or downloading one of them fail? It is not tried again by itself."""
        return any(key in self._errors for key in keys)

    def prepare(self) -> None:
        """Load in the background what a search by meaning needs. Returns at once."""
        with self._state:
            self._used = time.monotonic()
            if self.loaded(*SEARCH) or self.broken(*SEARCH) or not self.searches or self._preparing is not None and self._preparing.is_alive():
                return
            self._preparing = threading.Thread(target=self._prepare, name="models", daemon=True)
            self._preparing.start()

    def _prepare(self) -> None:
        def load(*keys: str) -> None:
            for key in keys:
                with contextlib.suppress(Exception), self.use(key):  # the reason is kept in _errors, for the page
                    pass

        beside = threading.Thread(target=load, args=("text",), daemon=True)  # it needs another library than the other two
        beside.start()
        load("look", "english")
        beside.join()

    # ------------------------------------------------ letting go

    def _watch(self) -> None:
        with self._state:
            if self._watching is None or not self._watching.is_alive():
                self._watching = threading.Thread(target=self._let_go, name="idle models", daemon=True)
                self._watching.start()

    def _let_go(self) -> None:
        while True:
            time.sleep(min(15, IDLE / 4))
            with self._state:
                if not self._loaded:
                    self._watching = None
                    return
                if any(self._users.values()) or self._loading or time.monotonic() - self._used < IDLE:
                    continue
                self._loaded.clear()
            from . import ai

            ai._models.pop(self.look, None)
            gc.collect()
            with contextlib.suppress(OSError, AttributeError):  # the memory goes back to the system only when it is asked for; Linux
                ctypes.CDLL("libc.so.6").malloc_trim(0)

    def close(self) -> None:
        """At the end of the program: nobody borrows a model any more, and who has one gives it back. Before Python 3.14 a thread that
        is inside a library at the very end takes the program down with an error."""
        with self._state:
            self._closed = True
        end = time.monotonic() + ENDING
        while any(self._users.values()) and time.monotonic() < end:
            time.sleep(0.05)

    # ------------------------------------------------ a search comes first

    def searching(self) -> None:
        """Somebody types or searches."""
        self._searched = time.monotonic()

    def give_way(self, stopped: Callable[[], bool] = lambda: False) -> None:
        """Called by the work in the background before every step. Waits until nobody has searched for a while."""
        while time.monotonic() - self._searched < QUIET and not stopped():
            time.sleep(0.1)


def _fetch(file: File, folder: Path) -> None:
    from huggingface_hub import hf_hub_download

    with online():
        hf_hub_download(file.repo, file.name, revision=file.revision, cache_dir=folder)


def _fetch_look(name: str, folder: Path) -> None:
    from . import ai

    ai.get_model(name, folder)  # the library knows which files belong to it
    ai._models.pop(name, None)
