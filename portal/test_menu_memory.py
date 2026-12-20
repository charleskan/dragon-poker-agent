"""Replay verified navigation across jobs, roles and versions without a live model."""
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone
import numpy as np

from drapo.jev import Decision
from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession
from .game_memory import finish_memory
from .models import Tenant
from .visual_memory import Memory, purge_expired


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

    def observe(self, session, memory, image, seq, phase="menu"):
        return session.read(image, goal=self.goal, options={}, phase=phase, seq=seq, at=seq,
                            memory=memory, rows=[], reader=Mock(return_value=Decision("stop", 1, 0, None)))

    def test_another_account_replays_two_icon_gestures_and_learns_the_actual_next_screen(self):
        other = Tenant.objects.create(name="B", signature=b"other", provider="vmos", handover=self.t.handover)
        gestures = [RecoveryDecision("tap", None, None, None, points=(500, 500)),
                    RecoveryDecision("swipe", None, None, None, points=(900, 500, 100, 500))]
        for tenant in (self.t, other):
            memory = Memory(tenant, {})
            session = MenuSession(clock=lambda: 6.)
            with (patch("drapo.vision_agent.recover", side_effect=gestures) as model,
                  self.assertNumQueries(0)):
                for seq, image, expected in zip((1, 3), (self.screen, self.modal), gestures):
                    self.observe(session, memory, image, seq)
                    step = session.review()
                    self.assertEqual(session.ground(step, image, seq=seq+1, at=seq+1, rows=[]), expected.gesture())
                    session.acknowledge(step)
                self.assertEqual(model.call_count, 2 if tenant == self.t else 0)
                self.assertFalse(memory.changes)
                session.observed("event_list")
            memory.flush()
            self.assertTrue(tenant.transitions.get(action="tap").successor.startswith("#"))
            self.assertEqual(tenant.transitions.get(action="swipe").successor, "event_list")
        other.handover = {"vmos": {"installed_code": 43}}
        self.assertFalse(Memory(other, {}).recommend("menu:" + self.goal, self.screen))

    def test_same_verified_gesture_with_different_intermediate_frames_stays_reusable(self):
        goal = "menu:" + self.goal
        for after in (b"frame A", b"frame B"):
            memory = Memory(self.t, {})
            memory.learn(goal, self.screen, "tap", "home", points=(500, 500), after=after)
            memory.flush()
        self.assertEqual(self.t.transitions.filter(failure_count=0).count(), 2)
        self.assertEqual(Memory(self.t, {}).recommend(goal, self.screen)[3], (500, 500))

    def test_login_and_equipment_never_cross_accounts_even_with_the_same_image(self):
        other = Tenant.objects.create(name="B", signature=self.t.signature, provider="vmos", handover=self.t.handover)
        for goal in ("login", "sync:" + self.goal):
            self.memory.learn(goal, self.screen, "tap", "home", points=(321, 456))
        self.memory.flush()
        own, foreign = Memory(self.t, {}), Memory(other, {})
        for goal in ("login", "sync:" + self.goal):
            self.assertEqual(own.recommend(goal, self.screen)[3], (321, 456))
            self.assertIsNone(foreign.recommend(goal, self.screen))

    def test_new_failed_gesture_is_recorded_but_never_replayed(self):
        session = MenuSession(clock=lambda: 5.)
        self.observe(session, self.memory, self.screen, 1)
        session.review_source = "model"
        session.acknowledge(RecoveryDecision("tap", None, None, None, points=(200, 500)))
        self.observe(session, self.memory, self.screen, 2)
        self.assertFalse(self.memory.changes)
        self.observe(session, self.memory, self.screen, 3)
        session.acknowledge(RecoveryDecision("tap", None, None, None, points=(600, 500)))
        self.memory.flush()
        row = self.t.transitions.get()
        self.assertEqual((row.successor, row.failure_count, row.success_count), ("no_progress", 1, 0))
        self.assertIsNone(Memory(self.t, {}).recommend("menu:" + self.goal, self.screen))

    def test_unchanged_replayed_tap_yields_to_agent_and_retires_after_two_jobs(self):
        goal = "menu:" + self.goal
        self.memory.learn(goal, self.screen, "tap", "home", points=(300, 400))
        self.memory.flush()
        for failure in (1, 2):
            memory = Memory(self.t, {})
            session = MenuSession(clock=lambda: 5.)
            self.observe(session, memory, self.screen, 1)
            self.assertEqual(memory.counts["replayed"], 0)
            session.acknowledge(session.review())
            self.assertEqual(memory.counts["replayed"], 1)
            self.observe(session, memory, self.screen, 2)
            self.observe(session, memory, self.screen, 3)
            self.assertFalse(memory.changes)
            replacement = RecoveryDecision("tap", None, None, None, points=(600, 400))
            with patch("drapo.vision_agent.recover", return_value=replacement) as model:
                session.acknowledge(session.review())
                model.assert_called_once()
            memory.flush()
            self.assertEqual(memory.counts["replay_success"], 0)
            self.assertEqual(self.t.transitions.get().failure_count, failure)
        self.assertIsNone(Memory(self.t, {}).recommend(goal, self.screen))

    def test_reuse_after_restart_is_scoped_and_needs_the_same_screen(self):
        with self.assertNumQueries(0):
            self.assertIsNone(self.memory.recommend(self.goal, self.screen))
            self.memory.learn(self.goal, self.screen, "category", "event_list")
            self.memory.learn(self.goal, self.modal, "notice", "menu")
        self.memory.flush()
        fresh = Memory(self.t, {})
        with self.assertNumQueries(0):
            self.assertIn("category -> event_list", fresh.hint_for(self.goal, self.screen))
            self.assertEqual(fresh.recommend(self.goal, self.screen)[:3], ("category", "event_list", None))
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

    def test_alternative_destinations_are_ranked_by_outcome(self):
        probe = (self.goal, self.screen)
        self.memory.learn(*probe, "back", "home")
        self.memory.learn(*probe, "home", "home")
        self.memory.flush()
        fresh = Memory(self.t, {})
        fresh.learn(*probe, "home", "home")
        self.assertEqual(fresh.recommend(*probe)[:3], ("home", "home", None))
        fresh.contradict(*probe, "home", "home")
        self.assertEqual(fresh.recommend(*probe)[:3], ("back", "home", None))
        fresh.learn(*probe, "back", "cards")
        self.assertEqual(fresh.recommend(*probe)[:2], ("back", "cards"))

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
                step = fresh.recommend(self.goal, self.screen)
                self.assertEqual(step and step[:3], ("category", "difficulty", None))
                self.assertEqual(fresh.recommend(self.goal, self.modal)[:3], ("category", "event_list", None))
        self.assertEqual(purge_expired(), 1)
        self.assertEqual(self.t.transitions.get(successor="difficulty").success_count, 2)

    def test_new_tap_outcome_retires_an_obsolete_label_across_jobs(self):
        marker = "@" + "d" * 23
        self.memory.learn(self.goal, self.screen, "tap", "menu", landmark=marker)
        self.memory.flush()
        for _ in range(2):
            job = Memory(self.t, {})
            job.learn(self.goal, self.screen, "tap", "home")
            job.flush()
            step = Memory(self.t, {}).recommend(self.goal, self.screen, [marker])
            self.assertEqual(step[:3], ("tap", "home", None))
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
            self.assertEqual(memory.recommend(self.goal, sparse)[:3], ("notice", "menu", None))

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

    def test_approved_partial_progress_is_batched_and_keeps_older_scopes(self):
        runner = SimpleNamespace(memory=self.memory, stop=Event(), activities=None)
        for i in range(129):
            self.memory.learn(str(i), self.screen, "category", "event_list")
        self.assertFalse(self.t.transitions.exists())
        finish_memory(runner, "incomplete")
        self.assertEqual(self.t.transitions.count(), 129)
        self.assertTrue(Memory(self.t, {}).recommend('0', self.screen))
        finish_memory(runner, "incomplete")
        self.assertFalse(self.t.transitions.exclude(success_count=1).exists())

    def test_partial_run_reuses_gesture_after_model_even_when_prompt_changes(self):
        other = Tenant.objects.create(name="B", signature=b"other", provider="vmos", handover=self.t.handover)
        quest = Quest("festival", "魔法祭", "魔法祭", 1, 12, "初級", timezone.now()+timedelta(days=1))
        memory = Memory(self.t, {}, quest)
        session = MenuSession(clock=lambda: 5.)

        def see(memory, image, seq, prompt, key="event_run"):
            session.read(image, goal=prompt, phase="event_run", memory_key=key, options={},
                         seq=seq, at=seq, rows=[], memory=memory, reader=None)

        see(memory, self.screen, 1, "first prompt")
        session.acknowledge(RecoveryDecision("tap", None, None, None, points=(300, 500)))
        see(memory, self.modal, 2, "first prompt")
        self.assertFalse(memory.changes)
        session.acknowledge(RecoveryDecision("tap", None, None, None, points=(800, 200)))
        session.observed("battle")
        memory.flush()
        self.assertTrue(self.t.transitions.filter(successor__startswith="#").exists())
        session.reset()
        session.review_source = "model"
        foreign = Memory(other, {}, quest)
        see(foreign, self.screen, 3, "changed prompt")
        with patch("drapo.vision_agent.recover") as model:
            self.assertEqual(session.review().points, (300, 500))
            model.assert_not_called()
        see(foreign, self.screen, 4, "personal", "loadout:1:2")
        self.assertIsNone(session.learned)
        memory.learn("loadout:1:2", self.screen, "tap", "battle", points=(123, 456))
        memory.flush()
        self.assertIsNone(Memory(other, {}, quest).recommend("loadout:1:2", self.screen))
        self.assertEqual(Memory(self.t, {}, quest).recommend("loadout:1:2", self.screen)[3], (123, 456))

    def test_stage_gesture_shared_but_loadout_stays_private(self):
        from .vmos_route import V08Route

        other = Tenant.objects.create(name="B", signature=b"other", provider="vmos", handover=self.t.handover)
        quest = Quest("festival", "魔法祭", "魔法祭", 1, 12, "初級", timezone.now()+timedelta(days=1))

        def route_for(tenant, deck, sp, target=quest):
            route = V08Route(Memory(tenant, {}, target), None, target)
            route.menu_session.clock = lambda: 6.
            route.loadout = dict(deckGroup=deck, spGroup=sp)
            return route

        def read(route, image, seq):
            frame = SimpleNamespace(image=image, number=seq, captured=seq)
            return route.request(frame, False, 30)()

        stage = RecoveryDecision("tap", None, None, None, points=(300, 500), shared=True)
        group = RecoveryDecision("tap", None, None, None, points=(800, 200))
        first = route_for(self.t, 3, 2)
        with patch("drapo.vision_agent.recover", side_effect=[stage, group]):
            for i, screen in enumerate((self.screen, self.modal), 1):
                first.menu_session.acknowledge(read(first, screen, i))
        first.menu_session.observed("battle")
        first.memory.flush()
        self.assertEqual(self.t.transitions.filter(scope__startswith="g:").count(), 1)

        with patch("drapo.vision_agent.recover", return_value=replace(group, choice="stop")) as model:
            for tenant, deck, sp in ((other, 3, 2), (other, 1, 4), (self.t, 3, 4)):
                new = route_for(tenant, deck, sp)
                self.assertEqual(read(new, self.screen, 1).points, stage.points)
                self.assertEqual(read(new, self.modal, 2).choice, "stop")
            self.assertEqual(read(route_for(self.t, 3, 2), self.modal, 1).points, group.points)
            harder = route_for(other, 3, 2, replace(quest, difficulty="上級"))
            self.assertEqual(read(harder, self.screen, 1).choice, "stop")
            self.assertEqual(model.call_count, 4)

    def test_results_reusable_after_source_event_expires(self):
        until = timezone.now() + timedelta(hours=1)
        quest = Quest("festival", "魔法祭", "魔法祭", 1, 12, "初級", until)
        source = Memory(self.t, {}, quest)
        source.learn("results:goal-v2", self.screen, "tap", "menu", points=(300, 500))
        source.flush()
        self.assertIsNone(self.t.transitions.get().expires_at)
        with patch("portal.visual_memory.timezone.now", return_value=until):
            fresh = Memory(self.t, {}, replace(quest, jp="別", until=None))
            self.assertEqual(fresh.recommend("results:goal-v2", self.screen)[3], (300, 500))
