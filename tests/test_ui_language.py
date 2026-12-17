#!/usr/bin/env python3
"""dede-ui-language: Kodi's interface language follows the console's choice."""
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-ui-language"
loader = importlib.machinery.SourceFileLoader("dede_ui_language", str(TOOL))
spec = importlib.util.spec_from_loader(loader.name, loader)
language = importlib.util.module_from_spec(spec)
loader.exec_module(language)


class UiLanguageTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.settings = self.dir / "guisettings.xml"
        self.settings.write_text('<settings version="2">\n  <setting id="lookandfeel.skin">skin.dede-tv</setting>\n'
                                 '  <setting id="locale.language" default="true">resource.language.en_gb</setting>\n'
                                 '</settings>\n')

    def value(self):
        root = ET.parse(self.settings).getroot()
        node = [s for s in root.iter("setting") if s.get("id") == "locale.language"]
        self.assertEqual(len(node), 1)
        return node[0].text, node[0].get("default")

    def test_default_is_german(self):
        self.assertEqual(language.configured(self.dir / "missing.conf"), "de")
        self.assertTrue(language.apply("de", self.settings))
        self.assertEqual(self.value(), ("resource.language.de_de", None))
        self.assertFalse(language.apply("de", self.settings), "unchanged settings are not rewritten")

    def test_dede_sounds_replace_kodi_sounds(self):
        self.settings.write_text('<settings version="2">\n  <setting id="locale.language">resource.language.de_de</setting>\n'
                                 '  <setting id="lookandfeel.soundskin" default="true">resource.uisounds.kodi</setting>\n'
                                 '</settings>\n')
        self.assertTrue(language.apply("de", self.settings))
        root = ET.parse(self.settings).getroot()
        sounds = [s for s in root.iter("setting") if s.get("id") == "lookandfeel.soundskin"]
        self.assertEqual([(s.text, s.get("default")) for s in sounds], [("resource.uisounds.dede", None)])
        mode = [s.text for s in root.iter("setting") if s.get("id") == "audiooutput.guisoundmode"]
        self.assertEqual(mode, ["2"])
        self.assertFalse(language.apply("de", self.settings))

    def test_config_values(self):
        conf = self.dir / "ui.conf"
        for text, expected in (("LANGUAGE=tr\n", "tr"), ("# x\nLANGUAGE=en\n", "en"),
                               ("LANGUAGE=fr\n", "de"), ("LANGUAGE=../../x\n", "de")):
            conf.write_text(text)
            self.assertEqual(language.configured(conf), expected)

    def test_missing_setting_is_added_and_others_kept(self):
        self.settings.write_text('<settings version="2"><setting id="lookandfeel.skin">skin.dede-tv</setting></settings>')
        self.assertTrue(language.apply("tr", self.settings))
        self.assertEqual(self.value(), ("resource.language.tr_tr", None))
        self.assertIn("skin.dede-tv", self.settings.read_text())

    def test_kodi_time_zone_follows_the_console(self):
        # An old profile kept UTC as its own value: Kodi would set TZ=UTC.
        self.settings.write_text('<settings version="2">\n'
                                 '  <setting id="locale.timezonecountry">Ghana</setting>\n'
                                 '  <setting id="locale.timezone">UTC</setting>\n</settings>\n')
        info = self.dir / "zoneinfo"
        (info / "Europe").mkdir(parents=True)
        (info / "Europe/Berlin").write_bytes(b"TZif2...")
        (info / "UTC").write_bytes(b"TZif2...")
        (info / "zone.tab").write_text("# c\tcoords\tTZ\nDE\t+5230+01322\tEurope/Berlin\n"
                                       "GH\t+0533-00013\tAfrica/Accra\n")
        (info / "iso3166.tab").write_text("# code\tname\nDE\tGermany\nGH\tGhana\n")
        zone_file = self.dir / "timezone"
        zone_file.write_text("Europe/Berlin\n")
        zone = language.local_zone(zone_file, info)
        self.assertEqual((zone, language.country_of(zone, info)), ("Europe/Berlin", "Germany"))
        self.assertTrue(language.apply("de", self.settings, zone, "Germany"))
        root = ET.parse(self.settings).getroot()
        got = {s.get("id"): (s.text, s.get("default")) for s in root.iter("setting")}
        self.assertEqual(got["locale.timezone"], ("Europe/Berlin", None))
        self.assertEqual(got["locale.timezonecountry"], ("Germany", None))
        self.assertFalse(language.apply("de", self.settings, zone, "Germany"))
        # Back to UTC: no country for it, the stale one goes.
        self.assertTrue(language.apply("de", self.settings, "UTC", None))
        got = {s.get("id"): s.text for s in ET.parse(self.settings).getroot().iter("setting")}
        self.assertEqual(got["locale.timezone"], "UTC")
        self.assertNotIn("locale.timezonecountry", got)
        # Bad or unknown zones change nothing.
        for text in ("../etc/passwd", "Europe/Nowhere", "", "europe/berlin"):
            zone_file.write_text(text)
            self.assertIsNone(language.local_zone(zone_file, info), text)
        self.assertIsNone(language.local_zone(self.dir / "missing", info))

    def test_symlinked_or_missing_settings_are_left_alone(self):
        target = self.dir / "elsewhere.xml"
        target.write_text(self.settings.read_text())
        link = self.dir / "link.xml"
        link.symlink_to(target)
        self.assertFalse(language.apply("tr", link))
        self.assertNotIn("tr_tr", target.read_text())
        self.assertFalse(language.apply("tr", self.dir / "none.xml"))


if __name__ == "__main__":
    unittest.main()
