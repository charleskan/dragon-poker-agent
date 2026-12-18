"""Experience updates from local evidence, without a model or handset."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
import numpy as np

from drapo.quests import CATALOGUE
from .models import Tenant, VisualTransition
from .tests import synthetic_identity
from .visual_memory import Memory, purge_expired


class VisualExperienceTests(TestCase):
    def setUp(self):
        self.t = Tenant.objects.create(name="test", provider="vmos", handover={"vmos": {"version_code": 21}})
        self.identity = synthetic_identity()
        self.crops = [np.random.default_rng(21).integers(0, 255, (45, 110, 3), dtype=np.uint8)]
        self.classifier = self.enterContext(patch("portal.visual_memory.classify", return_value="home"))
        self.memory = Memory(self.t, {})

    def observe(self, cue, context="grass"):
        evidence = self.memory.inspect(self.identity, context, "home", "dungeon", ("everyone",), self.crops)
        self.memory.acknowledge(evidence)
        self.memory.observe(cue)

    def test_only_verified_success_renews_a_step_and_two_contradictions_force_reclassification(self):
        self.observe("everyone")
        self.memory.flush()
        verified = timezone.now() - timedelta(days=3)
        self.t.transitions.update(verified=verified)
        for expected in (1, 2):
            self.memory = Memory(self.t, {})
            self.observe("area")
            self.memory.flush()
            row = self.t.transitions.get()
            self.assertEqual((row.failure_count, row.consecutive_failures), (expected, expected))
            self.assertEqual(row.verified, verified)
        self.assertFalse(VisualTransition.active(self.t).exists())
        self.assertFalse(self.memory.confirmed)
        self.assertFalse(Memory(self.t, {}).confirmed)
        self.classifier.assert_called_once()
        self.observe("everyone")
        self.memory.flush()
        row = VisualTransition.active(self.t).get()
        self.assertEqual((row.success_count, row.failure_count, row.consecutive_failures), (2, 2, 0))
        self.assertGreater(row.verified, verified)
        self.assertEqual(self.classifier.call_count, 2)

    def test_transient_screen_timeout_or_mismatched_image_does_not_count_as_failure(self):
        self.observe("everyone")
        self.memory.flush()
        for cue in ("unknown", "timeout", "network_error", "home"):
            self.observe(cue)
        with patch("portal.visual_memory.monotonic", side_effect=[0, 61]):
            self.observe("area")
        self.crops[0] = np.zeros_like(self.crops[0])
        self.crops[0][:, ::2] = 255
        self.observe("area")
        self.memory.flush()
        row = self.t.transitions.get()
        self.assertEqual((row.success_count, row.failure_count, row.consecutive_failures), (1, 0, 0))

    def test_vmos_steps_coalesce_without_vectors_and_only_record_verified_relationships(self):
        self.memory.miss("unknown", "scroll")
        self.memory.record("home", "dungeon", "everyone")
        self.memory.miss("home", "dungeon")
        self.memory.record("home", "dungeon", "everyone")
        self.memory.flush()
        row = self.t.transitions.get()
        self.assertEqual((row.scope, bytes(row.vector)), ("vmos-menu", b""))
        self.assertEqual((row.success_count, row.failure_count, row.consecutive_failures), (2, 1, 0))
        self.memory.miss("home", "dungeon")
        self.memory.miss("home", "dungeon")
        self.memory.flush()
        self.assertFalse(VisualTransition.active(self.t).exists())

    def test_shared_lookup_only_returns_versioned_generic_steps_for_enabled_vmos_players(self):
        now = timezone.now()
        self.observe("everyone")
        self.memory.record("home", "dungeon", "everyone")
        self.memory.flush()
        other = Tenant.objects.create(name="other", provider="vmos")
        step = dict(cue="cards", action="deck", successor="deck", scope="vmos-menu", vector=b"")
        other.transitions.create(**step, game_version="21")
        other.transitions.create(**dict(step, cue="private", vector=b"local"), game_version="21")
        for tenant in (Tenant.objects.create(name="inactive", provider="vmos", enabled=False),
                       Tenant.objects.create(name="legacy", provider="clousd")):
            tenant.transitions.create(**step, game_version="21")
        self.assertFalse(VisualTransition.active(None).exists())
        self.assertFalse(VisualTransition.active(None, version="").exists())
        self.assertFalse(VisualTransition.active(None, version=" ").exists())
        self.assertFalse(VisualTransition.active(None, version="22").exists())
        shared = VisualTransition.active(None, now, version="21")
        self.assertCountEqual(shared.values_list("cue", flat=True), ["home", "cards"])
        self.assertEqual(VisualTransition.active(self.t).count(), 2)
        for stale in (dict(consecutive_failures=2), dict(expires_at=now), dict(verified=now - timedelta(days=30))):
            other.transitions.update(consecutive_failures=0, expires_at=None, verified=now)
            other.transitions.update(**stale)
            self.assertEqual(shared.get().tenant_id, self.t.pk)

    def test_version_switch_ignores_confirmed_and_session_only_matches_until_verified(self):
        self.observe("everyone")
        self.memory.flush()
        self.memory.set_version("22")
        self.assertFalse(self.memory.confirmed)
        self.assertFalse(VisualTransition.active(self.t, version="22").exists())
        self.observe("everyone")
        self.memory.flush()
        self.assertEqual(self.classifier.call_count, 2)
        self.assertEqual(self.t.transitions.get().game_version, "22")
        self.assertFalse(VisualTransition.active(self.t).exists())
        self.t.handover["vmos"]["installed_code"] = 22
        self.assertTrue(Memory(self.t, {}).confirmed)

    def test_stale_entries_stop_matching_at_30_days_and_are_purged_at_90(self):
        now = timezone.now()
        self.observe("everyone")
        self.memory.flush()
        self.t.transitions.update(verified=now - timedelta(days=30))
        self.assertFalse(VisualTransition.active(self.t, now).exists())
        self.assertFalse(Memory(self.t, {}).confirmed)
        self.assertEqual(purge_expired(now), 0)
        self.assertEqual(purge_expired(now + timedelta(days=60)), 1)

    def test_quest_deadline_only_expires_event_scoped_evidence(self):
        until = timezone.now() + timedelta(minutes=2)
        quest = replace(CATALOGUE["grass"], key="event", until=until)
        self.memory = Memory(self.t, {}, quest)
        self.observe("everyone", quest.key)
        self.observe("everyone", "inventory")
        self.memory.flush()
        self.assertEqual(VisualTransition.active(self.t).count(), 2)
        self.assertEqual(VisualTransition.active(self.t, until).count(), 1)
        self.assertEqual(purge_expired(until), 1)
        self.assertIsNone(self.t.transitions.get().expires_at)
        self.memory.quest = replace(quest, until=timezone.now())
        self.classifier.reset_mock()
        self.observe("everyone", quest.key)
        self.classifier.assert_called_once()
        self.memory.flush()
        self.assertEqual(self.t.transitions.count(), 1)
