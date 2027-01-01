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
from drapo.semantic import Router
from drapo.stream import process
from drapo.trial import REFILL_DISMISSALS
from drapo.vision import Board
from drapo.vision_agent import REFILL_GOAL, REFILL_HEADER_GOAL, REFILL_HEADINGS, RecoveryDecision
from .test_event_scan import banner
from .transfer_screen import refill_panel
from .vmos_route import NavigationIncomplete, V08Route


def tool(name, *points):
    return RecoveryDecision(name, None, None, None, points=points)


def win_tap(x=500, y=600):
    return RecoveryDecision("tap", None, None, None, points=(x, y), win_box=(100, 160, 300, 220))


class OfflineStream:
    def setUp(self):
        self.jev = self.enterContext(patch("portal.jev_menu.read_menu"))
        self.ocr = self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.memory = Mock()
        self.memory.edges = {}
        self.memory.signature = None
        self.identity = Mock(raw=b"role")
        self.identity.owns.side_effect = AssertionError("role comparison during navigation")
        self.log = Mock()
        self.frame = Frame(np.zeros((1200, 540, 3), np.uint8), PACKAGE, 1080, 2400, 7)
        self.rows = list(banner("魔法祭"))
        end = active_period(self.rows[1]["text"], timezone.now())
        self.select(Quest("scan-test", "魔法祭", "魔法祭", 0, 24, "初級", end))

    def select(self, quest):
        self.route = V08Route(self.memory, self.identity, quest)
        self.route.screen_log = self.log
        self.route.balance = Mock(side_effect=AssertionError("STP OCR"))

    async def get(self, number, timeout):
        await asyncio.sleep(.001)
        self.now += .25
        self.number += 1
        return self.number, self.frame.image, self.now

    async def run_stream(self, *, limit=1, runs=1, reader=None, act=None, stop=None, reopen=None, idle=35,
                         finish_round=None):
        self.now, self.number, self.dropped = 10., 0, 0
        self.events = []
        args = SimpleNamespace(
            execute=True, launch=False, runs=runs, idle=idle, seconds=25, limit=limit, team="mixed",
            screen_log=self.log, identity=self.identity, visual_route=self.route, calibrated=self.route,
            finish_round=finish_round,
            router=Router(), report=lambda **event: self.events.append(event))
        self.phone = Mock(path="/offline")
        if hasattr(self, "recording"):
            args.pool_guard = True
            self.phone.sequence = self.frame.seq
            self.phone.screen_log = self.log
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
              patch("drapo.semantic.Journey", side_effect=AssertionError("fixed journey")), patch("drapo.stream.time", clock),
              patch("drapo.vision.Reader", return_value=reader)):
            return await process(self.phone, self, self.frame, args, stop or Event(), reopen=reopen)

    def advance(self, action, *, frame, before_input=None):
        if before_input:
            before_input()
        self.frame.image = self.frame.image.copy()
        y = (self.phone.act.call_count - 1) % 4 * 240 + 160
        self.frame.image[y:y + 150] ^= 255
        return {"seq": frame.seq + 1}


