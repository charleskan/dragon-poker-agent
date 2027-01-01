from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from drapo import jev, vision_agent
from drapo.quests import CATALOGUE, Quest
from .experiment import start_memory
from .game_memory import stage_key
from .models import Knowledge, StageKnowledge, Tenant
from .targets import digest
from .visual_memory import Memory
from .vmos_scan import Exploration, scan_family


class MemoryStartTests(TestCase):
    def setUp(self):
        self.tenant, self.peer = [Tenant.objects.create(name=name, provider="vmos",
                                    handover={"vmos": {"installed_code": 101}}) for name in ("one", "two")]
        self.quest = CATALOGUE["grass"]

    def runner(self, action="events", **kw):
        memory = Memory(self.tenant, {}, quest=self.quest, **kw)
        return SimpleNamespace(tenant=self.tenant, current={}, track_memory=True, memory=memory, action=action,
                               quests={self.quest.key: self.quest})

    def start(self, **kw):
        runner = self.runner(**kw)
        start_memory(runner)
        return runner.current["memory_start"]

    def test_only_clean_test_starts_with_matching_game_version(self):
        runner = self.runner()
        runner.track_memory = False
        with self.assertNumQueries(0):
            start_memory(runner)
        self.assertEqual(runner.current, {})
        runner.track_memory = True
        runner.memory.set_version("")
        start_memory(runner)
        self.assertEqual(runner.current, {})
        runner.memory.set_version("101")
        runner.memory.record("home", "dungeon", "everyone")
        start_memory(runner)
        self.assertEqual(runner.current, {})
        runner = self.runner()
        with patch("portal.experiment.VisualTransition.active", side_effect=DatabaseError):
            start_memory(runner)
        self.assertEqual(runner.current, {})
        start_memory(runner)
        first = runner.current["memory_start"]
        with self.assertNumQueries(0):
            start_memory(runner)
        self.assertIs(first, runner.current["memory_start"])

    def test_active_scope_hash_includes_foreign_examples_and_unselected_stage_costs(self):
        options = dict(action="run", goals=("home:scan",))
        initial = self.start(**options)
        self.assertEqual(initial, self.start(**options))
        self.assertEqual((initial["game_version"], initial["jev"], initial["vision"]),
                         ("101", jev.MODEL, vision_agent.MODEL))
        self.assertEqual(set(initial), {"game_version", "jev", "vision", "hints", "available", "loaded"})
        self.peer.transitions.create(scope="private", cue="deck", action="tap", successor="cards",
                                     game_version="101", vector=b"not readable")
        self.assertEqual(initial, self.start(**options))
        shared = self.peer.transitions.create(scope="g:shared", cue="home", action="tap", successor="cards",
                                              game_version="101", vector=b"one")
        Knowledge.objects.create(transition=shared, example=digest("legacy"))
        seen = self.start(**options)
        self.assertNotEqual(initial["available"], seen["available"])
        self.assertEqual(initial["loaded"], seen["loaded"])
        StageKnowledge.objects.create(game_version="101", stage="unselected", stp=8)
        self.assertNotEqual(seen["available"], self.start(**options)["available"])
        self.assertNotIn("legacy", json.dumps(seen))

    def test_changed_loaded_transition_or_stage_is_not_certified(self):
        row = self.tenant.transitions.create(scope="own", cue="home", action="tap", successor="cards",
                                             game_version="101", vector=b"one")
        runner = self.runner()
        self.tenant.transitions.filter(pk=row.pk).update(vector=b"two")
        start_memory(runner)
        self.assertEqual(runner.current, {})
        runner = self.runner()
        StageKnowledge.objects.create(game_version="101", stage=stage_key(self.quest), stp=9)
        start_memory(runner)
        self.assertEqual(runner.current, {})

    def test_scan_reuses_pre_action_cache_and_only_marks_observed_families(self):
        end = timezone.now() + timedelta(days=1)
        prior = Quest("old", "old", "Tier", 0, difficulty="low", until=end)
        StageKnowledge.objects.create(game_version="101", stage=stage_key(prior), stp=8)
        row = self.peer.transitions.create(scope="g:known", cue="home", action="tap", successor="cards",
                                           game_version="101", vector=b"test")
        Knowledge.objects.create(transition=row, example=digest("Learned"))
        self.peer.activities = dict(build="101", scanCache=dict(pages={"first": [dict(title="Cached", levels=[])]}))
        self.peer.save()
        runner = self.runner()
        runner.quests["public"] = Quest("public", "Other", "Other", 0, difficulty="high", vmos_event=True)
        start_memory(runner)
        start = runner.current["memory_start"]
        self.assertEqual(start["seen"], [])
        self.assertRegex(start["scan_cache"], "^[a-f0-9]{64}$")
        self.peer.activities = {}
        self.peer.save()
        visit = SimpleNamespace(runner=runner, memory=runner.memory, prior_activities={})
        with self.assertNumQueries(0):
            scan = Exploration(visit)
            self.assertTrue(scan.cache.lookup("first"))
            for title in ("New", "Learned", "C a c h e d", "Learned", "Tier", "Other"):
                scan.baseline(title, end.isoformat(), ["low"])
        self.assertEqual(start["listed"], [scan_family("Other")])
        self.assertEqual(start["seen"], [scan_family(t) for t in ("Learned", "Cached", "Tier")])
        self.assertNotIn("Cached", json.dumps(start))
        self.assertNotEqual(start["scan_cache"], self.start()["scan_cache"])
