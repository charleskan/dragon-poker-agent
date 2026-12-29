from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TransactionTestCase

from drapo.quests import CATALOGUE
from drapo.stream import SessionGuard
from .cloud_vision import connect
from .game_memory import finish_memory
from .models import Job, Tenant, VisualTransition
from .screen_log import ScreenLog
from .test_vmos_play_menu import OfflineStream, gain_tap, tool
from .targets import binding, digest
from .visual_memory import Memory
from .vmos_route import V08Route


class RoundSync(TransactionTestCase):
    quest = CATALOGUE["grass"]
    groups = {"deckGroup": 2, "spGroup": 4}
    shared = V08Route.shared_key
    vector = bytes(range(256)) * 4

    def worker(self, name):
        tenant = Tenant.objects.create(name=name, provider="vmos", owner=self.owner,
                                       handover={"vmos": {"installed_code": 101}})
        job = Job.objects.create(tenant=tenant, actor=self.owner, action="run", result="running", execution=name)
        args = SimpleNamespace(identity=None, quest_entry=self.quest, loadout=self.groups,
                               screen_log=ScreenLog(job.pk, job.execution))
        runner = SimpleNamespace(tenant=tenant, router=SimpleNamespace(counts={}), action="run",
                                 stop=Event(), activities=None)
        connect(runner, args, None)
        runner.route = args.visual_route
        return runner

    def setUp(self):
        self.owner = User.objects.create(username="operator")
        self.a, self.b = self.worker("first"), self.worker("second")

    def learn(self, memory, goal):
        return memory.learn(goal, self.vector, "tap", "battle", points=(300, 400))

    def test_publish_once_and_consume_next_round(self):
        a, b = self.a, self.b
        shared = self.learn(a.memory, self.shared)
        private = self.learn(a.memory, "loadout:2:4:goal-v2")
        other = self.learn(a.memory, "loadout:2:3:goal-v2")
        login = self.learn(a.memory, "login")
        results = self.learn(a.memory, V08Route.results_key)
        self.assertTrue(a.route.checkpoint(a.stop))
        self.assertEqual(set(a.memory.confirmed), {shared, private, login, results})
        self.assertNotIn(other, a.memory.confirmed)
        self.assertFalse(b.memory.confirmed)
        self.assertTrue(b.route.checkpoint(b.stop))
        self.assertEqual(set(b.memory.confirmed), {shared, results})
        with self.assertNumQueries(0):
            self.assertEqual(b.memory.recommend(self.shared, self.vector)[3], (300, 400))
        finish_memory(a, "success")
        self.assertEqual(list(a.tenant.transitions.values_list("success_count", flat=True)), [1] * 5)
        self.learn(a.memory, self.shared)
        finish_memory(a, "success")
        self.assertEqual(a.tenant.transitions.get(scope=shared[0]).success_count, 2)

    def test_only_changed_rows_reloaded_and_retired_rows_dropped(self):
        a, b = self.a, self.b.memory
        scope = a.memory._scopes(self.shared)[0]
        rows = VisualTransition.objects.bulk_create([
            VisualTransition(tenant=a.tenant, scope=scope, cue=str(i), action="tap", successor="battle",
                             game_version="101", vector=self.vector) for i in range(140)])
        b.refresh()
        before = b.cache.copy()
        self.assertEqual(len(before), 140)
        with self.assertNumQueries(1):
            b.refresh()
        rows[0].delete()
        rows[1].game_version = "102"
        rows[1].save()
        VisualTransition.objects.filter(pk=rows[2].pk).update(consecutive_failures=VisualTransition.MAX_FAILURES)
        VisualTransition.objects.filter(pk=rows[3].pk).update(failure_count=1)
        b.refresh()
        self.assertEqual(len(b.confirmed), 137)
        self.assertIsNot(b.cache[rows[3].pk], before[rows[3].pk])
        self.assertIs(b.cache[rows[4].pk], before[rows[4].pk])
        Tenant.objects.filter(pk=a.tenant.pk).update(enabled=False)
        b.refresh()
        self.assertFalse(b.cache)
        self.assertFalse(b.borrowed)

    def test_only_general_matching_targets_cross_stages(self):
        destination = replace(self.quest, jp="target", vmos_event=True)

        def teach(event, tier):
            quest = replace(destination, jp=event, difficulty=tier)
            memory = Memory(self.a.tenant, {}, quest)
            memory.learn(self.shared, self.vector, "tap", "battle", points=(300, 400),
                         edge=dict(subject="menu", relation="open", object="list",
                                   target="$difficulty", template=b"target"))
            memory.flush()

        b = Memory(self.b.tenant, {}, destination, goals=V08Route.goals(self.groups))
        teach("festival", self.quest.difficulty)
        teach("festival", "another")
        b.refresh()
        self.assertFalse(b.general)
        self.assertFalse(b.cache)
        teach("rewards", "another")
        b.refresh()
        self.assertEqual(len(b.general), 1)
        self.assertEqual(len(b.cache), 1)
        self.b.memory.refresh()
        self.assertFalse(self.b.memory.general)
        for event, expected in (("new", {"festival", "new"}), ("third", {"new", "third"})):
            teach(event, self.quest.difficulty)
            b.refresh()
            self.assertEqual(len(b.cache), 2)
            self.assertEqual({edge["example"] for edge in b.edges.values()}, {digest(e) for e in expected})
            self.assertEqual({edge["bound"] for edge in b.edges.values()}, {binding("$difficulty", self.quest)})

    def test_stale_cancelled_or_revoked_worker_cannot_publish(self):
        a = self.a
        self.learn(a.memory, self.shared)
        job = Job.objects.filter(tenant=a.tenant)
        for change in (dict(execution="new"), dict(execution="first", stop="stop"),
                       dict(stop="", active=False), dict(active=True, actor=None)):
            job.update(**change)
            self.assertFalse(a.route.checkpoint(a.stop))
        job.update(actor=self.owner)
        a.stop.set()
        self.assertFalse(a.route.checkpoint(a.stop))
        self.assertFalse(a.tenant.transitions.exists())


class StreamBoundary(OfflineStream, SimpleTestCase):
    async def test_lost_execution_stops_before_round_start(self):
        stop = Event()
        guard = SessionGuard(stop, 60)
        self.memory.checkpoint.return_value = False
        actions = [tool("finish"), gain_tap(), tool("victory")]
        with (patch.object(guard, "is_set", stop.is_set),
              patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="confirmed"),
              patch("drapo.vision_agent.recover", side_effect=actions)):
            self.assertEqual(await self.run_stream(runs=2, stop=guard, act=self.advance), 1)
        self.assertTrue(stop.is_set())
        self.memory.checkpoint.assert_called_once()
        self.assertEqual([e["round_start"] for e in self.events if "round_start" in e], [1])
