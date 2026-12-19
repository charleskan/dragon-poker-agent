"""Exercise the streamed VMOS route with synthetic frames and no external services."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase
from django.utils import timezone

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision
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
        self.frame.seq += 1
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
        self.ocr.assert_called_once()  # One local preflight, shared with validation.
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
        self.ocr.return_value = [label("竜石を購入", 200, 320)]
        with self.assertRaises(UnsafeMenu):
            self.probe("stop")
        self.assertIsNone(self.route.candidate)
        self.memory.acknowledge.assert_called_once_with(None)
        self.memory.learn.assert_not_called()

    def test_event_banner_and_detail_require_the_selected_event(self):
        with patch("portal.vmos_visit.banner_rows", return_value=self.rows):
            self.assertIsNone(self.probe("event_list", (270, 482)))
            self.assertEqual(self.probe("event_list", (270, 674))[0], "event_list")
            self.select(replace(self.route.quest, jp="別の祭"))
            self.assertIsNone(self.probe("event_list", (270, 674)))
        with patch("portal.vmos_visit.banner_rows", return_value=list(banner("別の祭"))):
            self.route.acknowledge(self.probe("event_list", (270, 674)))
        page = detail("別の祭")
        self.frame.image = page.image
        self.ocr.return_value = page.rows
        with patch("portal.vmos_visit.detail_rows", return_value=[]):
            self.assertEqual(self.probe("collab", (270, 360))[0], "collab")
            page.rows[0]["text"] = "新別の祭"
            self.assertIsNone(self.probe("collab", (270, 360)))

    def test_resume_on_dated_detail_carries_period_only_after_entrance_ack(self):
        page = detail("魔法祭")
        self.frame.image = page.image
        self.ocr.return_value = [*page.rows, self.rows[1]]
        with patch("portal.vmos_visit.detail_rows", return_value=[]):
            with patch("portal.vmos_play_menu.navigation_enabled", return_value=False):
                self.assertIsNone(self.probe("collab", (270, 360)))
                self.assertNotIn("scroll", self.jev.call_args.kwargs["options"])
            entrance = self.probe("collab", (270, 360))
        self.assertEqual(entrance[0], "collab")
        self.assertFalse(self.route.selected_event)
        self.route.acknowledge(entrance)
        self.assertTrue(self.route.selected_event)

    def test_relocated_control_and_normal_stage_are_verified_by_current_labels(self):
        self.ocr.return_value = [label("スペシャル", 328, 731)]
        self.assertIsNone(self.probe("special", (256, 956)))
        self.assertEqual(self.probe("special", (355, 748)), ("special", dict(op="tap", x=710, y=1496)))
        self.ocr.return_value.append(label("スペシャル", 108, 255))
        self.assertIsNone(self.probe("special", (355, 748)))
        self.select(CATALOGUE["grass"])
        self.ocr.return_value = [label("冒険をはじマローン!", 120, 637), label("STP最大9消費全3戦", 144, 688)]
        self.assertIsNone(self.probe("stage", (322, 276)))
        self.assertEqual(self.probe("stage", (154, 646)), ("stage", dict(op="tap", x=308, y=1292)))

    def test_direct_tier_needs_a_verified_date_and_locks_the_relocated_cost(self):
        heading = label("魔法祭【初級】", 174, 535, 209)
        self.ocr.return_value = [heading]
        self.frame.image[582:602, 177:381, 2] = 230
        ocr = self.enterContext(patch("portal.vmos_tiers.single_line"))
        self.assertIsNone(self.probe("difficulty", (276, 548)))
        ocr.assert_not_called()

        self.ocr.return_value = self.rows
        banner_page = self.probe("event_list", (270, 674))
        self.assertEqual(banner_page[0], "event_list")
        self.route.acknowledge(banner_page)
        self.runs.commit(banner_page)
        self.ocr.return_value = [heading]
        ocr.side_effect = [("STP最大24消費全3戦", .95), ("24", .99)]
        page = self.probe("difficulty", (276, 548))
        self.assertEqual(page, ("difficulty", dict(op="tap", x=552, y=1096)))
        self.assertTrue(self.route.cost_ok(page, self.frame, (24, 80)))
        self.frame.image[586:598, 261:277] = 255
        self.assertFalse(self.route.cost_ok(page, self.frame, (24, 80)))
        self.route.reset()
        self.assertIsNone(self.probe("difficulty", (276, 548)))

    def test_same_name_and_wrong_date_cannot_replace_the_selected_dungeon(self):
        self.select(replace(self.route.quest, until=self.route.quest.until + timedelta(days=1)))
        self.ocr.return_value = self.rows
        self.assertIsNone(self.probe("event_list", (270, 674)))
        self.ocr.return_value = [label("魔法祭【初級】", 274, 284), self.rows[1]]
        with patch("portal.vmos_tiers.read_tier") as price:
            self.assertIsNone(self.probe("difficulty", (335, 297)))
        price.assert_not_called()

    def test_current_dated_tier_can_resume_but_overlapping_rows_cannot_borrow_a_price(self):
        self.ocr.return_value = [self.rows[1], label("魔法祭【初級】", 274, 540)]
        self.frame.image[587:607, 277:481, 2] = 235
        reads = [("STP最大24消費全3戦", .95), ("24", .99)]
        with patch("portal.vmos_tiers.single_line", side_effect=reads * 2):
            self.assertEqual(self.probe("difficulty", (335, 554))[0], "difficulty")
            self.ocr.return_value.append(label("魔法祭【上級】", 274, 562))
            self.assertIsNone(self.probe("difficulty", (335, 554)))
        self.memory.game.dispute.assert_not_called()

    def test_scroll_is_navigation_only_and_requires_the_target_is_not_visible(self):
        scroll = Decision("scroll", .98, .99, Box(.22, .13, .78, .86, .98))
        self.jev.return_value = scroll

        def propose(rows):
            self.ocr.return_value = rows
            self.frame.seq += 1
            return self.route.probe(self.frame, self.runs, False, self.verify, lambda: False)

        self.assertEqual(propose(list(banner("別の祭"))), scroll)
        self.assertEqual(propose(self.rows), "mismatch")
        self.route.selected_event = True
        self.assertEqual(propose([label("魔法祭【上級】", 244, 445)]), scroll)
        self.assertEqual(propose([label("魔法祭【初級】", 244, 445)]), "mismatch")
        self.assertFalse(self.runs.permit)
        self.assertIsNone(self.route.candidate)

    def test_event_confirmation_needs_correct_tier_and_ok(self):
        self.runs.commit(("difficulty", {}))
        self.ocr.return_value = [label("魔法祭【上級】", 155, 151), label("キャンセル", 82, 646),
                                 label("デッキ", 222, 646), label("OK", 384, 646, 48)]
        self.assertIsNone(self.probe("depart", (410, 656)))
        self.ocr.return_value[0]["text"] = "魔法祭【初級】"
        self.assertIsNone(self.probe("depart", (260, 656)))
        # OCR places OK at (408, 656). The verified Jev target drives the tap.
        self.assertEqual(self.probe("depart", (417, 663)), ("depart", dict(op="tap", x=834, y=1326)))
        self.ocr.return_value.append(label("竜石 × 1", 52, 84))
        self.ocr.return_value.append(label("STP最大24消費", 200, 475))
        self.assertEqual(self.probe("depart", (417, 663))[0], "depart")
        self.frame.image[476:493, 231:249] = 220
        self.assertIsNone(self.route.match(self.frame))
        self.ocr.return_value[-1]["text"] = "STP最大60消費"
        self.assertIsNone(self.probe("depart", (417, 663)))
        self.ocr.return_value[-1]["text"] = "STP最大24消費"
        self.ocr.return_value.append(label("竜石で回復", 239, 500))
        self.jev.reset_mock()
        with self.assertRaises(UnsafeMenu):
            self.probe("depart", (417, 663))
        self.jev.assert_called_once()
        self.assertIsNone(self.route.candidate)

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

    async def run_stream(self, *, limit=1, reader=None, act=None, stop=None, reopen=None):
        self.now, self.number, self.dropped = 10., 0, 0
        self.events = []
        args = SimpleNamespace(
            execute=True, launch=False, runs=1, idle=35, seconds=25, limit=limit, team="mixed",
            screen_log=self.log, identity=self.identity, visual_route=self.route, calibrated=self.route,
            router=Router(), report=lambda **event: self.events.append(event))
        self.phone = Mock(path="/offline")
        self.phone.call.return_value = {"data": {"foreground": True}}
        self.phone.cmd.return_value = b"mInputShown=false"
        def acknowledge(action, *, frame, before_input=None):
            if before_input:
                before_input()
            return {"seq": frame.seq+1}

        self.phone.act.side_effect = act or acknowledge
        reader = reader or SimpleNamespace(detail={}, read=lambda _: None)
        clock = SimpleNamespace(monotonic=lambda: self.now)
        self.route.menu_session.clock = clock.monotonic
        with (patch("drapo.stream.as_frame", side_effect=lambda image, w, h, seq: Frame(image, PACKAGE, w, h, seq)),
              patch("drapo.semantic.Journey", return_value=self.runs), patch("drapo.stream.time", clock),
              patch("portal.menu_session.recognize", self.ocr),
              patch("drapo.vision.Reader", return_value=reader)):
            return await process(self.phone, self, self.frame, args, stop or Event(), reopen=reopen)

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

    async def test_queued_jev_tap_cannot_outlive_the_confirmed_menu(self):
        self.jev.return_value = decision("special", (260, 965))

        def delayed(action, *, frame, before_input):
            self.now += 3
            before_input()
            self.fail("expired Jev proposal sent an input")

        with self.assertRaises(NavigationIncomplete):
            await self.run_stream(act=delayed)
        self.phone.act.assert_called_once()
        self.assertEqual(self.runs.next_step, 0)

    async def test_unknown_observes_new_frames_before_one_bounded_recovery(self):
        self.jev.return_value = decision("unknown")
        with patch("portal.vmos_unknown.recover", side_effect=[decision("wait"), decision("unknown")]) as recover:
            with self.assertRaises(NavigationIncomplete):
                await self.run_stream()
        self.jev.assert_called_once()
        first = self.jev.call_args.kwargs["history"][-1]
        latest, = recover.call_args_list[0].args[0]
        self.assertGreater(latest.seq, first.seq)
        self.assertGreater(latest.at, first.at)
        self.assertEqual(latest.duplicates, 1)
        self.assertLess(recover.call_args.kwargs["timeout"], 25)
        self.phone.act.assert_not_called()

    async def test_foreground_keyboard_check_precedes_jev(self):
        with patch("portal.vmos_unknown.keyboard_hidden", return_value=False), self.assertRaises(RuntimeError):
            await self.run_stream()
        self.jev.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_rejected_jev_location_yields_navigation_control_without_authorizing_departure(self):
        proposal = self.notice()
        self.jev.return_value = decision("special", (90, 965))
        with patch("drapo.vision_agent.recover", return_value=proposal) as agent:
            self.assertEqual(await self.run_stream(), 0)
        self.jev.assert_called_once()
        agent.assert_called_once()
        self.assertIn("Do not select a stage", agent.call_args.kwargs["goal"])
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=540, y=1424))
        self.assertFalse(self.runs.permit)

    def notice(self):
        from drapo.vision_agent import RecoveryDecision

        self.frame.image[300:710, 70:470] = 50
        self.frame.image[700:725:2, 246:294] = 210
        self.ocr.return_value = [label("お知らせ", 202, 300), label("閉じる", 246, 702, 48)]
        self.enterContext(patch("portal.vmos_unknown.recognize", self.ocr))
        self.jev.return_value = decision("unknown")
        return RecoveryDecision("tap", None, None, None, points=(500, 593))

    async def test_notice_uses_a_fresh_frame_and_resumes_the_original_run(self):
        proposal = self.notice()
        self.runs = Journey(1, require_home=True, steps=self.route.quest.steps)
        self.jev.side_effect = [decision("unknown"), decision("special", (260, 965))]

        def act(action, *, frame, before_input=None):
            before_input()
            if action["y"] == 1424:
                self.memory.learn.assert_not_called()
                self.assertFalse(self.runs.home_verified)
                self.frame.image[:] = 0
                self.ocr.return_value = []
            return {"seq": frame.seq + 1}

        with patch("drapo.vision_agent.recover", side_effect=[proposal, decision("finish")]) as provider:
            self.assertEqual(await self.run_stream(limit=2, act=act), 0)
        self.assertEqual([call.args[0] for call in self.phone.act.call_args_list],
                         [dict(op="tap", x=540, y=1424), dict(op="tap", x=520, y=1930)])
        fresh = self.phone.act.call_args_list[0].kwargs["frame"]
        self.assertGreater(fresh.number, provider.call_args_list[0].args[0][-1].seq)
        self.assertNotIn("options", provider.call_args.kwargs)
        self.assertTrue(self.runs.home_verified)
        self.assertIn("home lobby", provider.call_args.kwargs["goal"])
        self.assertEqual(self.jev.call_args.kwargs["last_action"], "tap")
        self.assertEqual(self.memory.learn.call_args.args[2:], ("tap", "home"))
        self.assertEqual((self.runs.started, self.runs.finished, self.runs.permit), (0, 0, False))

    async def test_legacy_category_is_never_a_valid_agent_tool(self):
        self.runs = Journey(1, require_home=True, steps=self.route.quest.steps)
        proposal = replace(self.notice(), choice="category")
        with (patch("drapo.vision_agent.recover", return_value=proposal) as provider,
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.assertNotIn("options", provider.call_args.kwargs)
        self.assertFalse(self.runs.home_verified)
        self.phone.act.assert_not_called()

    async def test_drag_prompt_cancels_a_slow_recovery_while_stream_keeps_reading(self):
        proposal = self.notice()
        started, resumed, concurrent = Event(), Event(), Event()
        reader = Mock(detail={})

        def recover(*args, **kwargs):
            started.set()
            if resumed.wait(2):
                concurrent.set()
            return proposal

        def read(_):
            if started.is_set():
                reader.detail["marker"] = .92
                resumed.set()

        reader.read.side_effect = read
        with patch("portal.vmos_unknown.recover", side_effect=recover) as model:
            await self.run_stream(reader=reader)
        self.assertTrue(concurrent.is_set())
        model.assert_called_once()
        self.phone.act.assert_not_called()
        self.memory.learn.assert_not_called()

    async def test_reconnect_invalidates_in_flight_menu_request(self):
        from drapo.stream import VideoLost

        proposal = self.notice()
        started, released = Event(), Event()
        original = self.get

        def recover(*args, **kwargs):
            started.set()
            released.wait(2)
            return proposal

        async def disconnect(*args, **kwargs):
            if started.is_set():
                self.get = original
                raise VideoLost()
            return await original(*args, **kwargs)

        async def reconnect():
            released.set()
            self.identity.owns.return_value = False
            return self

        self.get = disconnect
        with patch("portal.vmos_unknown.recover", side_effect=recover):
            await self.run_stream(reopen=reconnect)
        self.assertTrue(released.is_set())
        self.assertFalse(self.runs.home_verified)
        self.assertFalse(self.route.menu_session.frames)
        self.phone.act.assert_not_called()

    async def test_recognized_button_already_stale_on_return_is_never_used(self):
        proposal = self.notice()
        with (patch("portal.vmos_unknown.recover", return_value=proposal),
              patch("portal.menu_session.MENU_MAX_AGE", .25),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.assertIn("stale", [c.kwargs["reason"] for c in self.log.decision.call_args_list])
        self.phone.act.assert_not_called()

    async def test_a_dialog_visible_for_just_one_frame_invalidates_the_request(self):
        proposal = self.notice()
        original, changed = self.get, Event()

        def recover(*args, **kwargs):
            if changed.is_set():
                return decision("unknown")
            changed.set()
            return proposal

        async def overlay(*args, **kwargs):
            number, image, at = await original(*args, **kwargs)
            if changed.is_set():
                self.get = original
                image = image.copy()
                image[430:510, 180:340] = 250
            return number, image, at

        self.get = overlay
        with patch("portal.vmos_unknown.recover", side_effect=recover), self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.phone.act.assert_not_called()

    async def test_scroll_two_screens_without_creating_a_departure_permit(self):
        self.frame.image[360:790:2] = 90
        self.jev.return_value = Decision("scroll", .98, .99, Box(.22, .13, .78, .86, .98))
        self.ocr.return_value = list(banner("別の祭"))

        def scroll(action, *, frame, before_input):
            before_input()
            self.assertEqual(action["op"], "swipe")
            self.assertGreater(action["y"], action["y2"])
            self.frame.image[360:790:2] += 50
            self.ocr.return_value = list(banner("新しい祭"))
            return {"seq": frame.seq + 1}

        with patch("portal.vmos_unknown.recover") as recover:
            await self.run_stream(limit=2, act=scroll)
        recover.assert_not_called()
        self.assertEqual(self.phone.act.call_count, 2)
        self.assertEqual((self.runs.next_step, self.runs.started, self.runs.permit), (0, 0, False))

    async def test_cancel_under_input_lock_does_not_acknowledge_or_retry(self):
        proposal = self.notice()
        stop = Event()

        def stop_before_input(action, *, frame, before_input):
            stop.set()
            before_input()
            self.fail("Cancelled recovery sent an input")

        with patch("portal.vmos_unknown.recover", return_value=proposal), self.assertRaises(NavigationIncomplete):
            await self.run_stream(act=stop_before_input, stop=stop)
        self.phone.act.assert_called_once()
        self.assertIsNone(self.route.menu_session.pending)
        self.memory.learn.assert_not_called()

    async def test_lost_ack_stops_without_retry_or_learning(self):
        proposal = self.notice()
        with patch("portal.vmos_unknown.recover", return_value=proposal), self.assertRaisesRegex(RuntimeError, "sequence"):
            await self.run_stream(act=lambda *args, **kwargs: None)
        self.phone.act.assert_called_once()
        self.assertIsNone(self.route.menu_session.pending)
        self.memory.learn.assert_not_called()

    async def test_departure_permit_never_invokes_menu_recovery(self):
        self.runs.commit(("difficulty", {}))
        self.jev.return_value = decision("unknown")
        with patch("portal.vmos_unknown.recover") as recover:
            await self.run_stream()
        recover.assert_not_called()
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
