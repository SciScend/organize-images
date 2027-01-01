"""`gallery --install` and `--uninstall`, always with a temporary home."""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from gallery import __main__ as program
from gallery import db, desktop, lang


class DesktopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "моят дом"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "DISPLAY": "", "WAYLAND_DISPLAY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.share = self.home / ".local" / "share"
        self.launcher = self.share / "organize-images" / "gallery"
        self.command = self.home / ".local" / "bin" / "gallery"
        self.data = self.home / "данни 'x'"

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = program.main([*args, "--data", str(self.data)])
        return code, out.getvalue()

    def files(self):
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

    def launch(self, *args):
        return subprocess.run([str(self.command), *args], capture_output=True, text=True, timeout=60, cwd="/")

    def test_install_twice_and_uninstall(self):
        self.assertEqual(self.run_main("--install")[0], 0)
        first = self.files()
        self.assertEqual(self.run_main("--install")[0], 0)
        self.assertEqual(self.files(), first)

        entry = self.share / "applications" / "organize-images.desktop"
        text = entry.read_text("utf-8")
        self.assertIn(f'Exec="{self.launcher}"\n', text)
        self.assertIn("StartupWMClass=organize-images\n", text)
        if shutil.which("desktop-file-validate"):
            r = subprocess.run(["desktop-file-validate", str(entry)], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout + r.stderr), (0, ""))
        icons = self.share / "icons" / "hicolor"
        for s in (16, 48, 256):
            with Image.open(icons / f"{s}x{s}" / "apps" / "organize-images.png") as im:
                self.assertEqual(im.size, (s, s))
        self.assertTrue((icons / "scalable" / "apps" / "organize-images.svg").is_file())

        self.assertEqual(os.readlink(self.command), str(self.launcher))
        script = self.launcher.read_text("utf-8")
        self.assertIn(f"ROOT={program.ROOT}\n", script)
        self.assertIn(os.path.abspath(sys.executable), script)

        self.assertEqual(self.run_main("--uninstall")[0], 0)
        self.assertEqual(self.files(), {})
        self.assertFalse(os.path.lexists(self.command))
        self.assertEqual(self.run_main("--uninstall")[0], 0)

    def test_the_command_starts_the_program_from_this_folder(self):
        self.run_main("--install")
        r = self.launch("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.data), " ".join(r.stdout.split()).replace("- ", "-"))

    def test_a_foreign_gallery_command_is_left_alone(self):
        self.command.parent.mkdir(parents=True)
        self.command.write_text("#!/bin/sh\necho другa програма\n")
        before = self.command.read_bytes()
        code, out = self.run_main("--install")
        self.assertEqual(code, 0)
        self.assertIn("остава непроменен", out)
        self.assertTrue(self.launcher.is_file())  # the menu entry works without the command
        self.run_main("--uninstall")
        self.assertEqual(self.files(), {".local/bin/gallery": before})

    def test_a_missing_program_folder_is_explained(self):
        self.run_main("--install")
        text = self.launcher.read_text("utf-8")
        self.launcher.write_text(text.replace(f"ROOT={program.ROOT}\n", "ROOT=/няма/такава\n"), "utf-8")
        r = self.launch()
        self.assertEqual(r.returncode, 1)
        self.assertIn("Папката на програмата липсва: /няма/такава", r.stderr)
        log = self.home / ".local" / "state" / "organize-images" / "gallery.log"
        self.assertIn("Папката на програмата липсва", log.read_text("utf-8"))

    def test_in_english(self):
        self.run_main("--install")
        self.data.mkdir()
        conn = db.connect(self.data / "gallery.db")
        self.addCleanup(conn.close)
        entry = self.share / "applications" / "organize-images.desktop"
        self.assertIn("Name=Галерия\n", entry.read_text("utf-8"))
        db.set_settings(conn, {"language": "en"})
        lang.write_file(self.data, "en")  # as the server does
        self.launcher.write_text(self.launcher.read_text("utf-8").replace(f"ROOT={program.ROOT}\n", "ROOT=/no/such\n"), "utf-8")
        r = self.launch()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, "The folder of the program is missing: /no/such. If it is on another disk, connect it. "
                                   "If you moved it, run there again: uv run gallery --install\n")
        self.run_main("--install")
        text = entry.read_text("utf-8")
        self.assertIn("Name=Gallery\nGenericName=Photos and tags\nComment=Browse, tag and search photos\n", text)
        self.assertIn("StartupWMClass=organize-images\n", text)

    def test_an_installed_copy_of_the_package_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(desktop.install(self.home, self.data), 1)
        self.assertIn("копие", err.getvalue())
        self.assertEqual(self.files(), {})

    def test_exec_quoting(self):
        self.assertEqual(desktop._exec_quote(Path("/a b/50%/$x")), '"/a b/50%%/\\\\$x"')


if __name__ == "__main__":
    unittest.main()
