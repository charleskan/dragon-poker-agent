"""Offline worker cycles with separate characters and real database merges."""
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, TransactionTestCase
from django.utils import timezone
import numpy as np

from drapo.jev import Decision
from drapo.quests import CATALOGUE
from . import dispatch
from .cloud_vision import connect, event_key, event_quests
from .game_memory import finish_memory, stage_key
from .menu_session import MenuSession
from .models import Dispatch, StageKnowledge, Tenant, VisualTransition
from .visual_memory import Memory
from .vmos_observer import observe_menu


def scan(*tiers):
    events = {event_key(item): item for item in tiers}
    return dict(events=events, keys=list(events))


class GameKnowledgeTests(TestCase):
    def setUp(self):
        self.first, self.other = [Tenant.objects.create(
            name=name, provider="vmos", handover={"vmos": {"version_code": 101}})
            for name in ("first", "other")]
        self.quest = CATALOGUE["grass"]
        self.tier = dict(jp="魔法祭", level="初級", row=1, cost=12,
                         until=(timezone.now()+timedelta(days=1)).isoformat())

    def job(self, tenant, quest=None, activities=None):
        runner = SimpleNamespace(tenant=tenant, router=SimpleNamespace(counts={}), activities=activities, stop=Event())
        args = SimpleNamespace(identity=None, quest_entry=quest or self.quest, screen_log=Mock())
        connect(runner, args, None)
        self.assertIs(args.visual_route.screen_log.game, runner.memory.game)
        return runner

    def test_jev_sees_only_relevant_shared_labels_and_never_a_private_feature(self):
        source = self.job(self.first)
        source.memory.record("home", "dungeon", "everyone")
        source.memory.record("home", "special", "event_list")
        source.memory.record("player_name", "dungeon", "stage")
        finish_memory(source, "success")
        self.first.transitions.create(scope="private", vector=b"private", game_version="101",
                                      cue="deck", action="dungeon", successor="cards")
        other = self.job(self.other)
        self.assertFalse(other.memory.confirmed)
        log = Mock(game=other.memory.game)
        image = np.zeros((1200, 540, 3), np.uint8)
        with self.assertNumQueries(0), patch.dict("os.environ", DRAPO_COMPONENT="worker"), \
                patch("portal.vmos_observer.JevClient") as client:
            observe_menu(None, image, elapsed_ms=0, last_action="dungeon", screen_log=log)
        prompt = client.return_value.observe.call_args.kwargs["instructions"]
        self.assertIn("home -> everyone", prompt)
        for unrelated in ("event_list", "player_name", "private", "deck"):
            self.assertNotIn(unrelated, prompt)
        other.memory.record("home", "dungeon", "stage")
        finish_memory(other, "success")
        self.assertFalse(self.job(self.first).memory.game.hint("dungeon"))

    def test_exploration_sends_shared_labels_only_to_gemini_without_other_players_screen(self):
        image = np.random.default_rng(7).integers(0, 256, (1200, 540, 3), dtype=np.uint8)
        a = self.job(self.first)
        a.memory.record("home", "special", "event_list")
        a.memory.learn("events:Scan", image, "notice", "cards")
        finish_memory(a, "success")
        b = self.job(self.other)
        self.assertFalse(b.memory.confirmed)
        session = MenuSession(clock=lambda: 3.)
        jev = Mock(return_value=Decision("unknown", 0, 0, None))
        with self.assertNumQueries(0), patch("drapo.vision_agent.recover",
                                              return_value=Decision("wait", 1, 0, None)) as gemini:
            for n in (1, 2):
                session.read(image, seq=n, at=n, memory=b.memory, phase="events", goal="Scan",
                             options={}, rows=[], last_action="special", reader=jev)
            session.review()
        jev.assert_not_called()
        gemini.assert_called_once()
        self.assertEqual(gemini.call_args.kwargs["hint"], "home -> event_list")
        b.memory.learn("events:Scan", image, "back", "home")
        self.assertIn("back -> home", b.memory.hint_for("events:Scan", image, "special"))

    def test_changed_cost_needs_independent_confirmation_not_duplicate_rows(self):
        activity = scan(self.tier)
        original, = event_quests(activity)
        finish_memory(self.job(self.first, activities=activity), "success")
        new_tier = dict(self.tier, row=2, cost=24)
        changed, = event_quests(scan(new_tier))
        self.assertNotEqual(original.key, changed.key)
        self.assertEqual(stage_key(original), stage_key(changed))
        runner = self.job(self.other, changed)
        with self.assertNumQueries(0):
            self.assertFalse(runner.memory.game.confirm(changed))
        finish_memory(runner, "incomplete")
        row = StageKnowledge.objects.get()
        self.assertEqual((row.stp, row.pending_stp), (12, 24))
        runner = self.job(self.first, changed)
        self.assertTrue(runner.memory.game.confirm(changed))
        finish_memory(runner, "success")
        row.refresh_from_db()
        self.assertEqual((row.stp, row.pending_stp, row.expires_at), (24, None, changed.until))
        self.assertFalse(self.job(self.other, original).memory.game.confirm(original))

    def test_ocr_disputes_do_not_publish_prices_and_matching_reread_clears_conflict(self):
        self.assertTrue((runner := self.job(self.first)).memory.game.confirm(self.quest))
        finish_memory(runner, "success")
        for _ in range(2):
            runner = self.job(self.other)
            runner.memory.game.dispute(self.quest, 12)
            finish_memory(runner, "incomplete")
            row = StageKnowledge.objects.get()
            self.assertEqual((row.stp, row.pending_stp), (9, 12))
        runner = self.job(self.first)
        self.assertTrue(runner.memory.game.confirm(self.quest))
        finish_memory(runner, "success")
        self.assertIsNone(StageKnowledge.objects.get().pending_stp)

    def test_scan_rechecks_by_stage_and_drops_expired_and_ambiguous_observations(self):
        expired = dict(self.tier, until=(timezone.now()-timedelta(days=1)).isoformat())
        bad = scan(self.tier, dict(self.tier, cost=24), expired)
        finish_memory(self.job(self.first, activities=bad), "success")
        self.assertFalse(StageKnowledge.objects.exists())
        finish_memory(self.job(self.first, activities=scan(self.tier)), "success")
        edited = scan(dict(self.tier, cost=24), dict(self.tier, cost=24, row=0))
        scan_job = self.job(self.other, activities=edited)
        finish_memory(scan_job, "success")
        finish_memory(scan_job, "success")
        row = StageKnowledge.objects.get()
        self.assertEqual((row.stp, row.pending_stp), (12, 24))
        finish_memory(self.job(self.first, activities=edited), "success")
        row.refresh_from_db()
        self.assertEqual((row.stp, row.pending_stp), (24, None))

    def test_build_change_and_unknown_build_do_not_reuse_public_facts(self):
        runner = self.job(self.first)
        runner.memory.record("home", "dungeon", "everyone")
        runner.memory.game.confirm(self.quest)
        finish_memory(runner, "success")
        self.other.handover["vmos"]["installed_code"] = 102
        new = replace(self.quest, stp=17)
        other = self.job(self.other, new)
        self.assertFalse(other.memory.game.hint("dungeon"))
        self.assertTrue(other.memory.game.confirm(new))
        finish_memory(other, "success")
        self.other.handover = {}
        other = self.job(self.other, new)
        self.assertFalse(other.memory.game.hint("dungeon"))
        other.memory.game.confirm(new)
        finish_memory(other, "success")
        self.assertCountEqual(StageKnowledge.objects.values_list("game_version", "stp"), [("101", 9), ("102", 17)])

    def test_no_save_on_stop_or_error_and_no_partial_scan(self):
        for result in ("stopped", "error", "success", "incomplete"):
            runner = self.job(self.first, activities=scan(self.tier))
            runner.memory.record("home", "dungeon", "everyone")
            if result == "success":
                runner.stop.set()
            finish_memory(runner, result)
            self.assertFalse(StageKnowledge.objects.exists())
            self.assertEqual(self.first.transitions.count(), int(result == "incomplete"))

    @patch("portal.game_memory.ready", return_value=False)
    def test_pre_migration_job_keeps_learning_in_session_only(self, _ready):
        with self.assertNumQueries(0):
            memory = Memory(self.first, {}, self.quest)
            memory.record("home", "dungeon", "everyone")
            memory.flush()
        self.assertTrue(memory.confirmed)
        self.assertFalse(self.first.transitions.exists())


class WorkerCleanupTests(TransactionTestCase):
    def test_idle_worker_purges_expired_and_old_rows_at_start(self):
        t = Tenant.objects.create(name="old", provider="vmos")
        t.transitions.create(scope="vmos-menu", cue="home", action="special", successor="event_list", vector=b"")
        now = timezone.now()
        t.transitions.update(verified=now-timedelta(days=90))
        t.transitions.create(scope="vmos-menu", cue="home", action="cards", successor="deck",
                             vector=b"", consecutive_failures=2)
        for key, expiry in (("old", None), ("event", now), ("recent", None)):
            StageKnowledge.objects.create(stage=key, game_version="101", stp=12, expires_at=expiry)
        StageKnowledge.objects.filter(stage="old").update(updated=now-timedelta(days=90))
        Dispatch.objects.update_or_create(pk=1, defaults={"execution": "starting"})
        dispatch.serve("offline", Event(), pause=0)
        self.assertFalse(VisualTransition.objects.exists())
        self.assertEqual(StageKnowledge.objects.get().stage, "recent")
