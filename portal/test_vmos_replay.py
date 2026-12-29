import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import TestCase

from drapo.vision import Board
from .game_memory import finish_memory
from .models import Tenant
from .settlement import RETURN_MENU
from .test_vmos_play_menu import OfflineStream, tool
from .visual_memory import Memory


class StreamReplay(OfflineStream, TestCase):
    async def get(self, number, timeout):
        self.frame.image = self.screens[self.phone.act.call_count]
        return await super().get(number, timeout)

    def play_job(self, tenant):
        quest = self.route.quest
        self.memory = Memory(tenant, {}, quest)
        self.select(quest)
        runner = SimpleNamespace(memory=self.memory, stop=Event(), activities=None)
        calls = []
        reader = Mock(detail={})
        reader.played.return_value = True
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)

        def read(_):
            playing = self.phone.act.call_count == 2 and calls[-1:] == ["wait"]
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        answers = {
            "event_run": {0: tool("tap", 200, 300), 1: tool("tap", 700, 800), 2: tool("finish")},
            "results": {2: tool("wait"), 3: replace(tool("tap", 500, 750), target_box=(400, 700, 600, 800),
                                                     win_box=(200, 250, 800, 350)), 4: tool("victory")},
        }

        def decide(history, *, phase, **kwargs):
            step = answers[phase][self.phone.act.call_count]
            calls.append(step.choice)
            return step

        reader.read.side_effect = read
        with (patch("drapo.vision_agent.recover", side_effect=decide),
              patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="confirmed")):
            self.assertEqual(asyncio.run(self.run_stream(reader=reader, limit=8, stop=runner.stop)), 1)
        finish_memory(runner, "success")
        actions = [call.args[0] for call in self.phone.act.call_args_list]
        self.assertEqual([a["op"] for a in actions], ["tap", "tap", "swipe", "tap"])
        return calls, actions

    def test_second_job_replays_entry_and_results_across_finish(self):
        tenant = Tenant.objects.create(name="A", provider="vmos", signature=b"role",
                                       handover={"vmos": {"installed_code": 42}})
        lobby, departure, battle, rewards = np.random.default_rng(6).integers(
            0, 256, (4, 1200, 540, 3), dtype=np.uint8)
        self.screens = [lobby, departure, battle, rewards, lobby]
        first, inputs = self.play_job(tenant)
        self.assertEqual(first, ["tap", "tap", "finish", "wait", "tap", "victory"])
        self.assertEqual(self.memory.counts.get("replayed", 0), 0)
        private = self.memory._scopes(RETURN_MENU)[1]
        first_rows = tenant.transitions.filter(success_count=1)
        self.assertEqual(first_rows.exclude(scope=private).count(), 4)
        self.assertEqual(first_rows.filter(scope=private, action="finish", successor="menu").count(), 1)
        self.assertEqual(self.memory.counts["win_menu_learned"], 1)

        second, replay = self.play_job(tenant)
        self.assertEqual(second, ["finish", "wait"])
        self.assertEqual(self.memory.counts["win_menu_replayed"], 1)
        self.assertEqual(replay, inputs)
        self.assertEqual(self.memory.counts["memory"], 3)
        self.assertEqual(self.memory.counts["replayed"], 3)
        self.assertEqual(self.memory.counts["replay_success"], 3)
        self.assertEqual(tenant.transitions.filter(success_count=2, failure_count=0).count(), 3)
