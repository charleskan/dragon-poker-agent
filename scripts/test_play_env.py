"""No live accounts. All reads and writes use isolated temporary directories."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import play_env


class LocalConfiguration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / ".env"
        self.items = ["test-only", "test@example.invalid", '  #= "$(no-shell)" \\ \u6e2c\u8a66  ']

    def write(self, data):
        self.path.write_text(data, encoding="utf-8")
        self.path.chmod(0o600)

    def test_save_once_with_special_characters(self):
        for template in (False, True):
            if template:
                self.write(play_env.EMPTY)
            with (
                patch("sys.stdin.isatty", return_value=True),
                patch("sys.stdout.isatty", return_value=True),
                patch("builtins.print") as output,
                patch("getpass.getpass", side_effect=[*self.items, self.items[-1]]) as get,
            ):
                play_env.configure(self.path)
                saved = self.path.stat()
                play_env.configure(self.path)
                self.assertEqual(saved.st_ino, self.path.stat().st_ino)
                self.assertEqual(saved.st_mode & 0o777, 0o600)
                self.assertEqual(get.call_count, 4)
                self.assertEqual(list(play_env.load(self.path).values()), self.items)
                for value in self.items:
                    self.assertNotIn(value, str(output.call_args_list))
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_untrusted_files_rejected(self):
        self.write(
            "CLOUSD_API_KEY=test-key\nGOOGLE_PLAY_EMAIL=user@example.invalid\nGOOGLE_PLAY_PASSWORD=p#$=a\n"
        )
        self.assertEqual(play_env.load(self.path)["GOOGLE_PLAY_PASSWORD"], "p#$=a")
        self.path.chmod(0o644)
        with self.assertRaises(play_env.ConfigurationError):
            play_env.load(self.path)
        self.path.chmod(0o600)
        link = self.path.with_name("link")
        link.symlink_to(self.path)
        with self.assertRaises(play_env.ConfigurationError):
            play_env.load(link)
        os.link(self.path, self.path.with_name("copy"))
        with self.assertRaises(play_env.ConfigurationError):
            play_env.load(self.path)

    def test_does_not_source_or_overwrite_files(self):
        self.write("CLOUSD_API_KEY='test-only'\nADDITIONAL=existing\n")
        before = self.path.read_bytes()
        with self.assertRaises(play_env.ConfigurationError):
            play_env.configure(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        with patch("os.system") as shell:
            self.write(
                "CLOUSD_API_KEY=a\nGOOGLE_PLAY_EMAIL=a@b.c\nGOOGLE_PLAY_PASSWORD=$(x)\nOTHER=ignored"
            )
            self.assertEqual(list(play_env.load(self.path).values()), ["a", "a@b.c", "$(x)"])
            shell.assert_not_called()
        self.write(
            "CLOUSD_API_KEY=a\nGOOGLE_PLAY_EMAIL=a@b.c\nGOOGLE_PLAY_PASSWORD=p\nGOOGLE_PLAY_PASSWORD=y"
        )
        with self.assertRaises(play_env.ConfigurationError):
            play_env.load(self.path)
