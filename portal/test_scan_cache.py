from django.contrib.auth.models import User
from django.test import TestCase, override_settings
import numpy as np

from .jev_menu import menu_image
from .models import Tenant
from .scan_cache import ScanCache, fingerprint
from .scan_stars import star_rows
from .views import _detail


@override_settings(CLOUD=True)
class CatalogueCache(TestCase):
    def setUp(self):
        self.a = Tenant.objects.create(name="A", provider="vmos")
        self.b = Tenant.objects.create(name="B", provider="vmos")
        self.report = dict(title="天", until=None, player="私", levels=[
            dict(name="初", stp=None, access="locked"), dict(name="神", stp=40, access="open")])
        self.cache = ScanCache(self.a, "12", {})

    def save(self):
        self.a.activities = dict(build="12", **self.cache.snapshot(complete=True))
        self.a.save()

    def test_scan_badges_ignore_other_resolutions_and_featureless_frames(self):
        self.assertEqual(star_rows(np.zeros((128, 128, 3), np.uint8)), [])
        self.assertEqual(star_rows(np.full((1200, 540, 3), 150, np.uint8)), [])

    def test_masked_hud_resolution_noise_and_small_label(self):
        image = np.full((1200, 540, 3), 128, np.uint8)
        expected = fingerprint(image)
        image[:140] = 210
        image[1100:] = 3
        image[142:1062:3] += 2
        self.assertEqual(expected, fingerprint(menu_image(image)))
        self.assertEqual(expected, fingerprint(image.repeat(2, axis=0).repeat(2, axis=1)))
        image[1075:1085, 320:322] = 255
        self.assertNotEqual(expected, fingerprint(image))

    def test_only_public_facts_and_completed_views_cross_accounts(self):
        self.cache.observe("list", self.report)
        self.cache.finish_screen("list")
        self.cache.finish_screen("home")
        self.save()
        pages = self.a.activities["scanCache"]["pages"]
        self.assertNotIn("私", str(pages))
        self.assertNotIn("locked", str(pages))
        pages["list"][0]["levels"][0].update(access="open", private=True)
        pages["broken"] = [self.report, None]
        self.a.save()
        peer = ScanCache(self.b, "12", {})
        self.assertTrue(peer.is_public("list"))
        self.assertIsNone(peer.lookup("other"))
        self.assertIsNone(peer.lookup("broken"))
        self.assertEqual(peer.lookup("home"), [])
        self.assertEqual(peer.lookup("list"), [dict(title="天", until=None, levels=[
            dict(name="初", stp=None, access="unknown"), dict(name="神", stp=40, access="unknown")])])
        self.assertEqual(ScanCache(self.a, "12", self.a.activities).lookup("list"), peer.lookup("list"))
        self.assertEqual(_detail(self.a, User())["activities"], {"build": "12"})

    def test_build_provider_and_enabled_scope(self):
        self.cache.finish_screen("home")
        self.save()
        for version in ("13", ""):
            self.assertIsNone(ScanCache(self.b, version, self.a.activities).lookup("home"))
        for provider, enabled in (("adb", True), ("vmos", False)):
            self.a.provider, self.a.enabled = provider, enabled
            self.a.save()
            self.assertIsNone(ScanCache(self.b, "12", {}).lookup("home"))

    def test_old_pages_with_conflicting_prices_require_a_fresh_read(self):
        for key, cost in (("conflict", 20), ("repeat", 40), ("unknown", None)):
            self.cache.observe(key, self.report)
            self.cache.observe(key, dict(self.report, levels=[dict(name="神", stp=cost)]))
            self.cache.finish_screen(key)
        self.save()
        for cache in (ScanCache(self.a, "12", self.a.activities), ScanCache(self.b, "12", {})):
            self.assertIsNone(cache.lookup("conflict"))
            self.assertTrue(cache.lookup("repeat"))
            self.assertTrue(cache.lookup("unknown"))

    def test_conflicting_star_suffixes_cannot_be_replayed_from_local_or_shared_pages(self):
        for key, cost in (("conflict", 110), ("repeat", 114)):
            self.cache.observe(key, dict(self.report, levels=[dict(name="月 金★2銀★8", stp=114)]))
            self.cache.observe(key, dict(self.report, levels=[dict(name="月 （金★2 銀★8）", stp=cost)]))
            self.cache.finish_screen(key)
        self.save()
        for cache in (ScanCache(self.a, "12", self.a.activities), ScanCache(self.b, "12", {})):
            self.assertIsNone(cache.lookup("conflict"))
            self.assertTrue(cache.lookup("repeat"))

    def test_resume_pending_and_retire_unseen_only_on_finish(self):
        self.cache.finish_screen("old")
        self.save()
        refresh = ScanCache(self.a, "12", self.a.activities)
        refresh.finish_screen("home")
        refresh.observe("one", self.report)
        prior = dict(build="12", **refresh.snapshot())
        resumed = ScanCache(self.a, "12", prior)
        self.assertEqual(resumed.lookup("old"), [])
        self.assertIsNone(resumed.lookup("one"))
        resumed.observe("one", dict(title="two", until="2000-01-01T00:00:00Z", levels=[]))
        resumed.finish_screen("one")
        pages = resumed.snapshot(complete=True)["scanCache"]["pages"]
        self.assertEqual(set(pages), {"home", "one"})
        self.assertEqual([r["title"] for r in pages["one"]], ["天", "two"])
