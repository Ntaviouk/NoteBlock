"""Tests for station logos: parsing, filtering rules, the old disk cache and the panel state."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from noteblock import radio as radio_mod
from noteblock.radio import RadioBrowser, Station, logo_ok, logo_url
from noteblock.radio_ui import RadioPanel

ROW = {"stationuuid": "u1", "name": "Jazz", "url_resolved": "http://s.example/live"}


class ParseTests(unittest.TestCase):
    def test_with_favicon(self):
        st = Station.from_json({**ROW, "favicon": " https://x.example/l.png "})
        self.assertEqual(st.favicon, "https://x.example/l.png")

    def test_without_favicon(self):
        self.assertEqual(Station.from_json(ROW).favicon, "")

    def test_rules(self):
        for bad in (None, "", "  ", "null", "None", "data:image/png;base64,AAA", "ftp://x/l.png",
                    "//x/l.png", "https://x/a b.png", "https://x/" + "a" * 2000):  # fmt: skip
            self.assertEqual(logo_url(bad), "", bad)
        self.assertEqual(logo_url("http://x.example/l.png"), "http://x.example/l.png")
        self.assertEqual(logo_url("HTTPS://x.example/l.png"), "HTTPS://x.example/l.png")
        self.assertEqual(len(logo_url("https://x/" + "a" * 1980)), 1990)


class CacheTests(unittest.TestCase):
    def test_pool_without_field(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            old = {"uuid": "u1", "name": "Jazz", "url": "http://s/x", "tags": ["a"]}
            path.write_text(json.dumps({"saved": 0, "stations": [old]}), encoding="utf-8")
            pool = RadioBrowser(None, cache_file=path)._load_pool()
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0].favicon, "")

    def test_pool_roundtrip_keeps_favicon(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            browser = RadioBrowser(None, cache_file=path)
            browser._save_pool([Station("u1", "Jazz", "http://s/x", favicon="https://x/l.png")])
            self.assertEqual(RadioBrowser(None, cache_file=path)._load_pool()[0].favicon,
                             "https://x/l.png")  # fmt: skip


class PanelThumbnailTests(unittest.TestCase):
    def setUp(self):
        radio_mod._logo_verdicts.clear()
        self.addCleanup(radio_mod._logo_verdicts.clear)

    def _state(self, station):
        fake = SimpleNamespace(
            session=SimpleNamespace(
                running=True, current=station, hist_label="1/1", elapsed=5.0, offline=False
            ),
            active=True,
            player=SimpleNamespace(is_paused=lambda: False),
            _snapshot=None,
            _frozen=0.0,
            _marker=None,
            _stable=lambda v: v,
            _shown=lambda pos, running: pos,
        )
        return RadioPanel.state(fake)

    def test_thumbnail_only_after_validation(self):
        st = Station("u1", "Jazz", "http://s/x", favicon="https://x/l.png")
        self.assertIsNone(self._state(st).thumbnail)
        radio_mod._logo_verdicts["https://x/l.png"] = True
        self.assertTrue(logo_ok(st.favicon))
        self.assertEqual(self._state(st).thumbnail, "https://x/l.png")

    def test_broken_or_missing_logo(self):
        st = Station("u1", "Jazz", "http://s/x", favicon="https://x/l.png")
        radio_mod._logo_verdicts["https://x/l.png"] = False
        self.assertIsNone(self._state(st).thumbnail)
        self.assertIsNone(self._state(Station("u2", "B", "http://s/y")).thumbnail)


if __name__ == "__main__":
    unittest.main()
