"""VMOS hints come from verified outcomes on matching screens, never a stored tap."""
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
import numpy as np

from drapo.quests import Quest
from .game_memory import finish_memory
from .models import Tenant
from .visual_memory import LIMIT, Memory, purge_expired


class MenuMemoryTests(TestCase):
    def setUp(self):
        self.t = Tenant.objects.create(name="A", signature=b"private-name", provider="vmos",
                                       handover={"vmos": {"installed_code": 42}})
        self.memory = Memory(self.t, {})
        self.goal = "Find 魔法祭 before it closes."
        self.screen = np.zeros((1200, 540, 3), np.uint8)
        self.screen[96:1176] = np.random.default_rng(6).integers(0, 255, (1080, 540, 3), dtype=np.uint8)
        self.modal = self.screen.copy()
        self.modal[420:780, 65:475] = 30

    def test_reuse_after_restart_is_scoped_and_needs_the_same_screen(self):
        with self.assertNumQueries(0):
            self.assertIsNone(self.memory.recommend(self.goal, self.screen))
            self.memory.learn(self.goal, self.screen, "category", "event_list")
            self.memory.learn(self.goal, self.modal, "notice", "menu")
        self.memory.flush()
        fresh = Memory(self.t, {})
        with self.assertNumQueries(0):
            self.assertIn("category -> event_list", fresh.hint_for(self.goal, self.screen))
            self.assertEqual(fresh.recommend(self.goal, self.screen), ("category", "event_list", None))
            self.assertIn("notice -> menu", fresh.hint_for(self.goal, self.modal))
            self.assertFalse(fresh.hint_for("another activity", self.screen))
            moved = self.screen.copy()
            moved[800:900, 70:275] = 220
            self.assertIsNone(fresh.recommend(self.goal, moved))
        self.assertEqual(fresh.counts["memory"], 2)
        for row in self.t.transitions.all():
            self.assertNotIn(self.goal, row.scope + row.cue)
            self.assertNotIn("private-name", row.scope + row.cue)
            self.assertLessEqual(len(row.vector), 1024)
        other = Tenant.objects.create(name="B", provider="vmos", signature=self.t.signature,
                                      handover=self.t.handover)
        self.assertFalse(Memory(other, {}).hint_for(self.goal, self.screen))
        self.t.signature = b"switched"
        self.assertFalse(Memory(self.t, {}).hint_for(self.goal, self.screen))

    def test_build_change_keeps_versions_separate_and_unknown_build_does_not_learn(self):
        for version in ("42", "43", ""):
            self.memory.set_version(version)
            self.assertFalse(self.memory.hint_for(self.goal, self.screen))
            self.memory.learn(self.goal, self.screen, "category", "event_list")
            self.memory.flush()
        self.assertFalse(self.memory.hint_for(self.goal, self.screen))
        self.assertCountEqual(self.t.transitions.values_list("game_version", flat=True), ["42", "43"])
        self.memory.set_version("42")
        self.assertTrue(self.memory.hint_for(self.goal, self.screen))

    def test_contradictions_disable_only_the_matching_source_and_do_not_renew_it(self):
        for image in (self.screen, self.modal):
            self.memory.learn(self.goal, image, "category", "event_list")
        self.memory.flush()
        original = timezone.now() - timedelta(days=3)
        self.t.transitions.update(verified=original)
        for count in (1, 2):
            fresh = Memory(self.t, {})
            fresh.contradict(self.goal, self.screen, "category", "event_list")
            fresh.contradict(self.goal, self.screen, "category", "event_list")
            fresh.flush()
            self.assertEqual(bool(fresh.hint_for(self.goal, self.screen)), count < 2)
        self.assertFalse(Memory(self.t, {}).hint_for(self.goal, self.screen))
        self.assertTrue(Memory(self.t, {}).hint_for(self.goal, self.modal))
        self.assertCountEqual(self.t.transitions.values_list("failure_count", "verified"),
                              [(0, original), (2, original)])
        self.assertEqual(purge_expired(), 1)
        self.assertEqual(self.t.transitions.get().failure_count, 0)
        self.assertTrue(Memory(self.t, {}).hint_for(self.goal, self.modal))

    def test_disagreeing_destinations_are_ignored_and_equivalent_actions_are_ranked(self):
        probe = (self.goal, self.screen)
        self.memory.learn(*probe, "back", "home")
        self.memory.learn(*probe, "home", "home")
        self.memory.flush()
        fresh = Memory(self.t, {})
        fresh.learn(*probe, "home", "home")
        self.assertEqual(fresh.recommend(*probe), ("home", "home", None))
        fresh.contradict(*probe, "home", "home")
        self.assertEqual(fresh.recommend(*probe), ("back", "home", None))
        fresh.learn(*probe, "back", "cards")
        self.assertFalse(fresh.hint_for(*probe))

    def test_new_verified_route_displaces_only_the_old_outcome_from_that_screen(self):
        self.memory.learn(self.goal, self.screen, "category", "event_list")
        self.memory.learn(self.goal, self.modal, "category", "event_list")
        self.memory.flush()
        for count in (1, 2):
            job = Memory(self.t, {})
            for _ in range(3):
                job.learn(self.goal, self.screen, "category", "difficulty")
            job.flush()
            fresh = Memory(self.t, {})
            with self.assertNumQueries(0):
                self.assertEqual(fresh.recommend(self.goal, self.screen),
                                 None if count == 1 else ("category", "difficulty", None))
                self.assertEqual(fresh.recommend(self.goal, self.modal), ("category", "event_list", None))
        self.assertEqual(purge_expired(), 1)
        self.assertEqual(self.t.transitions.get(successor="difficulty").success_count, 2)

    def test_new_tap_outcome_retires_an_obsolete_label_across_jobs(self):
        marker = "@" + "d" * 23
        self.memory.learn(self.goal, self.screen, "tap", "menu", landmark=marker)
        self.memory.flush()
        for expected in (None, ("tap", "home", None)):
            job = Memory(self.t, {})
            job.learn(self.goal, self.screen, "tap", "home")
            job.flush()
            self.assertEqual(Memory(self.t, {}).recommend(self.goal, self.screen, [marker]), expected)
        self.assertEqual(purge_expired(), 1)
        self.assertEqual(self.t.transitions.get().successor, "home")

    def test_repeated_evidence_counts_once_per_job_even_after_a_flush(self):
        # A sparse dialog can have uniform strips at both ends of the screen.
        sparse = np.zeros_like(self.screen)
        sparse[400:800] = self.modal[400:800]
        for n in (1, 2):
            memory = Memory(self.t, {})
            for _ in range(3):
                memory.learn(self.goal, sparse, "notice", "menu")
                memory.flush()
            self.assertEqual(memory.counts["verified"], 1)
            self.assertEqual(self.t.transitions.get().success_count, n)
            self.assertEqual(memory.recommend(self.goal, sparse), ("notice", "menu", None))

    def test_expiry_is_checked_inside_running_job_and_at_restart(self):
        until = timezone.now() + timedelta(seconds=5)
        self.memory.learn(self.goal, self.screen, "category", "event_list", expires_at=until)
        self.memory.flush()
        fresh = Memory(self.t, {})
        with patch("portal.visual_memory.timezone.now", return_value=until):
            self.assertFalse(fresh.hint_for(self.goal, self.screen))
            self.assertFalse(Memory(self.t, {}).hint_for(self.goal, self.screen))
            fresh.learn(self.goal, self.modal, "notice", "menu", expires_at=until)
            self.assertFalse(fresh.changes)
        self.assertEqual(purge_expired(until), 1)

    def test_target_quest_supplies_expiry_and_scope_independent_of_row_position(self):
        until = timezone.now() + timedelta(hours=1)
        event = Quest("festival", "魔法祭", "魔法祭", 1, 12, "初級", until)
        source = Memory(self.t, {}, event)
        source.learn(self.goal, self.screen, "entrance", "difficulty")
        source.flush()
        self.assertEqual(self.t.transitions.get().expires_at, until)
        moved = replace(event, row=2)
        self.assertTrue(Memory(self.t, {}, moved).hint_for(self.goal, self.screen))
        for other in (replace(event, difficulty="上級"), replace(event, until=until+timedelta(days=1))):
            self.assertFalse(Memory(self.t, {}, other).hint_for(self.goal, self.screen))

    def test_only_safe_labels_can_be_reused_and_retrieval_can_be_disabled(self):
        for action, target in [("unknown", "home"), ("notice", "unknown"), ("notice", "private-name"),
                               ("depart", "menu"), ("free text", "event_list")]:
            self.memory.learn(self.goal, self.screen, action, target)
        self.memory.learn(self.goal, np.zeros_like(self.screen), "category", "event_list")
        self.assertFalse(self.memory.changes)
        self.memory.learn(self.goal, self.screen, "category", "event_list")
        self.memory.record("home", "special", "event_list")
        self.memory.flush()
        fresh = Memory(self.t, {})
        self.assertTrue(fresh.game.hint("special"))
        with patch.dict("os.environ", DRAPO_MENU_MEMORY="off"):
            self.assertFalse(fresh.hint_for(self.goal, self.screen))
            self.assertFalse(fresh.game.hint("special"))

    def test_approved_partial_progress_is_batched_and_bounded(self):
        runner = SimpleNamespace(memory=self.memory, stop=Event(), activities=None)
        for i in range(LIMIT + 1):
            self.memory.learn(str(i), self.screen, "category", "event_list")
        self.assertFalse(self.t.transitions.exists())
        finish_memory(runner, "incomplete")
        self.assertEqual(self.t.transitions.count(), LIMIT)
        finish_memory(runner, "incomplete")
        self.assertFalse(self.t.transitions.exclude(success_count=1).exists())