class RefillDoneInput(OfflineStream, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.select(Quest("scan-test", "祭", "祭", 0, 24, "祭【初級】", vmos_event=True))
        self.recording, self.error = (10., 175), None
        self.log.refill_done_from = "aabbccdd-1122-3344-5566-778899aabbcc"
        self.log.trace_selection, self.log.round, self.log.seek_shortage = True, "1", False
        self.log.counts = {}
        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        self.memory.recommend.return_value = self.memory.wait_for.return_value = None
        image = self.frame.image
        image[118:137, 120:390:3] = 160
        image[450:750, 70:470] = 240
        image[460:740, 80:460] = 30
        image[570:599, 130:410:3] = 170
        image[654:677, 230:310:3] = 170
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 555), state="refill_done",
                                    intent="dismiss_only", target="OK", target_box=(400, 535, 600, 575))
        self.model = self.enterContext(patch("drapo.vision_agent.recover", return_value=self.tap))

    async def get(self, *args):
        number, image, at = await super().get(*args)
        image = getattr(self, "stream_image", image)
        self.last = image, at
        return number, image, at

    def ack(self, action, *, frame, before_input):
        before_input()
        self.phone.sequence = frame.seq + 1
        return {"seq": self.phone.sequence}

    def headed_prompt(self):
        self.frame.image[489:535, 155:385] = (0, 0, 220)
        self.frame.image[497:525, 190:350:3] = 170
        button = replace(self.tap, heading=REFILL_HEADINGS[0], heading_box=(345, 412, 655, 440),
                         restored_box=(225, 470, 775, 505))
        return button, replace(button, intent="tap_anywhere", target="message",
                               points=(500, 487), target_box=(220, 471, 780, 504))

    async def test_red_heading_allows_only_a_lower_close_button_or_the_restored_sentence(self):
        for proposal in self.headed_prompt():
            self.select(self.route.quest)
            self.model.reset_mock()
            self.model.return_value = proposal
            with self.assertRaisesRegex(NavigationIncomplete, "沒有重按"):
                await self.run_stream(act=self.ack)
            self.model.assert_called_once()
            self.assertEqual(self.model.call_args.kwargs["goal"], REFILL_HEADER_GOAL)
            self.phone.act.assert_called_once()
            self.assertEqual(self.phone.act.call_args.args[0]["y"], proposal.gesture()["y"]*2)
            self.memory.recommend.assert_not_called()

    def test_header_requires_both_lines_and_never_accepts_a_tap_on_itself(self):
        button, message = self.headed_prompt()
        image = self.frame.image
        frame = SimpleNamespace(image=image, number=1, captured=1.)
        _, reference = self.route.refill_request(image, frame, float("inf"))
        for proposal in (self.tap, replace(button, heading="回復する"), replace(button, heading_box=()),
                         replace(button, heading_box=(0, 412, 655, 440)),
                         replace(button, heading_box=(160, 412, 315, 440)),
                         replace(button, restored_box=(225, 420, 775, 505)),
                         replace(button, restored_box=(225, 470, 965, 505)),
                         replace(button, points=(500, 426), target_box=button.heading_box),
                         replace(button, points=message.points, target_box=message.target_box),
                         replace(message, points=button.points, target_box=button.target_box),
                         replace(message, points=(540, 487), restored_box=(490, 470, 510, 505))):
            with self.subTest(proposal=proposal):
                self.assertEqual(self.route.refill_tap_rejection(image, reference, proposal), "dismiss_header")

    def test_lower_red_button_stays_required_and_cannot_authorize_tap_anywhere(self):
        image = self.frame.image
        image[644:696, 200:340] = (0, 0, 220)
        image[654:677, 230:310:3] = 170
        frame = SimpleNamespace(image=image, number=1, captured=1.)
        _, reference = self.route.refill_request(image, frame, float("inf"))
        self.assertEqual(self.route.menu_session.goal, REFILL_GOAL)
        check = self.route.refill_tap_rejection
        self.assertIsNone(check(image, reference, self.tap))
        other = replace(self.tap, points=(500, 487), target_box=(220, 470, 780, 505))
        self.assertEqual(check(image, reference, other), "dismiss_control_point")
        message = replace(other, intent="tap_anywhere", target="message")
        self.assertEqual(check(image, reference, message), "dismiss_control_message")

    def test_heading_center_must_stay_in_both_red_bands_and_middle_is_not_a_button(self):
        button, _ = self.headed_prompt()
        image = self.frame.image
        frame = SimpleNamespace(image=image, number=1, captured=1.)
        with patch("portal.transfer_screen.red_boxes", return_value=[(270, 512, 160, 46)]):
            _, reference = self.route.refill_request(image, frame, float("inf"))
        edge = replace(button, heading_box=(300, 412, 407, 440))
        with patch("portal.transfer_screen.red_boxes", return_value=[(272, 512, 160, 46)]):
            self.assertEqual(self.route.refill_tap_rejection(image, reference, edge), "dismiss_header")
        self.select(self.route.quest)
        with patch("portal.transfer_screen.red_boxes", return_value=[(270, 600, 160, 50)]):
            _, reference = self.route.refill_request(image, frame, float("inf"))
            middle = replace(self.tap, points=(500, 490), target_box=(400, 475, 600, 505))
            self.assertEqual(self.route.refill_tap_rejection(image, reference, middle), "dismiss_header")

    async def test_only_masked_prompt_reaches_model_once_and_unchanged_stops_without_learning(self):
        acknowledgements = []

        def record(**entry):
            if entry.get("outcome") == "acknowledged":
                with self.assertRaises(RuntimeError):
                    asyncio.get_running_loop()
                acknowledgements.append(entry["action"])

        self.log.decision.side_effect = record
        with self.assertRaisesRegex(NavigationIncomplete, "沒有重按"):
            await self.run_stream(act=self.ack)
        self.assertEqual(acknowledgements, ["tap"])
        self.model.assert_called_once()
        picture = self.model.call_args.args[0][-1].image
        self.assertFalse(picture[:440].any() or picture[760:].any() or picture[:, :65].any())
        self.assertTrue(picture[570:599].any())
        self.assertEqual(self.model.call_args.kwargs["phase"], "event_run")
        self.assertEqual(self.model.call_args.kwargs["goal"], REFILL_GOAL)
        self.assertEqual(self.log.counts["vision"], 1)
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=540, y=1332))
        self.memory.recommend.assert_not_called()
        self.memory.learn.assert_not_called()
        self.assertIsNone(self.route.menu_session.pending)

    async def test_explicit_tap_anywhere_allows_body_then_returns_to_navigation(self):
        message = replace(self.tap, intent="tap_anywhere", target="message",
                          points=(500, 487), target_box=(220, 470, 780, 505))
        self.model.side_effect = [message, tool("stop")]

        def close(*args, **kwargs):
            result = self.ack(*args, **kwargs)
            self.frame.image = self.frame.image.copy()
            self.frame.image[450:750] = 0
            return result

        with self.assertRaisesRegex(NavigationIncomplete, "Agent"):
            await self.run_stream(act=close)
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0]["y"], 1168)
        self.assertEqual(self.model.call_count, 2)
        self.memory.recommend.assert_called()
        self.memory.learn.assert_not_called()

    async def test_rejects_unconfirmed_choice_background_or_shared_target(self):
        rejected = {
            "dismiss_semantics": (tool("finish"), tool("wait"), tool("back"), replace(self.tap, target="YES"),
                                  replace(self.tap, state="confirm"), replace(self.tap, intent="buy"),
                                  replace(self.tap, shared=True)),
            "dismiss_bounds": (replace(self.tap, target_box=()), replace(self.tap, target_box=(10, 535, 600, 575)),
                               replace(self.tap, points=(300, 555))),
            "dismiss_target": (replace(self.tap, points=(500, 517), target_box=(400, 510, 600, 525)),),
        }
        for reason, proposals in rejected.items():
            for proposal in proposals:
                with self.subTest(proposal=proposal):
                    self.select(self.route.quest)
                    self.model.return_value = proposal
                    with self.assertRaises(NavigationIncomplete) as failure:
                        await self.run_stream()
                    self.assertEqual(str(failure.exception), REFILL_DISMISSALS[reason])
                    self.phone.act.assert_not_called()
                    self.memory.recommend.assert_not_called()

    async def test_expired_proposal_reports_frame_before_attempting_input(self):
        with patch("portal.menu_session.MENU_MAX_AGE", 0), self.assertRaises(NavigationIncomplete) as failure:
            await self.run_stream()
        self.assertEqual(str(failure.exception), REFILL_DISMISSALS["dismiss_frame"])
        self.phone.act.assert_not_called()

    def test_proposal_rechecks_each_part_of_the_fixed_reference(self):
        image = self.frame.image
        frame = SimpleNamespace(image=image, number=1, captured=1.)
        _, reference = self.route.refill_request(image, frame, float("inf"))
        check = self.route.refill_tap_rejection
        self.assertIsNone(check(image, reference, self.tap))
        for reason, rows, columns, value in (
                ("dismiss_title", slice(108, 190), slice(88, 445), 0),
                ("dismiss_region", slice(570, 599), slice(130, 410), 30),
                ("dismiss_panel", slice(260, 300), slice(100, 410), 240),
                ("dismiss_control_changed", slice(644, 696), slice(220, 320), (0, 0, 220))):
            changed = image.copy()
            changed[rows, columns] = value
            self.assertEqual(check(changed, reference, self.tap), reason)
        self.identity.owns.return_value = False
        self.assertEqual(check(image, reference, self.tap), "dismiss_identity")
        self.route.menu_session.review_source = "local"
        self.assertEqual(check(image, reference, self.tap), "dismiss_session")
        self.model.assert_not_called()

    async def test_wrong_owner_missing_dialog_and_multiple_buttons_never_reach_model(self):
        self.identity.owns.return_value = False
        with self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.identity.owns.return_value = True
        for x in (110, 320):
            self.frame.image[644:696, x:x+100] = (0, 0, 220)
        with self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.frame.image[450:750] = 0
        with self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.model.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_one_broken_rim_in_either_source_keeps_the_original_panel_through_input(self):
        whole = self.frame.image
        broken = whole.copy()
        broken[450:460, 180:196] = 0
        self.assertIsNotNone(refill_panel(whole))
        self.assertIsNone(refill_panel(broken))
        for initial, video in ((whole, broken), (broken, whole)):
            self.select(self.route.quest)
            self.model.reset_mock()
            self.frame.image, self.stream_image = initial, video
            with self.assertRaisesRegex(NavigationIncomplete, "沒有重按"):
                await self.run_stream(act=self.ack)
            self.model.assert_called_once()
            self.phone.act.assert_called_once()
            self.memory.recommend.assert_not_called()

    async def test_losing_only_the_rim_after_ack_does_not_prove_dismissal(self):
        def lose_rim(*args, **kwargs):
            result = self.ack(*args, **kwargs)
            self.frame.image = self.frame.image.copy()
            self.frame.image[450:460, 70:470] = self.frame.image[740:750, 70:470] = 30
            self.frame.image[460:740, 70:80] = self.frame.image[460:740, 460:470] = 30
            return result

        with self.assertRaisesRegex(NavigationIncomplete, "沒有重按"):
            await self.run_stream(act=lose_rim)
        self.model.assert_called_once()
        self.phone.act.assert_called_once()
        self.memory.recommend.assert_not_called()

    async def test_red_control_edges_have_two_pixel_tolerance_and_must_both_contain_tap(self):
        self.stream_image = self.frame.image.copy()
        for x, shift, reason, sent in ((270, 2, "沒有重按", 1), (270, 3, "控制不符", 0), (309, 2, "免費關閉", 0)):
            with self.subTest(x=x, shift=shift):
                self.select(self.route.quest)
                def controls(screen):
                    return [(x + (shift if screen is self.stream_image else 0), 666, 80, 42)]

                with (patch("portal.transfer_screen.red_boxes", side_effect=controls),
                      self.assertRaisesRegex(NavigationIncomplete, reason)):
                    await self.run_stream(act=self.ack)
                self.assertEqual(self.phone.act.call_count, sent)

    async def test_invalid_or_changed_panel_cannot_borrow_a_good_contour(self):
        whole = self.frame.image
        broken = whole.copy()
        broken[450:460, 180:196] = 0
        field = broken.copy()
        field[260:300, 100:410] = 240
        button = broken.copy()
        button[644:696, 220:320] = (0, 0, 220)
        multiple = whole.copy()
        multiple[410:790, 30:510] = 240
        multiple[420:780, 40:500] = 30
        multiple[450:750, 70:470] = whole[450:750, 70:470]
        large = whole.copy()
        large[340:860, 20:520] = 240
        large[351:850, 31:510] = 30
        changed = broken.copy()
        changed[570:599] = 30
        absent = broken.copy()
        absent[450:750, 70:470] = 30
        absent[460:740, 80:460] = whole[460:740, 80:460]
        for initial, video, reason in ((broken, broken, "未找到"), (whole, field, "輸入欄"),
                                       (whole, button, "控制不符"), (button, whole, "控制不符"),
                                       (whole, large, "位置不符"), (whole, multiple, "多個"),
                                       (whole, changed, "已改變"), (whole, absent, "已改變")):
            with self.subTest(reason=reason):
                self.select(self.route.quest)
                self.frame.image, self.stream_image = initial, video
                with self.assertRaisesRegex(NavigationIncomplete, reason):
                    await self.run_stream()
                self.phone.act.assert_not_called()
        self.model.assert_not_called()

    async def test_latest_panel_or_header_change_under_device_lock_vetoes_input(self):
        for top, bottom in ((108, 190), (654, 677)):
            self.select(self.route.quest)
            def change(action, *, frame, before_input):
                altered = frame.image.copy()
                altered[top:bottom] = 0
                self.last = altered, self.now
                before_input()
                self.fail("changed frame accepted")
            with self.assertRaises(NavigationIncomplete) as failure:
                await self.run_stream(act=change)
            self.assertEqual(str(failure.exception), "回體提示已改變，沒有操作。")
            self.phone.act.assert_called_once()
            self.assertFalse(self.events[-1]["sent"])

    async def test_disconnect_after_ack_cannot_repeat_or_resume(self):
        from drapo.stream import VideoLost

        get, reopen = self.get, Mock()
        async def disconnect(*args):
            if self.phone.act.called:
                raise VideoLost()
            return await get(*args)
        with patch.object(self, "get", disconnect), self.assertRaises(NavigationIncomplete):
            await self.run_stream(act=self.ack, reopen=reopen)
        self.phone.act.assert_called_once()
        self.model.assert_called_once()
        reopen.assert_not_called()

    async def test_first_real_hand_after_close_goes_directly_to_battle(self):
        stop = Event()
        def read(image):
            if self.phone.act.called:
                stop.set()
                return Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        await self.run_stream(reader=SimpleNamespace(detail={}, read=read), act=self.ack, stop=stop)
        self.assertTrue(self.route.battle_seen)
        self.phone.act.assert_called_once()
        self.model.assert_called_once()
        self.memory.learn.assert_not_called()


