from unittest.mock import patch

import numpy as np
from django.test import TestCase, override_settings

from drapo.registration import Unrecognized
from drapo.window import FrameWindow
from .jobs import Runner
from .models import Tenant
from .screen_log import ScreenLog
from .tests import synthetic_identity
from .visual_memory import Memory, embedding, scope_for


@override_settings(CLOUD=True, LOCAL=False)
class RouteCounts(TestCase):
    def test_round_progress_survives_handoff_without_duplicate_battle_events(self):
        runner = Runner(Tenant.objects.create(name="progress", provider="vmos"), "run")
        runner.round_offset = 1

        def play(*_):
            runner.report(round_start=1)
            runner.report(entered_battle=True)
            runner.report(page="depart", started=1)
            runner.report(victory=1)
            runner.report(returned="menu", results=1)
            runner.report(round_start=2)
            self.assertEqual(runner.current["done"], 1)
            self.assertEqual(runner.current["phase"], "navigate")
            return "stopped", "已停止"

        with patch.object(runner, "live", side_effect=play):
            runner.work("run", "grass", 2, "off")
        self.assertEqual([row["text"] for row in runner.history[0]["events"] if row["text"].startswith("第 ")],
                         ["第 2 / 3 輪 · 正在選擇關卡", "第 2 / 3 輪 · 戰鬥中", "第 2 / 3 輪 · 已通關並完成結算",
                          "第 3 / 3 輪 · 正在選擇關卡"])

    def test_navigation_updates_real_cost_before_departure(self):
        runner = Runner(Tenant.objects.create(name="live", provider="vmos"), "run")
        runner.screen_log = log = ScreenLog(None, "")

        def play(*_):
            runner.report(round_start=1)
            log.usage["1"] = dict(calls=1, micro_usd=4000)
            log.counts["transfer_replays"] = 1
            runner.report(navigation="tap", sent=True)
            return "stopped", "已停止"

        with patch.object(runner, "live", side_effect=play):
            runner.work("run", "grass", 1, "off")
        rows = []
        while not runner.updates.empty():
            kind, detail, *_ = runner.updates.get_nowait()
            if kind == "progress" and detail.get("phase") == "navigate":
                rows.append(detail.get("usage", {}).get("1", {}))
        self.assertTrue(any(r.get("micro_usd") == 4000 and r.get("transfer_replays") == 1 for r in rows))

    def test_menu_veto_after_classification(self):
        self.check_veto("vision")

    def test_menu_veto_after_memory_hit(self):
        self.check_veto("memory")

    def check_veto(self, counter):
        tenant = Tenant.objects.create(name="demo", provider="vmos")
        runner = Runner(tenant, "events")
        identity = synthetic_identity()
        image = np.random.default_rng(42).integers(0, 255, (45, 130, 3), dtype=np.uint8)
        memory = Memory(tenant, runner.router.counts)
        if counter == "memory":
            key = (scope_for(identity, "events"), "collab", "difficulty", "difficulty")
            memory.confirmed[key] = embedding([image])

        def scan(*_):
            window = runner.router.window = FrameWindow.menu()
            for index, at in enumerate((1.0, 6.405)):
                window.push(image, at=at, received=at, number=index, sequence=index, cue="event_list")
                runner.router.decide("event_list")
            with self.assertRaises(Unrecognized):
                memory.inspect(identity, "events", "event_list", "collab", ("collab",), [image])
            runner.update("已停止核對")
            return "incomplete", "選單未通過核對"

        with patch.object(runner, "live", side_effect=scan), \
                patch("portal.visual_memory.classify", return_value="unknown") as classify:
            runner.work("run", "grass", 1, "off")
        self.assertEqual(classify.call_count, 1 if counter == "vision" else 0)
        updates = []
        while not runner.updates.empty():
            updates.append(runner.updates.get_nowait()[:2])
        before, progress, final = updates[-3:]
        self.assertEqual(before[1]["route"]["frames"], 2)
        self.assertEqual(before[1]["route"]["span"], 5405)
        self.assertNotIn(counter, before[1]["routes"])
        self.assertEqual((progress[0], final[0]), ("progress", "end"))
        for _, detail in (progress, final):
            self.assertEqual(detail["route"], before[1]["route"])
            self.assertEqual(detail["routes"][counter], 1)
        self.assertEqual(runner.history[0]["routes"][counter], 1)
