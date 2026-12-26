"""Temp files with account cookies never outlive their process (or the next one removes them)."""

import os
import tempfile
import unittest
from unittest import mock

from noteblock import sources

COOKIE = ".youtube.com\tTRUE\t/\tTRUE\t2000000000\tSID\tsecret"


class CookieFileTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        for patch in (
            mock.patch.object(sources.tempfile, "tempdir", self.root),
            mock.patch.object(sources, "_cookie_text", lambda: COOKIE),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        sources._cookie_file.cache_clear()
        self.addCleanup(sources._cookie_file.cache_clear)

    def make(self, name, directory=False):
        path = os.path.join(self.root, name)
        if directory:
            os.mkdir(path)
        else:
            open(path, "w").close()
        return path

    def test_one_shared_file_removed_at_exit(self):
        path = sources._cookie_file()
        self.assertEqual(sources._cookie_file(), path)
        private = self.make(sources.temp_prefix() + "work", directory=True)
        other = self.make("tmpabc.txt")
        self.assertEqual(len(os.listdir(self.root)), 3)
        sources.remove_temp_files()
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(private))
        self.assertEqual(os.listdir(self.root), [os.path.basename(other)])
        self.assertTrue(os.path.exists(sources._cookie_file()))  # written again when needed

    def test_only_files_of_dead_processes_are_swept(self):
        dead = self.make("noteblock-yt-111-a.txt")
        alive = self.make("noteblock-yt-222-b.txt")
        mine = self.make(sources.temp_prefix() + "c.txt")
        with mock.patch.object(sources, "_process_alive", lambda pid: pid == 222):
            sources.remove_temp_files(stale_only=True)
        self.assertFalse(os.path.exists(dead))
        self.assertTrue(os.path.exists(alive))
        self.assertTrue(os.path.exists(mine))

    def test_a_failed_write_leaves_nothing(self):
        with (
            mock.patch("builtins.open", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            sources._cookie_file()
        self.assertEqual(os.listdir(self.root), [])


if __name__ == "__main__":
    unittest.main()