class ShortageInput(OfflineStream, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.log.seek_shortage = True
        self.error = None
        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        self.memory.recommend.return_value = self.memory.wait_for.return_value = None
        self.route.shortage_input_allowed = Mock(return_value=True)

    async def get(self, *args):
        number, image, at = await super().get(*args)
        self.last = image, at
        return number, image, at

    async def test_model_checks_device_point_and_uses_current_video_after_ocr(self):
        def allow(image, action):
            self.now += 1.5
            self.last = image.copy(), self.now
            return True

        self.route.shortage_input_allowed.side_effect = allow
        with (patch("drapo.vision_agent.recover", side_effect=[tool("tap", 500, 600), tool("stop")]),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=540, y=1440))
        self.route.shortage_input_allowed.assert_called_once_with(self.frame.image, self.phone.act.call_args.args[0])

    async def test_replay_checks_corrected_point_and_never_taps_shortage(self):
        session = self.route.menu_session

        def request(frame, in_round, deadline):
            session.phase = "event_run"
            session.replay = ("entry", "known")
            session.frames.observe(frame.image, frame.number, frame.captured)
            return lambda: tool("tap", 500, 600)

        self.route.shortage_input_allowed.return_value = False
        with (patch.object(self.route, "request", side_effect=request),
              patch.object(session, "live_tap", return_value=tool("tap", 700, 600)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.route.shortage_input_allowed.assert_called_once_with(self.frame.image, dict(op="tap", x=756, y=1440))
        self.phone.act.assert_not_called()
        self.log.failure.assert_called_once_with("menu", "menu_unverified")

    async def test_shortage_appearing_under_device_lock_preserves_live_menu(self):
        popup = np.full_like(self.frame.image, 180)
        def change(action, *, frame, before_input):
            self.last = popup, self.now
            before_input()
            self.fail("unexpected input")

        with (patch("drapo.vision_agent.recover", return_value=tool("tap", 500, 600)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream(act=change)
        self.phone.act.assert_called_once()
        self.log.remember.assert_called_with(popup, "menu")
        self.log.failure.assert_called_once_with("menu", "menu_unverified")
        self.assertFalse(self.events[-1]["sent"])

    async def test_departure_button_change_below_usual_menu_crop_is_rejected(self):
        changed = self.frame.image.copy()
        changed[1096:1136, 235:305] = 255

        def change(action, *, frame, before_input):
            self.assertEqual(action, dict(op="tap", x=540, y=2232))
            self.last = changed, self.now
            before_input()
            self.fail("unexpected input")

        with (patch("drapo.vision_agent.recover", return_value=tool("tap", 500, 930)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream(act=change)
        self.phone.act.assert_called_once()
        self.log.remember.assert_called_with(changed, "menu")
        self.assertFalse(self.events[-1]["sent"])

    async def test_stale_video_cannot_commit(self):
        def stale(action, *, frame, before_input):
            self.now += .36
            before_input()
            self.fail("unexpected input")

        with (patch("drapo.vision_agent.recover", return_value=tool("tap", 500, 600)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream(act=stale)
        self.phone.act.assert_called_once()
        self.assertFalse(self.events[-1]["sent"])

    async def test_role_change_at_commit_cannot_send(self):
        def change(action, *, frame, before_input):
            self.identity.owns.return_value = False
            before_input()
            self.fail("unexpected input")

        with (patch("drapo.vision_agent.recover", return_value=tool("tap", 500, 600)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream(act=change)
        self.phone.act.assert_called_once()
        self.assertFalse(self.events[-1]["sent"])

    async def test_model_swipe_with_unreadable_screen_stops_without_input(self):
        self.route.shortage_input_allowed.side_effect = ValueError
        with (patch("drapo.vision_agent.recover", return_value=tool("swipe", 300, 600, 300, 300)),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.assertEqual(self.route.shortage_input_allowed.call_args.args[1]["op"], "swipe")
        self.phone.act.assert_not_called()


class PlayMenus(OfflineStream, SimpleTestCase):
    def departure(self):
        from drapo.stream_menu import ScreenObserver
        from .menu_session import Step

        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        session = self.route.menu_session
        session.phase = "event_run"
        pick = Step("event_run", "tap", selection=(("$difficulty",), {"seq": 4}))
        session.completed = [(pick, b"changed")]
        session.pending = Step("event_run", "tap", tap_ack=(7, {"object": "battle"}), sent_at=10.)
        return ScreenObserver(entry_ack=(session.pending, 7))

    def test_loading_needs_adjacent_owned_hud_frames_after_target_ack(self):
        from drapo.window import FrameWindow

        window = FrameWindow()
        observer = self.departure()
        session = self.route.menu_session
        image = self.frame.image
        def check(n, *, seq=7, cue="unknown", seats=2):
            at = 10. + n / 4
            window.push(image, at=at, received=at, number=n, sequence=seq, cue=cue)
            return observer.loading(window, image, session, self.identity,
                                    lambda im: {"cpu_seats": seats, "sp_label": .93}, seq)

        self.assertFalse(check(1))
        self.assertFalse(check(2, cue="hand"))
        self.assertFalse(check(3))
        self.assertFalse(check(4, seats=1))
        self.assertFalse(check(5))
        self.identity.owns.return_value = False
        self.assertFalse(check(6))
        self.identity.owns.return_value = True
        self.assertFalse(check(7))
        self.assertTrue(check(8))
        window.reset(reconnect=True)
        self.assertFalse(check(9))
        session.pending.tap_ack[1].clear()
        self.assertFalse(check(10))
        session.pending.tap_ack[1]["target"] = "出発する"
        self.assertFalse(check(11))
        self.assertTrue(check(12))
        session.completed.clear()
        self.assertFalse(check(13))
        self.assertFalse(check(14, seq=8))

    async def test_load_rotation_keeps_the_ack_and_does_not_spend_a_reconnect(self):
        from drapo.stream import VideoLost
        from drapo.stream_menu import ScreenObserver

        observer = self.departure()
        observer.strong_hud = lambda *args: True
        step = self.route.menu_session.pending
        self.recording, self.error = (10., 175), None
        self.log.counts = {}
        self.log.trace_selection, self.log.round, self.log.seek_shortage = True, "1", False
        reader = SimpleNamespace(read=lambda _: None, detail={"marker": .92})
        stop, sources = Event(), []
        async def reopen():
            self.now += .5
            source = SimpleNamespace(number=0, dropped=0, error=None, recording=(self.now, 175))
            sources.append(source)
            async def get(previous, timeout):
                self.assertEqual(previous, source.number)
                if source.number:
                    raise VideoLost()
                self.now += .25
                source.number += 1
                if len(sources) == 2:
                    stop.set()
                return source.number, self.frame.image, self.now
            source.get = get
            return source

        with patch("drapo.stream_menu.ScreenObserver", side_effect=[observer, ScreenObserver(), ScreenObserver()]):
            await self.run_stream(reader=reader, reopen=reopen, stop=stop)
        self.assertEqual(len(sources), 2)
        self.assertIs(self.route.menu_session.pending, step)
        self.assertEqual(self.log.counts["load_rotations"], 1)
        self.assertEqual(self.log.counts["load_recorded_ms"], 500)
        self.assertEqual(self.log.counts["load_resume_ms"], 750)
        self.assertEqual(self.events[-1]["reconnects"], 1)
        self.assertEqual(self.events[-1]["completed"], 0)
        self.phone.act.assert_not_called()

    async def test_duplicate_video_frame_cannot_confirm_a_play(self):
        stop = Event()
        hand = Board((2, 3, 4), (11, 10, 6, 3), 737, .97)
        reader = Mock(detail={"marker": .92})
        reader.read.side_effect = lambda _: None if self.phone.act.called else hand
        reader.played.side_effect = lambda *_: stop.set() or True
        with patch("drapo.stream.presentation", side_effect=[1., 2., 3., 3., 4.]):
            await self.run_stream(reader=reader, limit=2, stop=stop)
        self.assertEqual(self.number, 5)
        reader.played.assert_called_once()
        self.assertEqual(self.events[-1]["confirmed_cards"], 1)

    async def test_entry_review_motion_needs_two_frames(self):
        self.log.review_motion = True
        with (patch("drapo.stream_menu.ScreenObserver.review", return_value=True),
              patch("drapo.vision_agent.recover", return_value=tool("stop")),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.assertIsNone(self.log.review_motion)

    async def test_entry_review_motion_tracks_the_sent_frame(self):
        def review(*args, **kwargs):
            self.frame.image = np.full_like(self.frame.image, 80)
            return self.number > 1

        with (patch("drapo.stream_menu.ScreenObserver.review", side_effect=review),
              patch("drapo.vision_agent.recover", return_value=tool("stop")),
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream()
        self.assertIs(self.log.review_motion, True)

    async def test_unknown_stp_and_deadline_defer_to_game(self):
        self.select(Quest("scan-test", "魔法祭", "魔法祭", 0, None, "初級", vmos_event=True))
        with patch("drapo.vision_agent.recover", return_value=tool("stop")) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        goal = model.call_args.kwargs["goal"]
        self.assertIn("Check STP in the game", goal)
        self.assertIn("Prefer Dungeon and adventure menus", goal)
        self.assertNotIn("None STP", goal)
        self.assertIs(self.log.review_motion, False)
        self.phone.act.assert_not_called()

    async def test_agent_directly_selects_level_groups_and_departure_beyond_old_limits(self):
        self.route.loadout = {"deckGroup": 3, "spGroup": 7}
        actions = [tool("swipe", 300, 600, 300, 300), tool("back"),
                   *(tool("tap", x, 600) for x in (200, 400, 500, 700)), tool("stop")]
        with patch("drapo.vision_agent.recover", side_effect=actions) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream(idle=1, limit=1)
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list],
                         ["swipe", "back", "tap", "tap", "tap", "tap"])
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=756, y=1440))
        for call in model.call_args_list:
            self.assertEqual(call.kwargs["phase"], "event_run")
            for value in ("魔法祭", "初級", "24 STP", "deck group 3", "SP equipment group 7"):
                self.assertIn(value, call.kwargs["goal"])
        self.ocr.assert_not_called()
        self.jev.assert_not_called()

    async def test_grassland_uses_same_tools_and_finishing_before_battle_cannot_credit_a_win(self):
        self.select(CATALOGUE["grass"])
        self.frame.image = np.zeros((800, 360, 3), np.uint8)
        actions = [tool("tap", 500, 500), tool("finish"), tool("stop")]
        with patch("drapo.vision_agent.recover", side_effect=actions) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.assertEqual(model.call_count, 3)
        self.assertIn(self.route.quest.jp, model.call_args_list[0].kwargs["goal"])
        self.assertTrue(all("Prefer Dungeon" not in c.kwargs["goal"] for c in model.call_args_list))
        self.phone.act.assert_called_once()
        self.assertEqual(self.events[-1]["completed"], 0)
        self.memory.learn.assert_not_called()

    async def test_two_finish_calls_on_the_same_screen_cannot_credit_a_win(self):
        actions = [tool("finish"), tool("finish"), tool("stop")]
        with patch("drapo.vision_agent.recover", side_effect=actions), self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.phone.act.assert_not_called()
        self.memory.learn.assert_not_called()
        self.assertFalse(any("victory" in event for event in self.events))
        self.assertEqual(self.events[-1]["completed"], 0)

    async def test_entry_survives_reconnect_and_finish_until_a_hand_arrives(self):
        from drapo.stream import VideoLost
        original = self.get
        async def disconnect(*args):
            if self.phone.act.called:
                self.get = original
                raise VideoLost()
            return await original(*args)

        async def reopen():
            return self

        self.get = disconnect
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        def read(_):
            playing = model.call_count >= 3 and self.phone.act.call_count == 1
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        reader.read.side_effect = read
        reader.played.return_value = False
        actions = [tool("tap", 500, 300), tool("finish"), tool("wait"), tool("stop")]
        with patch("drapo.vision_agent.recover", side_effect=actions) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream(limit=8, act=self.advance, reader=reader, reopen=reopen)
        self.assertEqual([call.kwargs["phase"] for call in model.call_args_list],
                         ["event_run", "event_run", "results", "results"])
        self.memory.learn.assert_called_once()
        self.assertEqual(self.memory.learn.call_args.args[2:4], ("tap", "battle"))
        self.assertEqual(self.events[-1]["completed"], 0)

    async def test_auto_play_credits_entry_and_results_separately_at_victory(self):
        self.enterContext(patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="confirmed"))
        finish_round = Event()
        actions = iter([tool("tap", 500, 300), tool("finish"), win_tap(), tool("victory")])
        def recover(*args, **kwargs):
            self.memory.learn.assert_not_called()
            if kwargs["phase"] == "results":
                finish_round.set()
            return next(actions)

        with patch("drapo.vision_agent.recover", side_effect=recover):
            self.assertEqual(await self.run_stream(runs=2, act=self.advance, finish_round=finish_round), 1)
        self.assertEqual([(c.kwargs["points"], c.args[3]) for c in self.memory.learn.call_args_list],
                         [((500, 300), "battle"), ((500, 600), "menu")])
        self.assertEqual([e["victory"] for e in self.events if "victory" in e], [1])
        self.assertEqual(self.events[-2]["stopped"], "finish_round")

    async def test_cancel_under_input_lock_and_lost_ack_do_not_learn(self):
        stop = Event()
        def cancel(action, *, frame, before_input):
            stop.set()
            before_input()
        with patch("drapo.vision_agent.recover", return_value=tool("tap", 500, 300)):
            with self.assertRaises(NavigationIncomplete):
                await self.run_stream(act=cancel, stop=stop)
            self.select(CATALOGUE["grass"])
            with self.assertRaisesRegex(RuntimeError, "sequence"):
                await self.run_stream(act=lambda *args, **kwargs: None)
        self.phone.act.assert_called_once()
        self.memory.learn.assert_not_called()

    async def test_animation_and_reconnect_never_overlap_or_use_an_old_request(self):
        from drapo.stream import VideoLost
        original, started, release = self.get, Event(), Event()
        reconnected = None
        def recover(*args, **kwargs):
            if not started.is_set():
                started.set()
                release.wait(2)
                return tool("tap", 100, 200)
            self.assertTrue(release.is_set())
            return tool("stop") if self.phone.act.called else tool("tap", 500, 600)

        async def disconnect(*args, **kwargs):
            if started.is_set() and reconnected is None and self.now > 13:
                raise VideoLost()
            if reconnected is not None and self.now - reconnected >= 3:
                release.set()
            self.frame.image[:] = self.number % 2 * 200
            return await original(*args, **kwargs)

        async def reconnect():
            nonlocal reconnected
            reconnected = self.now
            return self

        self.get = disconnect
        with patch("drapo.vision_agent.recover", side_effect=recover) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream(reopen=reconnect, idle=1)
        self.assertEqual(model.call_count, 3)
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=540, y=1440))

    async def interrupted_result(self, decision, interruption):
        from drapo.stream import VideoLost
        from drapo.stream_menu import MenuStep

        self.memory.recommend.return_value = self.memory.wait_for.return_value = None
        self.log.counts = {}
        original, steps = self.get, []
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        interrupted_frame = None

        def read(_):
            interrupted = self.number == interrupted_frame
            reader.detail["marker"] = .92 if interrupted and interruption == "marker" else 0
            return hand if self.number == 1 or interrupted and interruption == "board" else None

        reader.read.side_effect = read

        def capture(seq, request):
            steps.append(MenuStep(seq, request))
            return steps[-1]

        async def interrupt(*args):
            nonlocal interrupted_frame
            if steps:
                self.get = original
                if interruption != "pending":
                    await steps[0].task
                if interruption in ("pending", "done"):
                    raise VideoLost()
                interrupted_frame = self.number + 1
            return await original(*args)

        async def reopen():
            return self

        self.get = interrupt
        with (patch("drapo.stream_menu.MenuStep", side_effect=capture),
              patch("drapo.vision_agent.recover", side_effect=[decision, tool("stop")]) as model,
              self.assertRaises(NavigationIncomplete)):
            await self.run_stream(limit=8, reader=reader, reopen=reopen)
        self.phone.act.assert_not_called()
        self.assertFalse(any("victory" in event for event in self.events))
        return [call.kwargs["phase"] for call in model.call_args_list]

    async def test_pending_defeat_survives_reconnect(self):
        self.assertEqual(await self.interrupted_result(tool("defeat"), "pending"), ["results", "loss_return"])
        self.assertEqual(self.log.counts["nav_discard_reconnect_pending"], 1)

    async def test_completed_defeat_survives_reconnect(self):
        self.assertEqual(await self.interrupted_result(tool("defeat"), "done"), ["results", "loss_return"])
        self.assertEqual(self.log.counts["nav_discard_reconnect_done"], 1)

    async def test_reconnect_discards_defeat_proposed_on_multiple_controls(self):
        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        with (patch("portal.vmos_route.reward_panel", return_value=True),
              patch("portal.vmos_route.seen", return_value=False),
              patch("portal.vmos_route.alternate_next", return_value=())):
            self.assertEqual(await self.interrupted_result(tool("defeat"), "done"), ["results", "results"])
        self.assertFalse(any("defeat" in event for event in self.events))

    async def test_discarded_defeat_conflicts_with_a_new_hand(self):
        self.assertEqual(await self.interrupted_result(tool("defeat"), "board"), ["results"])
        self.assertFalse(any("defeat" in event for event in self.events))

    async def test_marker_alone_does_not_contradict_defeat(self):
        self.assertEqual(await self.interrupted_result(tool("defeat"), "marker"), ["results", "loss_return"])

    async def test_new_hand_does_not_conflict_with_a_discarded_wait(self):
        self.assertEqual(await self.interrupted_result(tool("wait"), "board"), ["results", "results"])

    async def test_reconnect_discards_old_victory(self):
        self.assertEqual(await self.interrupted_result(tool("victory"), "done"), ["results", "results"])

    async def test_reconnect_discards_old_results_tap(self):
        self.log.trace_selection = True
        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        tap = RecoveryDecision("tap", None, None, None, points=(500, 935), target="次へ",
                               target_box=(380, 910, 620, 960))
        self.assertEqual(await self.interrupted_result(tap, "pending"), ["results", "results"])
        self.log.caption_at_review.assert_called()
        self.log.seal_caption.assert_not_called()

    async def test_rejected_return_does_not_credit_victory_or_allow_another_tap(self):
        answers = [tool("finish"), win_tap(), tool("victory"), win_tap()]
        with (patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="reject_changed"),
              patch("drapo.vision_agent.recover", side_effect=answers) as model,
              self.assertRaisesRegex(NavigationIncomplete, "覆核")):
            await self.run_stream(act=self.advance)
        self.assertEqual(model.call_count, 4)
        self.phone.act.assert_called_once()
        self.memory.learn.assert_not_called()
        self.assertFalse(any("victory" in e for e in self.events))

    async def neutral_play(self, followup, *answers, runs=2, live=None, reopen=None, menu_result="confirmed", played=False,
                           result=None, entry=None, ready=None):
        self.identity.owns.side_effect = None
        self.identity.owns.return_value = True
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        def read(_):
            playing = self.phone.act.call_count == 1 and (ready is None or ready())
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None
        reader.read.side_effect = read
        reader.played.return_value = played
        tap = RecoveryDecision("tap", None, None, None, points=(500, 935), target="次へ",
                               target_box=(380, 910, 620, 960), gain_box=(100, 160, 300, 220))
        actions = [entry or tool("tap", 500, 300), result or tap, *answers]
        point = tap.points if followup is True else followup
        with (patch("drapo.stream_menu.ScreenObserver.menu_check", return_value=menu_result,
                    side_effect=menu_result if callable(menu_result) else None) as check,
              patch("portal.settlement.neutral_tap_matches", return_value=True),
              patch("portal.vmos_route.next_page_point", return_value=point),
              patch("portal.settlement.next_page_point", return_value=live or point),
              patch("drapo.vision_agent.recover", side_effect=actions) as model):
            self.menu_check = check
            self.neutral_model = model
            return await self.run_stream(runs=runs, reader=reader, limit=8, act=self.advance, reopen=reopen)

    async def test_departure_needs_the_same_ack_at_the_first_hand_and_a_verified_return(self):
        from dataclasses import replace
        from drapo.stream import VideoLost

        self.recording, self.error = (10., 175), None
        self.log.trace_selection, self.log.round, self.log.seek_shortage = True, "1", False
        advance, get = self.advance, self.get
        entry = RecoveryDecision("tap", None, None, None, points=(300, 930), target="出発する")

        def act(action, **kwargs):
            result = advance(action, **kwargs)
            self.phone.sequence = result["seq"]
            return result

        self.advance = act
        for case in ("direct", "rotate", "lost", "pending", "sequence", "after_hand"):
            self.select(Quest("scan-test", "祭", "祭", 0, 15, "祭【初級】", vmos_event=True))
            self.frame.image.fill(0)
            self.frame.image[108:142, 88:445] = 89
            self.frame.image[1093:1135, 41:282, 2] = 255
            self.log.counts = {}
            reopened = False

            async def receive(number, timeout):
                if self.phone.act.call_count == 1 and not self.route.battle_seen:
                    if case == "lost":
                        raise VideoLost()
                    if case == "pending":
                        session = self.route.menu_session
                        session.pending = replace(session.pending)
                    if case == "sequence":
                        self.phone.sequence = 9
                if case == "after_hand" and self.phone.act.call_count == 2:
                    raise VideoLost()
                return await get(number, timeout)

            async def reopen():
                nonlocal reopened
                reopened = True
                self.now += .5
                return SimpleNamespace(number=0, dropped=0, error=None, recording=(self.now, 175), get=get)

            def rotate(*args):
                return case == "rotate" and self.phone.act.call_count == 1

            with (self.subTest(case=case), patch.object(self, "get", receive),
                  patch("drapo.stream_menu.ScreenObserver.loading", side_effect=rotate),
                  patch("portal.vmos_route.single_line") as ocr):
                self.assertEqual(await self.neutral_play(False, tool("finish"), runs=1, entry=entry, reopen=reopen,
                                                         ready=lambda: case != "rotate" or reopened, played=True), 1)
                ocr.assert_not_called()
                self.assertEqual(reopened, case in ("rotate", "lost", "after_hand"))
                if case in ("direct", "rotate", "after_hand"):
                    seq, header = self.route.departure
                    self.assertEqual(seq, 8)
                    self.assertTrue((header == 89).all())
                else:
                    self.assertIsNone(self.route.departure)

    def central_teacher(self):
        self.log.round = "1"
        self.memory.signature = b"role"
        self.memory._context.return_value = (None, None, ())
        self.enterContext(patch("portal.vmos_route.central_next", return_value=("key", None)))
        self.enterContext(patch("portal.vmos_route.taught_next", return_value=False))
        self.enterContext(patch("portal.settlement.central_matches", return_value=True))
        return self.enterContext(patch("portal.settlement.confirm_neutral_next"))

    async def test_central_teacher_requires_verified_return_after_both_acks(self):
        confirm = self.central_teacher()
        self.assertEqual(await self.neutral_play((735, 940), tool("finish"), runs=1), 1)
        self.assertEqual(self.phone.act.call_count, 4)
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[2:4], ("key", "model"))

    async def test_pair_uses_verified_hand_sequence_and_original_next_ack_after_followup(self):
        self.log.trace_selection = self.log.review_outcome = True
        self.log.round = "1"
        self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1, played=True), 1)
        samples = self.log.observe_clear.call_args_list
        confirmed = next(call for call in samples if call.kwargs["played"])
        self.assertEqual((confirmed.kwargs["seq"], confirmed.kwargs["connection"]), (9, 0))
        self.assertGreater(confirmed.kwargs["frame_number"], 0)
        self.assertEqual(self.log.seal_caption.call_args.kwargs, dict(seq=10, connection=0))
        self.log.note_pair_return.assert_called_once_with(10, 0)
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertTrue(next(e["outcome_unknown"] for e in self.events if e.get("returned")))

    async def test_late_caption_only_follows_the_original_neutral_tap_back_to_its_owner(self):
        self.recording = None
        self.log.trace_selection = self.log.review_outcome = True
        self.log.round = "1"
        self.log.start_caption_stats.return_value = {}
        self.log.caption_at_review.return_value = ("no_play", None)
        self.log.seal_caption.return_value = False
        advance = self.advance

        def act(action, **kwargs):
            result = advance(action, **kwargs)
            self.phone.sequence = result["seq"]
            return result

        self.advance = act
        for case in ("ok", "absent", "second", "identity", "seq", "error"):
            self.select(self.route.quest)
            self.frame.image.fill(0)
            self.log.late_caption = None
            self.log.observe_clear.return_value = case != "absent"
            waited = False

            def check(*args, **kwargs):
                nonlocal waited
                if case == "identity" and not waited:
                    waited = True
                    return "wait_identity"
                if case == "seq":
                    self.phone.sequence += 1
                return "confirmed"

            with (self.subTest(case=case),
                  patch("drapo.skills.SkillReader.battle_indicators", return_value=dict(sp_label=0, cpu_seats=0)),
                  patch("portal.vmos_panels.caption_candidate", return_value=[]) as bands):
                if case == "error":
                    self.enterContext(patch("drapo.stream._LateCaption.sample", side_effect=ValueError))
                second = case == "second"
                self.assertEqual(await self.neutral_play(second, tool("finish"), runs=1, played=True, menu_result=check), 1)
                self.assertEqual(self.log.late_caption, (1, 0) if case == "ok" else None)
                self.assertEqual(self.phone.act.call_count, 3 + int(second))
                self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])
                bands.assert_not_called()

    async def test_central_teacher_rejects_reconnect_after_ack(self):
        from drapo.stream import VideoLost
        confirm = self.central_teacher()
        self.log.trace_selection = self.log.review_outcome = True
        self.log.seal_caption.return_value = True
        original = self.get

        async def disconnect(number, timeout):
            if self.phone.act.call_count == 3:
                self.get = original
                raise VideoLost()
            return await original(number, timeout)

        async def reopen():
            return self

        self.get = disconnect
        self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1, reopen=reopen, played=True), 1)
        self.assertEqual([e["reconnect_reason"] for e in self.events if "reconnect" in e], ["video_lost"])
        self.assertEqual(self.phone.act.call_count, 3)
        self.log.note_return_reconnect.assert_called_once_with()
        self.assertIsNone(self.log.observe_clear.call_args.args[0])
        confirm.assert_not_called()

    async def test_return_reconnect_requires_sealed_caption_and_matching_ack_sequence(self):
        from dataclasses import replace
        from .menu_session import RESULTS_GOAL

        original = self.get
        for case in ("followup", "unsealed", "wrong_source", "resumed"):
            with self.subTest(case=case):
                self.select(self.route.quest)
                self.frame.image.fill(0)
                self.log.reset_mock()
                self.log.round = "2" if case == "resumed" else "1"
                self.log.trace_selection = self.log.review_outcome = True
                self.log.seal_caption.return_value = case != "unsealed"
                noted = []

                def observe(at, *args, **kwargs):
                    if at is None:
                        noted.append(self.log.note_return_reconnect.called)

                async def disconnect(number, timeout):
                    if self.phone.act.call_count == 4 and not noted:
                        if case == "wrong_source":
                            session = self.route.menu_session
                            session.pending = replace(session.pending, source=RESULTS_GOAL)
                        raise asyncio.TimeoutError()
                    return await original(number, timeout)

                async def reopen():
                    return self

                self.log.observe_clear.side_effect = observe
                with patch.object(self, "get", disconnect):
                    self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1, reopen=reopen, played=True), 1)
                self.assertEqual(noted, [case == "followup"])
                self.assertEqual(self.phone.act.call_count, 4)
                self.assertEqual([e["reconnect_reason"] for e in self.events if "reconnect" in e], ["timeout"])
                self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])

    async def test_play_confirmed_after_reconnect_does_not_open_new_caption_segment(self):
        from drapo.stream import VideoLost
        self.log.review_outcome = True
        original = self.get

        async def disconnect(number, timeout):
            if self.phone.act.call_count == 2:
                self.get = original
                raise VideoLost()
            return await original(number, timeout)

        async def reopen():
            return self

        self.get = disconnect
        self.assertEqual(await self.neutral_play(False, tool("finish"), runs=1, reopen=reopen, played=True), 1)
        self.assertTrue(any("reconnect" in e for e in self.events))
        self.assertTrue(any(e.get("play") == "seen_on_field" for e in self.events))
        self.log.observe_clear.assert_called()
        self.log.note_return_reconnect.assert_not_called()
        self.assertFalse(any(c.kwargs["played"] for c in self.log.observe_clear.call_args_list))

    async def test_gain_only_returns_once_without_learning_or_continuing_batch(self):
        self.log.round = "1"
        self.assertEqual(await self.neutral_play(False, tool("finish")), 1)
        self.assertFalse(self.menu_check.call_args.kwargs["neutral_finish"])
        self.assertEqual(self.phone.act.call_count, 3)
        self.assertEqual([e["results"] for e in self.events if e.get("outcome_unknown") and e.get("returned")], [1])
        self.assertFalse(any({"victory", "defeat", "loss_returned"} & e.keys() for e in self.events))
        self.memory.learn.assert_called_once()
        self.assertEqual(self.memory.learn.call_args.args[3], "battle")

    async def test_only_original_single_finish_can_use_motion_without_tracing(self):
        self.log.trace_selection = False
        self.log.review_outcome = True
        self.log.usage = {}
        self.log.round = "1"
        self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1), 1)
        self.log.seal_caption.assert_called_once()
        self.assertNotIn("neutral_from_x", self.log.usage.get("1", {}))
        self.assertNotIn("neutral_to_x", self.log.usage.get("1", {}))
        self.assertEqual([c.kwargs.get("neutral_finish", False) for c in self.menu_check.call_args_list], [False, True])

    async def test_resumed_batch_last_finish_keeps_strict_motion(self):
        self.log.round = "2"
        self.assertEqual(await self.neutral_play(False, tool("finish"), runs=1), 1)
        self.assertFalse(self.menu_check.call_args.kwargs["neutral_finish"])

    async def test_motion_return_after_explicit_defeat_is_single_round_only(self):
        next_button = RecoveryDecision("tap", None, None, None, points=(735, 940), target="次へ",
                                       target_box=(620, 910, 850, 960))
        for runs, number, allow in ((1, "1", True), (2, "1", False), (1, "2", False)):
            with self.subTest(runs=runs, number=number):
                self.select(self.route.quest)
                self.frame.image.fill(0)
                self.log.round, self.log.counts = number, {}

                def check(*args, returning, neutral_finish):
                    self.assertIs(returning, True)
                    self.assertIs(self.route.loss_return, True)
                    self.assertIs(self.route.menu_session.neutral_return, False)
                    self.assertIs(neutral_finish, allow)
                    return "motion_confirmed" if neutral_finish else "confirmed"

                with patch("portal.settlement.confirm_neutral_next") as teach:
                    completed = await self.neutral_play(False, next_button, tool("finish"), runs=runs,
                                                        result=tool("defeat"), menu_result=check)
                self.assertEqual(completed, 1)
                self.menu_check.assert_called_once()
                self.assertEqual(self.log.counts.get("nav_menu_motion_confirmed", 0), int(allow))
                self.assertEqual([e["results"] for e in self.events if e.get("loss_returned")], [1])
                self.assertFalse(any("victory" in e or "outcome_unknown" in e for e in self.events))
                self.assertEqual(self.phone.act.call_count, 3)
                self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=794, y=2256))
                teach.assert_not_called()

    async def test_single_victory_keeps_strict_motion(self):
        self.log.round = "1"
        self.assertEqual(await self.neutral_play(False, tool("victory"), runs=1, result=win_tap()), 1)
        self.assertIs(self.menu_check.call_args.kwargs["neutral_finish"], False)
        self.assertFalse(any("loss_returned" in e for e in self.events))

    async def test_neutral_reuses_one_local_next_and_verifies_return_without_a_win(self):
        self.log.trace_selection = True
        self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1), 1)
        self.log.seal_caption.assert_called_once()
        self.assertIs(self.log.seal_caption.call_args.args[0], self.log.caption_at_review.return_value)
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertEqual(self.phone.act.call_args_list[-2].args, self.phone.act.call_args_list[-1].args)
        self.memory.count.assert_any_call("neutral_next_sent")
        self.memory.count.assert_any_call("neutral_next_returned")
        self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])
        self.assertFalse(any("victory" in e or "defeat" in e for e in self.events))
        self.memory.learn.assert_called_once()

    async def test_single_neutral_results_defer_only_the_first_unmatched_model_request(self):
        await self.check_passive_return(False, ("local_next", "batch", "resumed"))

    async def test_second_next_gets_one_passive_return_review_before_model_fallback(self):
        await self.check_passive_return(True)

    async def check_passive_return(self, second, extra=()):
        from drapo.stream_menu import ScreenObserver
        from .menu_session import RESULTS_GOAL

        original = self.get
        expected = 4 if second else 3
        source = "loss_return" if second else RESULTS_GOAL
        for case in ("match", "fallback", "already_matched", "wrong_seq", "reconnect", "recheck", *extra):
            with self.subTest(case=case):
                self.select(self.route.quest)
                self.log.round = "2" if case == "resumed" else "1"
                self.log.counts = {}
                self.frame.image.fill(0)
                reviews = []
                disconnected = False

                async def stream(number, timeout):
                    nonlocal disconnected
                    if self.phone.act.call_count == expected:
                        self.phone.sequence = 7 + expected + int(case == "wrong_seq")
                        if case == "recheck":
                            self.route.recheck_return = True
                        if case == "reconnect" and not disconnected:
                            disconnected = True
                            raise asyncio.TimeoutError()
                    return await original(number, timeout)

                async def reopen():
                    return self

                def match(memory, session):
                    if session.pending.source == source:
                        reviews.append(session.frames[-1])
                        if case == "already_matched" or case == "match" and len(reviews) == 2:
                            return ("scope", "cue", "finish", "menu")

                local = second or case == "local_next"
                runs = 2 if case == "batch" else 1
                with patch.object(self, "get", stream), patch("portal.vmos_route.return_menu_match", side_effect=match):
                    self.assertEqual(await self.neutral_play(local, tool("finish"), runs=runs, reopen=reopen), 1)
                deferred = case in ("match", "fallback")
                self.assertEqual(self.log.counts.get("nav_return_deferred", 0), int(deferred))
                self.assertEqual(self.phone.act.call_count, 4 if local else 3)
                self.assertEqual(self.route.menu_session.neutral_waits, 0)
                self.assertEqual(self.neutral_model.call_count, 2 if case in ("match", "already_matched") else 3)
                self.assertEqual(len(reviews), 2 if deferred else int(case not in ("local_next", "recheck")))
                if deferred:
                    self.assertGreater(reviews[1].seq, reviews[0].seq)
                    self.assertEqual(reviews[1].at - reviews[0].at, ScreenObserver.NAV_REVIEW)
                    self.assertEqual(reviews[1].duplicates, 0)
                self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])

    async def test_shifted_next_records_only_the_acknowledged_device_points(self):
        self.log.trace_selection = True
        self.log.usage = {}
        self.assertEqual(await self.neutral_play((735, 940), tool("finish"), runs=1), 1)
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=794, y=2256))
        self.assertEqual(self.log.usage["1"], dict(neutral_from_x=270, neutral_from_y=1122,
                                                 neutral_to_x=397, neutral_to_y=1128, neutral_next_seq=11))
        self.memory.count.assert_any_call("neutral_next_returned")
        self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])
        self.memory.learn.assert_called_once()

    async def test_shifted_next_cannot_move_again_while_pending(self):
        self.log.counts = {}
        with self.assertRaisesRegex(NavigationIncomplete, "續頁"):
            await self.neutral_play((735, 940), live=(760, 940))
        self.assertEqual(self.log.counts["nav_next_point"], 1)
        self.assertEqual(self.phone.act.call_count, 3)
        self.assertFalse(any(e.get("returned") for e in self.events))

    async def test_followup_menu_rejection_is_not_a_point_failure(self):
        self.log.counts = {}
        with self.assertRaisesRegex(NavigationIncomplete, "續頁"):
            await self.neutral_play(True, menu_result="reject_changed")
        self.assertEqual(self.log.counts["nav_next_changed"], 1)
        self.assertNotIn("nav_next_point", self.log.counts)
        self.assertEqual(self.phone.act.call_count, 3)

    async def test_followup_gap_uses_first_accepted_frame_without_retrying(self):
        self.log.trace_selection, self.log.round = True, "1"
        self.log.counts, self.log.usage = {}, {}
        request = self.route.request

        def slow_request(*args):
            proposal = request(*args)
            if proposal and self.route.menu_session.neutral_return:
                self.now += .6
            return proposal

        with patch.object(self.route, "request", side_effect=slow_request), self.assertRaisesRegex(NavigationIncomplete, "續頁"):
            await self.neutral_play(True, runs=1)
        self.assertEqual(self.log.counts["nav_next_gap"], 1)
        self.assertEqual(self.log.usage["1"]["neutral_request_ms"], 600)
        self.assertEqual(self.log.usage["1"]["neutral_frame_ms"], 850)
        self.assertEqual(self.phone.act.call_count, 3)

    async def delayed_followup(self, failure=None):
        from drapo.stream import VideoLost
        from drapo.stream_menu import ScreenObserver

        self.log.counts, self.log.trace_selection = {}, False
        request, get = self.route.request, self.get
        captured = None
        injected = False

        def slow_request(*args):
            nonlocal captured, injected
            proposal = request(*args)
            session = self.route.menu_session
            if (not injected and proposal and session.neutral_return and session.review_source == "local"
                    and session.learned and session.learned.choice == "tap" and self.phone.act.call_count == 3):
                injected = True
                captured = self.now
                self.now += 1.23
            return proposal

        async def delayed(number, timeout):
            nonlocal captured
            if captured is None:
                return await get(number, timeout)
            at, captured = captured + 1.20, None
            if failure == "reconnect":
                raise VideoLost()
            if failure == "page":
                self.frame.image[400:460] ^= 255
            if failure == "animation":
                self.frame.image[400:405, 200:205] ^= 255
            if failure == "identity":
                self.identity.owns.return_value = False
            if failure == "second_gap":
                self.now += .30
            self.number += 1
            return self.number, self.frame.image, at - (.4 if failure == "rejected" else 0)

        async def reopen():
            return self

        def indicators(image):
            hud = injected and ((failure == "source_hud" and image is self.route.menu_session.frames[-1].image)
                                or (failure == "hud" and image is self.frame.image))
            return dict(sp_label=int(hud), cpu_seats=0)

        def checked(window, *args, **kwargs):
            result = original(window, *args, **kwargs)
            if result == "confirmed" and not kwargs.get("returning"):
                self.rechecked_span = window.items[-1].at - window.items[0].at
            return result

        live = (760, 940) if failure == "point" else (735, 940)
        answer = tool("stop" if failure == "reconnect" else "finish")
        original = ScreenObserver.menu_check
        with (patch.object(self, "get", delayed), patch.object(self.route, "request", side_effect=slow_request),
              patch("drapo.skills.SkillReader.battle_indicators", side_effect=indicators),
              patch("portal.vmos_hud.menu_header", return_value=True)):
            return await self.neutral_play((735, 940), answer, runs=1, live=live, reopen=reopen,
                                           menu_result=checked)

    async def test_frame_received_during_local_review_needs_a_new_stable_window(self):
        self.assertEqual(await self.delayed_followup(), 1)
        self.assertEqual(self.log.counts["nav_next_rechecked"], 1)
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=794, y=2256))
        self.assertGreaterEqual(self.rechecked_span, .75)

    async def test_local_review_allows_small_animation_after_new_stable_window(self):
        self.assertEqual(await self.delayed_followup("animation"), 1)
        self.assertEqual(self.log.counts["nav_next_rechecked"], 1)
        self.assertGreaterEqual(self.rechecked_span, .75)
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=794, y=2256))

    async def test_local_gap_cannot_survive_a_second_break_or_changed_target(self):
        reasons = dict(page="changed", identity="identity", hud="hud", source_hud="hud", point="point")
        for failure in (*reasons, "rejected", "second_gap", "reconnect"):
            with self.subTest(failure=failure):
                self.frame.image.fill(0)
                self.select(self.route.quest)
                with self.assertRaises(NavigationIncomplete):
                    await self.delayed_followup(failure)
                self.assertEqual(self.phone.act.call_count, 3)
                self.assertNotIn("nav_next_rechecked", self.log.counts)
                if failure in reasons:
                    self.assertEqual(self.log.counts["nav_next_" + reasons[failure]], 1)
                if failure == "reconnect":
                    self.assertEqual([e["reconnect"] for e in self.events if "reconnect" in e], [1])
                    self.assertEqual(self.neutral_model.call_count, 3)

    async def test_neutral_stops_on_repeated_wait_without_resending(self):
        with self.assertRaisesRegex(NavigationIncomplete, "沒有進展"):
            await self.neutral_play(True, tool("wait"), tool("wait"), tool("wait"))
        self.assertEqual(self.phone.act.call_count, 4)
        self.assertEqual(self.events[-1]["completed"], 0)
        self.assertTrue(any(e.get("outcome_unknown") for e in self.events))

    async def test_unfamiliar_results_require_verified_hand_and_same_locked_target(self):
        from drapo.vision_agent import SPLIT_RESULTS_GOAL

        self.recording, self.error = (10., 175), None
        self.log.trace_selection, self.log.round = True, "1"
        self.log.counts = {}
        tap = RecoveryDecision("tap", None, None, None, points=(745, 933), target="次へ",
                               target_box=(605, 915, 858, 967), retry_box=(142, 915, 395, 967),
                               state="results_with_retry", intent="return_only", level_progress=True)
        point = (735, 940)
        advance = self.advance

        def act(action, **kwargs):
            self.last = self.frame.image, self.now
            ack = advance(action, **kwargs)
            self.phone.sequence = ack["seq"]
            return ack

        self.advance = act
        for case in ("return", "changed", "unsafe", "not_played", "rescan", "win"):
            self.select(self.route.quest)
            self.frame.image.fill(0)
            result = (tool("stop") if case == "not_played" else tool("rescan") if case == "rescan"
                      else replace(tap, win_box=(30, 50, 130, 220)) if case == "win" else tap)
            with (self.subTest(case=case), patch("portal.vmos_route.reward_panel", return_value=False),
                  patch("portal.vmos_hud.battle_hud",
                        side_effect=lambda _: case == "unsafe" and self.phone.act.call_count == 3),
                  patch("portal.vmos_route.split_next", return_value=({}, point)) as lookup,
                  patch("portal.result_return.safe_split_result", return_value=True),
                  patch("portal.settlement.split_tap_point",
                        side_effect=[point, None if case == "changed" else point]) as check,
                  patch("portal.settlement.confirm_neutral_next") as teach):
                task = self.neutral_play(True, tool("finish"), runs=1, result=result, played=case != "not_played")
                if case == "return":
                    self.assertEqual(await task, 1)
                    self.assertEqual(self.phone.act.call_count, 3)
                    self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=794, y=2256))
                    self.assertTrue(next(e["outcome_unknown"] for e in self.events if e.get("returned")))
                    self.assertFalse(any("victory" in e or "defeat" in e for e in self.events))
                    self.assertEqual(check.call_count, 2)
                    self.assertTrue(all(c.args[-1] is tap for c in check.call_args_list))
                else:
                    with self.assertRaises(NavigationIncomplete):
                        await task
                    self.assertFalse(any(e.get("returned") for e in self.events))
                    self.assertEqual(sum(e.get("navigation") == "tap" for e in self.events), 1)
                if case == "not_played":
                    lookup.assert_not_called()
                else:
                    self.assertEqual(self.neutral_model.call_args_list[1].kwargs["goal"], SPLIT_RESULTS_GOAL)
                    observations = self.neutral_model.call_args_list[1].args[0]
                    self.assertEqual(len(observations), 1)
                    self.assertFalse(observations[0].image[:96].any())
                    self.assertFalse(observations[0].image[1176:].any())
                teach.assert_not_called()

    async def test_alternate_next_cannot_arm_a_second_tap(self):
        with (patch("portal.vmos_route.reward_panel", return_value=True),
              patch("portal.vmos_route.seen", return_value=False),
              patch("portal.vmos_route.alternate_next", return_value=({}, (500, 935))),
              patch("portal.settlement.alternate_tap_matches", return_value=True)):
            self.assertEqual(await self.neutral_play(True, tool("finish")), 1)
        self.assertEqual(self.phone.act.call_count, 3)
        self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])
        self.assertFalse(any("victory" in e or "defeat" in e for e in self.events))

    async def test_alternate_teacher_only_credits_same_connection_direct_return(self):
        from dataclasses import replace

        original = self.get
        tap = RecoveryDecision("tap", None, None, None, points=(735, 940), target="次へ",
                               target_box=(610, 919, 860, 960), state="results_with_retry")
        row = {"template": b"pair"}
        for case in ("direct", "reconnect", "wrong_source", "replay"):
            with self.subTest(case=case):
                self.select(self.route.quest)
                self.frame.image.fill(0)
                self.log.round = "1"
                interrupted = False

                async def stream(number, timeout):
                    nonlocal interrupted
                    if self.phone.act.call_count == 3 and not interrupted:
                        interrupted = True
                        if case == "reconnect":
                            raise asyncio.TimeoutError()
                        session = self.route.menu_session
                        if case == "wrong_source":
                            session.pending = replace(session.pending, source="loss_return")
                        if case == "replay":
                            session.pending = replace(session.pending, replay=("wrong",))
                    return await original(number, timeout)

                async def reopen():
                    return self

                with (patch.object(self, "get", stream),
                      patch("portal.vmos_route.reward_panel", return_value=True),
                      patch("portal.vmos_route.seen", return_value=False),
                      patch("portal.vmos_route.alternate_next", return_value=({}, tap.points)),
                      patch("portal.vmos_route.alternate_teacher", return_value=("key", tap, row)),
                      patch("portal.vmos_route.taught_alternate", return_value=False),
                      patch("portal.settlement.alternate_tap_matches", return_value=True),
                      patch("portal.settlement.confirm_neutral_next") as confirm):
                    self.assertEqual(await self.neutral_play(True, tool("finish"), runs=1, result=tap, reopen=reopen), 1)
                self.assertEqual(self.phone.act.call_count, 3)
                self.assertTrue(next(e for e in self.events if "returned" in e)["outcome_unknown"])
                if case == "direct":
                    confirm.assert_called_once()
                    self.assertEqual(confirm.call_args.args[2:4], ("key", "model"))
                    self.assertIs(confirm.call_args.kwargs["row"], row)
                else:
                    confirm.assert_not_called()

    async def test_neutral_never_sends_a_model_followup(self):
        with self.assertRaisesRegex(NavigationIncomplete, "續頁"):
            await self.neutral_play(False, tool("tap", 500, 935))
        self.assertEqual(self.phone.act.call_count, 3)

    async def test_two_rounds_with_clear_banner_without_card_confirmation(self):
        self.enterContext(patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="confirmed"))
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        def read(_):
            playing = self.phone.act.call_count in (1, 4)
            reader.detail["marker"] = .92 if playing else .61 if self.route.menu_session.win_confirmed else 0
            return hand if playing else None
        reader.read.side_effect = read
        reader.played.return_value = False
        self.route.outcome = Mock(side_effect=AssertionError("local clear check"))
        answers = [tool("tap", 500, 300), win_tap(300, 300), tool("victory")] * 2
        with patch("drapo.vision_agent.recover", side_effect=answers) as model:
            self.assertEqual(await self.run_stream(runs=2, reader=reader, limit=8, idle=1, act=self.advance), 2)
        self.assertEqual([c.kwargs["phase"] for c in model.call_args_list], ["event_run", "results", "results"] * 2)
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list], ["tap", "swipe", "tap"] * 2)
        self.assertEqual([e["results"] for e in self.events if "returned" in e], [1, 2])

    async def test_hand_after_confirmed_win_tap_blocks_victory(self):
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        reader.read.side_effect = lambda _: hand if self.phone.act.called else None
        with (patch("drapo.vision_agent.recover", side_effect=[tool("finish"), win_tap()]),
              self.assertRaisesRegex(NavigationIncomplete, "手牌")):
            await self.run_stream(reader=reader, act=self.advance)
        self.phone.act.assert_called_once()
        self.assertFalse(any("victory" in e for e in self.events))

    async def test_hand_interrupts_slow_results_tap_without_a_false_win(self):
        started, release = Event(), Event()
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        reader = Mock(detail={})
        reader.played.return_value = False

        def read(_):
            if started.is_set() and not release.is_set():
                release.set()
                reader.detail["marker"] = .92
                return hand
            reader.detail["marker"] = 0
            return hand if self.number == 1 else None

        def recover(*args, **kwargs):
            self.assertEqual(kwargs["phase"], "results")
            if started.is_set():
                return tool("stop")
            started.set()
            release.wait(2)
            return tool("tap", 500, 900)

        reader.read.side_effect = read
        with patch("drapo.vision_agent.recover", side_effect=recover), self.assertRaises(NavigationIncomplete):
            await self.run_stream(reader=reader)
        self.assertTrue(release.is_set())
        self.phone.act.assert_not_called()
        self.assertEqual(self.events[-1]["completed"], 0)


