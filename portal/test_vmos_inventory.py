"""Offline Jev navigation with real deck slot detection, input checks and data extraction."""
from threading import Event
from time import monotonic
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from drapo.jev import Box, Decision
from drapo.registration import Unrecognized
from drapo.strategies import SKILL_NAMES
from drapo.vision_agent import RecoveryDecision
from .menus import UnsafeMenu
from .test_vmos_navigation import Phone, decision, screen
from .vmos_visit import StaleTap, VmosVisit


def deck(thumb, *rows):
    image = screen()
    image[103:131, 34:111, 2] = 240
    image[thumb-5:thumb+6, 527:534, 0] = 240
    for y in rows:
        image[y+21:y+48, 401:476:3] = 240
    return image


def sp_page():
    image = screen()
    image[163:191, 28:105, 2] = 240
    return image


def replay(*pages):
    # Each model observation is independently re-captured before acting.
    frames = []
    for image in pages:
        image = image.copy()
        for x, y in ((234, 1138), (120, 777), (52, 1139), (310, 650)):
            image[y-2:y+2, x-10:x+10] = 128
        frames.extend((image, image.copy()))
    return Phone(*frames)


class InventoryTest(SimpleTestCase):
    def visit(self, *pages, route="cards deck scroll scroll home cards sp home done"):
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        visit = VmosVisit(Mock(), Mock())
        visit.phone = replay(screen(), screen(), deck(355, 339, 536, 668, 799, 931), *pages)
        visit.sequence, visit.guard = None, Event()
        visit.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
        visit.memory, visit.pause = Mock(), Mock()
        visit.deck, visit.sp = [], None
        answers = dict(cards=decision("cards", (234, 1138)), deck=decision("deck", (120, 777)),
                       scroll=Decision("scroll", .99, .99, Box(.1, .3, .8, .85, .99)),
                       home=decision("home", (52, 1139)), sp=decision("sp", (310, 650)),
                       done=decision("done"))

        actions = iter(route.split())

        def menu(image, *, options, **kwargs):
            key = next(actions)
            self.assertIn(key, options)
            return answers[key]

        self.read = self.enterContext(patch("portal.vmos_visit.read_menu", side_effect=menu))
        return visit

    def test_one_decision_per_frame_reads_all_cards_and_sp_and_keeps_final_home(self):
        visit = self.visit(deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           screen(), screen(), sp_page(), screen(banner=122))
        visit.remember(visit.capture())
        visit.inventory()
        actions = ["cards", "deck", "scroll", "scroll", "home", "cards", "sp", "home", "done"]
        self.assertEqual([set(c.kwargs["options"]) for c in self.read.call_args_list], [
            {"cards", "deck", "sp"}, {"cards", "deck", "sp"}, {"scroll"}, {"scroll"},
            {"sp", "home"}, {"cards", "sp"}, {"cards", "sp"}, {"home"}, {"done"},
        ])
        self.assertIn("Special is grey", self.read.call_args_list[0].kwargs["options"]["cards"][0])
        self.assertEqual([c.kwargs["last_action"] for c in self.read.call_args_list], [None, *actions[:-1]])
        swipe = dict(op="swipe", x=486, y=1842, x2=486, y2=1194, ms=1400)
        self.assertEqual(visit.phone.actions, [
            (2, dict(op="tap", x=468, y=2276)), (5, dict(op="tap", x=240, y=1554)),
            (8, swipe), (11, swipe), (14, dict(op="tap", x=104, y=2278)),
            (17, dict(op="tap", x=468, y=2276)), (20, dict(op="tap", x=620, y=1300)),
            (23, dict(op="tap", x=104, y=2278)),
        ])
        self.assertEqual(visit.memory.record.call_args_list, [
            call("home", "cards", "cards"), call("cards", "deck", "deck"),
            call("deck", "scroll", "deck"), call("deck", "scroll", "deck"),
            call("deck", "home", "home"), call("home", "cards", "cards"),
            call("cards", "sp", "sp"), call("sp", "home", "home"),
        ])
        self.assertEqual(visit._home_frame.seq, 26)
        self.assertEqual(visit.images[0][510, 0, 0], 122)
        visit.read_home = Mock(return_value={"stp": 24})
        with patch("portal.game.read_rows", side_effect=lambda rows, **kw:
                   list(SKILL_NAMES.values()) if len(rows) == 5 else ["魔女(SS)"] * len(rows)):
            data = visit.read()
        self.assertEqual([slot["name"] for slot in data["deck"]["slots"]], ["魔女"] * 13)
        self.assertEqual([slot["id"] for slot in data["sp"]["slots"]], list(SKILL_NAMES))

    @patch.dict("os.environ", DRAPO_MENU_NAVIGATION="off")
    def test_disabled_shortcuts_keep_the_deck_first_home_route(self):
        visit = self.visit(deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           screen(), screen(), sp_page(), screen())
        visit.inventory()
        choices = [set(c.kwargs["options"]) for c in self.read.call_args_list]
        self.assertEqual(choices[1], {"cards", "deck"})
        self.assertEqual(choices[4], {"home"})
        self.assertIsNotNone(visit.sp)

    def test_unchanged_deck_after_swipe_is_not_learned_or_swiped_again(self):
        visit = self.visit(deck(355, 339, 536, 668, 799, 931))
        with self.assertRaisesRegex(Unrecognized, "新的主卡位置"):
            visit.inventory()
        self.assertEqual(len(visit.phone.actions), 3)
        self.assertEqual(len(visit.deck), 1)
        self.assertEqual(visit.memory.record.call_args_list, [
            call("home", "cards", "cards"), call("cards", "deck", "deck"),
        ])

    def test_wait_is_bounded_and_does_not_confirm_or_repeat_a_tap(self):
        visit = self.visit(screen())
        self.read.side_effect = [decision("cards", (234, 1138))] + [decision("wait")] * 3
        now = start = monotonic()
        visit.args = Mock(vmos_until=start + 60)

        def pause(_):
            nonlocal now
            now += 20

        visit.pause = pause
        with patch("portal.vmos_inventory.monotonic", side_effect=lambda: now), \
                self.assertRaisesRegex(Unrecognized, "仍在切換"):
            visit.inventory()
        self.assertAlmostEqual(now - start, 60)
        self.assertEqual(len(visit.phone.actions), 1)
        visit.memory.record.assert_not_called()

    def test_sp_first_then_direct_deck_shortcut_without_home_detour(self):
        visit = self.visit(route="cards sp deck scroll scroll home done")
        visit.phone = replay(screen(), screen(), sp_page(), deck(355, 339, 536, 668, 799, 931),
                             deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936), screen())
        visit.inventory()
        self.assertEqual(visit.seen_slots, set(range(13)))
        self.assertEqual(visit._home_frame.seq, 20)
        self.assertIsNotNone(visit.sp)
        self.assertEqual(set(self.read.call_args_list[2].kwargs["options"]), {"deck", "home"})
        self.assertIn(call("sp", "deck", "deck"), visit.memory.record.call_args_list)

    def test_direct_deck_to_sp_shortcut_skips_already_met_goals(self):
        visit = self.visit(deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           sp_page(), screen(), route="cards deck scroll scroll sp home done")
        visit.inventory()
        self.assertEqual(len(visit.phone.actions), 6)
        self.assertIn(call("deck", "sp", "sp"), visit.memory.record.call_args_list)
        self.assertEqual(set(self.read.call_args.kwargs["options"]), {"done"})

    def test_cards_that_opens_the_deck_directly_skips_management_page(self):
        visit = self.visit(route="cards scroll scroll sp home done")
        visit.phone = replay(screen(), deck(355, 339, 536, 668, 799, 931),
                             deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                             sp_page(), screen())
        visit.inventory()
        self.assertEqual(visit.memory.record.call_args_list[0], call("home", "cards", "deck"))
        self.assertEqual(visit.seen_slots, set(range(13)))
        self.assertEqual(len(visit.phone.actions), 5)

    def test_notice_after_cards_resumes_sync_and_only_teaches_the_verified_path(self):
        visit = self.visit(deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           sp_page(), screen(), route="cards deck scroll scroll sp home done")
        notice = screen(banner=78)
        notice[595:605, 260:280] = 225
        frames = list(visit.phone.frames)
        visit.phone = Phone(*frames[:2], notice, notice, notice, frames[2], *frames[2:])
        read = self.read.side_effect
        self.read.side_effect = lambda image, **kw: (
            decision("unknown") if image[615, 266, 0] == 78 else read(image, **kw))
        rows = [dict(text="お知らせ", x=230, y=500, w=80, h=20, confidence=.98),
                dict(text="閉じる", x=245, y=585, w=50, h=30, confidence=.98)]
        close = RecoveryDecision("tap", None, None, None, points=(500, 500))
        with patch("portal.vmos_unknown.recognize", return_value=rows), \
                patch("drapo.vision_agent.recover", side_effect=[close, decision("finish")]) as recover:
            visit.inventory()
        self.assertEqual(recover.call_count, 2)
        self.assertEqual(visit.phone.actions[1][1], dict(op="tap", x=540, y=1200))
        self.assertEqual(visit.seen_slots, set(range(13)))
        self.assertNotIn(call("home", "cards", "cards"), visit.memory.record.call_args_list)
        visit.memory.learn.assert_called_once()
        self.assertEqual(visit.memory.learn.call_args.args[2:], ("tap", "cards"))

    def test_last_slot_does_not_hide_a_gap_and_reverse_scroll_fills_it(self):
        visit = self.visit(deck(706, 401, 533, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           deck(706, 401, 533, 664, 796, 928), sp_page(), screen(),
                           route="cards deck scroll scroll scroll sp home done")
        visit.inventory()
        self.assertEqual(visit.seen_slots, set(range(13)))
        swipe = visit.phone.actions[4][1]
        self.assertLess(swipe["y"], swipe["y2"])

    def test_deck_switch_during_scroll_cannot_merge_different_decks(self):
        changed = deck(706, 401, 533, 664, 796, 928)
        changed[103:131, 34:111, 2] = 0
        changed[103:131, 136:213, 2] = 240
        visit = self.visit(changed)
        with self.assertRaisesRegex(Unrecognized, "主卡組編號已改變"):
            visit.inventory()
        self.assertEqual(len(visit.deck), 1)
        self.assertEqual(len(visit.phone.actions), 3)
        self.assertNotIn(call("deck", "scroll", "deck"), visit.memory.record.call_args_list)

    def test_unmoved_lobby_never_resends_cards(self):
        visit = self.visit(route="cards cards")
        with self.assertRaisesRegex(Unrecognized, "沒有重送"):
            visit.inventory()
        self.assertEqual(len(visit.phone.actions), 1)
        visit.memory.record.assert_not_called()

    def test_disappearing_button_vetoes_the_model_target(self):
        visit = self.visit()
        first, fresh = next(visit.phone.frames), next(visit.phone.frames)
        fresh[1120:1160, 208:260] = 0
        visit.phone = Phone(first, fresh)
        with self.assertRaisesRegex(Unrecognized, "裝備畫面已變更"):
            visit.inventory()
        self.assertFalse(visit.phone.actions)
        visit.memory.record.assert_not_called()

    def test_inventory_reads_through_dimmed_frame_after_agent_tap(self):
        from drapo.vision_agent import RecoveryDecision

        visit = self.visit()
        dim = screen(banner=100) // 5
        visit.phone = Phone(screen(), screen(), screen(), dim, screen(banner=140))
        self.read.side_effect = [decision("unknown"), decision("unknown")]
        tap = RecoveryDecision("tap", None, None, None, points=(500, 500))
        with patch("drapo.vision_agent.recover", side_effect=[tap, decision("wait"), decision("finish")]) as agent:
            for _ in range(4):
                visit.menu(visit.capture(), goal="View the equipped main deck.", options={})
        self.assertEqual(len(visit.phone.actions), 1)
        self.assertEqual(agent.call_count, 3)
        self.assertEqual(agent.call_args_list[1].args[0][-1].image[600, 0, 0], 20)
        visit.identity.owns.assert_not_called()

    def test_queued_scroll_rechecks_age_immediately_before_input(self):
        visit = self.visit(deck(706, 401, 533, 664, 796, 928))
        send = visit.phone.act
        delays = iter((12, visit.menu_max_age + 1))

        def queued(action, *, frame, before_input):
            if action["op"] == "swipe":
                frame.captured -= next(delays)
            return send(action, frame=frame, before_input=before_input)

        visit.phone.act = queued
        with self.assertRaises(StaleTap):
            visit.inventory()
        self.assertEqual(len(visit.phone.actions), 3)
        self.assertEqual(visit.phone.actions[-1][1]["op"], "swipe")

    def test_unacknowledged_input_is_not_repeated_or_learned(self):
        visit = self.visit()
        visit.phone.act = Mock(return_value={})
        with self.assertRaises(UnsafeMenu):
            visit.inventory()
        visit.phone.act.assert_called_once()
        visit.memory.record.assert_not_called()
