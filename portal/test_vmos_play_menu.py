"""Exercise the streamed VMOS route with synthetic frames and no external services."""
import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase
from django.utils import timezone

from drapo.device import Frame, PACKAGE
from drapo.quests import CATALOGUE, Quest
from drapo.registration import active_period
from drapo.semantic import Journey, Router
from drapo.stream import process
from drapo.vision import Board
from .menus import UnsafeMenu
from .test_cloud import label
from .test_event_scan import banner, detail
from .test_vmos_navigation import decision
from .vmos_route import NavigationIncomplete, V08Route


class PlayMenus(SimpleTestCase):
    def setUp(self):
        self.jev = self.enterContext(patch("portal.jev_menu.read_menu"))
        self.ocr = self.enterContext(patch("portal.vmos_play_menu.recognize", return_value=[]))
        self.memory = Mock()
        self.identity = Mock(raw=b"role")
        self.identity.owns.return_value = True
        self.verify = Mock()
        self.log = Mock()
        self.frame = Frame(np.zeros((1200, 540, 3), np.uint8), PACKAGE, 1080, 2400, 7)
        self.rows = list(banner("魔法祭"))
        end = active_period(self.rows[1]["text"], timezone.now())
        self.select(Quest("scan-test", "魔法祭", "魔法祭", 0, 24, "初級", end))

    def select(self, quest):
        self.route = V08Route(self.memory, self.identity, quest)
        self.route.screen_log = self.log
        self.runs = Journey(1, steps=quest.steps)

    def probe(self, choice, target=None, *, victory=False):
        self.jev.return_value = decision(choice, target)
        self.route.probe(self.frame, self.runs, victory, self.verify, lambda: False)
        return self.route.match(self.frame)

    def test_jev_is_the_only_proposal_and_new_pixels_veto_it(self):
        self.assertIsNone(self.route.match(self.frame))
        page = self.probe("special", (256, 956))
        self.assertEqual(page, ("special", dict(op="tap", x=512, y=1912)))
        self.verify.assert_called_once()
        self.assertIn("event_list", self.jev.call_args.kwargs["options"])
        self.assertNotIn("depart", self.jev.call_args.kwargs["options"])
        for _ in range(8):
            self.assertEqual(self.route.match(self.frame), page)
        self.frame.image[940:965, 220:290] = 255
        self.assertIsNone(self.route.match(self.frame))
        self.jev.assert_called_once()
        self.ocr.assert_not_called()
        self.memory.inspect.assert_not_called()
        self.memory.classify_menu.assert_not_called()

    def test_foreign_role_app_and_cancelled_or_battle_never_ask(self):
        self.identity.owns.return_value = False
        self.assertIsNone(self.probe("special", (250, 966)))
        self.identity.owns.return_value = True
        self.route.probe(replace(self.frame, package="other"), self.runs, False, self.verify, lambda: False)
        self.route.probe(self.frame, self.runs, False, self.verify, lambda: True)
        self.runs.in_battle = True
        self.assertIsNone(self.probe("results", (270, 1129)))
        self.jev.assert_not_called()
        self.verify.assert_not_called()

    def test_wait_stop_wrong_control_and_unpermitted_departure_never_propose_input(self):
        self.assertIsNone(self.probe("wait"))
        self.assertIsNone(self.probe("special", (100, 963)))
        self.assertIsNone(self.probe("depart", (410, 668)))
        with self.assertRaises(UnsafeMenu):
            self.probe("stop")
        self.assertIsNone(self.route.candidate)
        self.ocr.assert_not_called()

    def test_event_banner_and_detail_require_the_selected_event(self):
        with patch("portal.vmos_visit.banner_rows", return_value=self.rows):
            self.assertIsNone(self.probe("event_list", (270, 482)))
            self.assertEqual(self.probe("event_list", (270, 674))[0], "event_list")
            self.select(replace(self.route.quest, jp="別の祭"))
            self.assertIsNone(self.probe("event_list", (270, 674)))
        page = detail("別の祭")
        self.frame.image = page.image
        self.ocr.return_value = page.rows
        with patch("portal.vmos_visit.detail_rows", return_value=[]):
            self.assertEqual(self.probe("collab", (270, 360))[0], "collab")
            page.rows[0]["text"] = "新別の祭"
            self.assertIsNone(self.probe("collab", (270, 360)))

    def test_event_confirmation_needs_correct_tier_and_ok(self):
        self.runs.commit(("difficulty", {}))
        self.ocr.return_value = [label("魔法祭【上級】", 155, 151), label("キャンセル", 82, 646),
                                 label("デッキ", 222, 646), label("OK", 384, 646, 48)]
        self.assertIsNone(self.probe("depart", (410, 656)))
        self.ocr.return_value[0]["text"] = "魔法祭【初級】"
        self.assertIsNone(self.probe("depart", (260, 656)))
        # OCR places OK at (408, 656). The verified Jev target drives the tap.
        self.assertEqual(self.probe("depart", (417, 663)), ("depart", dict(op="tap", x=834, y=1326)))

    def test_only_funded_unchanged_stage_qualifies(self):
        self.select(CATALOGUE["grass"])
        self.ocr.return_value = [label("冒険をはじマローン!", 274, 265), label("STP最大9消費全3戦", 305, 316)]
        page = self.probe("stage", (322, 276))
        self.assertTrue(self.route.cost_ok(page, self.frame, (9, 38)))
        self.assertFalse(self.route.cost_ok(page, self.frame, (8, 38)))
        self.frame.image[321:340, 368:382] = 180
        self.assertFalse(self.route.cost_ok(page, self.frame, (9, 38)))

    async def get(self, number, timeout):
        await asyncio.sleep(.001)
        self.now += .25
        self.number += 1
        return self.number, self.frame.image, self.now

    async def run_stream(self, *, limit=1, reader=None):
        self.now, self.number, self.dropped = 10., 0, 0
        self.events = []
        args = SimpleNamespace(
            execute=True, launch=False, runs=1, idle=35, seconds=25, limit=limit, team="mixed",
            screen_log=self.log, identity=self.identity, visual_route=self.route, calibrated=self.route,
            router=Router(), report=lambda **event: self.events.append(event))
        self.phone = Mock(path="/offline")
        self.phone.call.return_value = {"data": {"foreground": True}}
        self.phone.cmd.return_value = b"mInputShown=false"
        self.phone.act.side_effect = lambda action, *, frame: {"seq": frame.seq+1}
        reader = reader or SimpleNamespace(detail={}, read=lambda _: None)
        clock = SimpleNamespace(monotonic=lambda: self.now)
        with (patch("drapo.stream.as_frame", side_effect=lambda image, w, h, seq: Frame(image, PACKAGE, w, h, seq)),
              patch("drapo.semantic.Journey", return_value=self.runs), patch("drapo.stream.time", clock),
              patch("drapo.vision.Reader", return_value=reader)):
            return await process(self.phone, self, self.frame, args, Event())

    async def test_real_stream_waits_then_acknowledges_one_fresh_input(self):
        self.jev.side_effect = [decision("wait"), decision("special", (260, 965))]
        with patch("portal.vmos_unknown.consult") as consult:
            await self.run_stream()
        self.assertEqual(self.jev.call_count, 2)
        consult.assert_not_called()
        self.assertEqual(self.phone.act.call_count, 1)
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=520, y=1930))
        self.assertEqual(self.route.last_action, "special")
        self.phone.observe.assert_not_called()

    async def test_unknown_asks_gemini_once_without_passive_jev_or_input(self):
        self.jev.return_value = decision("unknown")
        with patch("portal.vmos_unknown.consult", return_value="wait") as consult:
            with self.assertRaises(NavigationIncomplete):
                await self.run_stream()
        self.assertEqual(self.jev.call_count, 2)
        consult.assert_called_once()
        self.assertEqual(consult.call_args.kwargs, {"phase": "menu", "after_jev": True})
        self.phone.act.assert_not_called()

    async def test_foreground_keyboard_check_precedes_jev(self):
        with patch("portal.vmos_unknown.keyboard_hidden", return_value=False), self.assertRaises(RuntimeError):
            await self.run_stream()
        self.jev.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_conflicting_target_never_uses_advice_to_tap(self):
        self.jev.return_value = decision("special", (90, 965))
        with patch("portal.vmos_unknown.consult", return_value="unknown") as consult:
            with self.assertRaises(NavigationIncomplete):
                await self.run_stream()
        self.jev.assert_called_once()
        consult.assert_called_once()
        self.phone.act.assert_not_called()

    async def test_missed_clear_needs_confirmed_card_jev_and_fresh_rewards_then_return(self):
        self.select(CATALOGUE["grass"])
        self.runs.commit(("stage", {}))
        self.runs.commit(("depart", {}))
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        reader = Mock(detail={})

        def read(_):
            reader.detail["marker"] = .92 if not self.phone.act.called else 0
            return hand if not self.phone.act.called else None

        reader.read.side_effect = read
        reader.played.return_value = True
        self.jev.side_effect = [decision("results", (270, 1129)), decision("teammates", (269, 1120)),
                                decision("dungeon", (90, 966))]
        with patch("portal.vmos_route.grass_rewards", return_value=True) as rewards:
            completed = await self.run_stream(limit=8, reader=reader)
        self.assertEqual(completed, 1)
        self.assertGreaterEqual(rewards.call_count, 2)
        self.assertEqual(set(self.jev.call_args_list[0].kwargs["options"]), {"results"})
        self.assertEqual(self.jev.call_count, 3)
        self.assertEqual(self.phone.act.call_count, 3)
        self.assertEqual(self.phone.act.call_args_list[0].args[0]["op"], "swipe")
        self.assertIn("rewards", [event.get("evidence") for event in self.events])