class BattleObservationTests(OfflineStream, SimpleTestCase):
    async def test_three_rounds_send_only_entry_and_settled_results(self):
        self.enterContext(patch("drapo.stream_menu.ScreenObserver.menu_check", return_value="confirmed"))
        from .screen_log import ScreenLog

        meter = ScreenLog(None, "")
        self.log.battle_tick.side_effect = meter.battle_tick
        self.log.decision.side_effect = meter.decision
        self.memory.wait_for.return_value = None
        original = self.get
        start = None

        async def animate(*args):
            nonlocal start
            if (number := self.events[-1].get("round_start")) and str(number) != meter.round:
                meter.start_round(number)
                start = None
            elif self.events[-1].get("entered_battle"):
                if start is None:
                    start = self.number
                self.frame.image[450:800] = 180 if self.number - start >= 12 else (self.number % 2) * 80
            return await original(*args)

        self.get = animate
        with patch("drapo.vision_agent.recover", side_effect=[tool("finish"), win_tap(), tool("victory")] * 3) as model:
            self.assertEqual(await self.run_stream(runs=3, act=self.advance), 3)
        self.assertEqual(model.call_count, 9)
        for n in ("1", "2", "3"):
            row = meter.snapshot()[n]
            self.assertEqual((row["navigation"], row["outcome"], row.get("wait", 0)), (1, 2, 0))
            self.assertEqual((row["images_sent"], row["images_repeated"]), (3, 0))
            self.assertGreaterEqual(row["local_observe_ms"], 3000)
            self.assertGreater(row["battle_ms"], row["local_observe_ms"])

    async def test_animated_wait_rechecks_only_when_new_control_settles(self):
        original = self.get
        self.memory.wait_for.return_value = None
        settled = []

        async def animate(*args):
            if model.call_count >= 2:
                if self.now < 17:
                    self.frame.image[500:700] = (self.number % 2) * 80
                else:
                    self.frame.image[500:700] = 220
                    settled.append(self.number)
            return await original(*args)

        self.get = animate
        answers = [tool("finish"), RecoveryDecision("wait", None, None, None, ms=60000), tool("victory")]
        with patch("drapo.vision_agent.recover", side_effect=answers) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.assertFalse(any("victory" in e for e in self.events))
        self.assertGreaterEqual(len(settled), 4)
        self.assertEqual(model.call_count, 3)
        self.assertLess(self.now, 21)
        self.phone.act.assert_not_called()

    def test_continuous_motion_and_stale_wait_have_a_review_without_a_busy_loop(self):
        from drapo.stream_menu import BattleObserver

        for animate in (True, False):
            observer = BattleObserver()
            session = self.route.menu_session
            session.progress()
            self.memory.wait_for.return_value = (("results", "motion", "wait", "hand"), 500)
            reviews = []
            for i in range(130):
                at = i / 2
                frame = SimpleNamespace(at=at, pixels=np.full((193, 108, 3), 220 if animate and i % 2 else 0, np.uint8))
                if observer.ready(frame, session, self.memory):
                    reviews.append(at)
                    session.wait_until = at + 5
            self.assertEqual(reviews, [30.5, 61] if animate else [1, 31, 61])

    def test_learned_and_model_requested_duration_survive_continuous_motion(self):
        from drapo.stream_menu import BattleObserver

        for learned, requested in ((15000, 5), (500, 45)):
            observer = BattleObserver()
            session = self.route.menu_session
            session.progress()
            session.wait_until = requested
            self.memory.wait_for.return_value = (("results", "motion", "wait", "hand"), learned)
            for i in range(46):
                frame = SimpleNamespace(at=i, pixels=np.full((193, 108, 3), 100 * (i % 2), np.uint8))
                self.assertEqual(observer.ready(frame, session, self.memory), i == 45)
