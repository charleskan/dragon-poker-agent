"""Offline Jev navigation with real deck slot detection, input checks and data extraction."""
from threading import Event
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from drapo.jev import Box, Decision
from drapo.registration import Unrecognized
from drapo.strategies import SKILL_NAMES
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


class InventoryTest(SimpleTestCase):
    def visit(self, *pages):
        visit = VmosVisit(Mock(), Mock())
        visit.phone = Phone(screen(), screen(), deck(355, 339, 536, 668, 799, 931), *pages)
        visit.sequence, visit.guard = None, Event()
        visit.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
        visit.memory, visit.pause = Mock(), Mock()
        visit.deck, visit.sp = [], None
        answers = dict(cards=decision("cards", (234, 1138)), deck=decision("deck", (120, 777)),
                       scroll=Decision("scroll", .99, .99, Box(.1, .3, .8, .85, .99)),
                       home=decision("home", (52, 1139)), sp=decision("sp", (310, 650)),
                       done=decision("done"))

        def menu(image, *, options, **kwargs):
            key, = options
            return answers[key]

        self.read = self.enterContext(patch("portal.vmos_visit.read_menu", side_effect=menu))
        return visit

    def test_one_decision_per_frame_reads_all_cards_and_sp_and_keeps_final_home(self):
        sp = screen()
        sp[163:191, 28:105, 2] = 240
        visit = self.visit(deck(706, 401, 533, 664, 796, 928), deck(1050, 410, 541, 673, 805, 936),
                           screen(), screen(), sp, screen(banner=122))
        visit.remember(visit.capture())
        visit.inventory()
        actions = ["cards", "deck", "scroll", "scroll", "home", "cards", "sp", "home", "done"]
        self.assertEqual([list(c.kwargs["options"]) for c in self.read.call_args_list], [[a] for a in actions])
        self.assertEqual([c.kwargs["last_action"] for c in self.read.call_args_list], [None, *actions[:-1]])
        swipe = dict(op="swipe", x=486, y=1842, x2=486, y2=1194, ms=1400)
        self.assertEqual(visit.phone.actions, [
            (1, dict(op="tap", x=468, y=2276)), (3, dict(op="tap", x=240, y=1554)),
            (5, swipe), (7, swipe), (9, dict(op="tap", x=104, y=2278)),
            (11, dict(op="tap", x=468, y=2276)), (13, dict(op="tap", x=620, y=1300)),
            (15, dict(op="tap", x=104, y=2278)),
        ])
        self.assertEqual(visit.memory.record.call_args_list, [
            call("home", "cards", "cards"), call("cards", "deck", "deck"),
            call("deck", "scroll", "deck"), call("deck", "scroll", "deck"),
            call("deck", "home", "home"), call("home", "cards", "cards"),
            call("cards", "sp", "sp"), call("sp", "home", "home"),
        ])
        self.assertEqual(visit._home_frame.seq, 17)
        self.assertEqual(visit.images[0][510, 0, 0], 122)
        visit.read_home = Mock(return_value={"stp": 24})
        with patch("portal.game.read_rows", side_effect=lambda rows, **kw:
                   list(SKILL_NAMES.values()) if len(rows) == 5 else ["魔女(SS)"] * len(rows)):
            data = visit.read()
        self.assertEqual([slot["name"] for slot in data["deck"]["slots"]], ["魔女"] * 13)
        self.assertEqual([slot["id"] for slot in data["sp"]["slots"]], list(SKILL_NAMES))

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
        with patch("portal.vmos_inventory.monotonic", side_effect=[0, 0, 0, 0, 8, 16, 21]), \
                self.assertRaisesRegex(Unrecognized, "仍在切換"):
            visit.inventory()
        self.assertEqual(len(visit.phone.actions), 1)
        visit.memory.record.assert_not_called()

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
