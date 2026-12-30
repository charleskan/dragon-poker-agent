from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from drapo.vision import Board, HAND_X, Reader, hand_motion


class PlayedTests(TestCase):
    def setUp(self):
        self.reader = Reader.__new__(Reader)
        self.reader.detail = {}
        self.reader.rank = Mock(side_effect=self.rank)
        self.board = Board((2, 3, 4), (11, 10, 6, 3), 737, .97)
        self.frame = np.zeros((1136, 640, 3), np.uint8)
        self.hand = list(self.board.hand)
        self.field = {96: 2, 224: 4, 160: 2, 288: 3, 416: 4, 544: 3}

    def rank(self, pixels, x, y, size, dy):
        value = self.hand[HAND_X.index(x)] if y == 392 else self.field.get(x, 9)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, tuple) else (value, .79, .041)

    def test_hand_motion_aligns_each_card_body_and_excludes_selected_from_median(self):
        prior = self.board
        current = Board(prior.field, prior.hand, prior.y + 8, .96)
        last = self.frame.copy()
        for x, color in zip(HAND_X, (20, (255, 0, 0), 70, 50)):
            self.frame[prior.y+50:prior.y+155, x-90:x+15] = color
            last[current.y+50:current.y+155, x-90:x+15] = color
        self.assertEqual(hand_motion(self.frame, prior, last, current, 2), [0, 0])
        last.fill(0)
        self.assertEqual(hand_motion(self.frame, prior, last, current, 2), [85, 50])
        self.assertIsNone(hand_motion(self.frame, prior, last[:-1], current, 2))
        self.assertIsNone(hand_motion(self.frame, prior, self.frame, current, 2))

    def check(self, confirmed, stage, calls, slot, others, field):
        for sampled in (False, True):
            self.reader.detail.clear()
            self.reader.rank.reset_mock()
            observation = {}
            args = {"observation": observation} if sampled else {}
            self.assertIs(self.reader.played(self.frame, self.board, 4, **args), confirmed)
            self.assertEqual(self.reader.detail, {"confirmation_stage": stage})
            if sampled:
                self.assertEqual(observation, dict(slot=slot, others=others, field=field))
                positions = [c.args[1:3] for c in self.reader.rank.call_args_list]
                self.assertEqual(len(positions), len(set(positions)))
            else:
                self.assertEqual(self.reader.rank.call_count, calls)

    def test_bright_slot_stays_rejected_even_with_complete_field(self):
        self.frame.fill(255)
        self.check(False, 1, 0, "same", True, True)
        self.hand[3] = (3, .789, .1)
        self.check(False, 1, 0, "unknown", True, True)

    def test_unreadable_neighbor_and_proven_mismatch_are_distinct(self):
        self.hand[1] = (10, .9, .040)
        self.hand[3] = 5
        self.check(False, 2, 2, "other", None, True)
        self.hand[2] = 12
        self.check(False, 2, 2, "other", False, True)

    def test_both_field_layouts_preserve_multiplicity_and_short_circuit(self):
        self.hand[3] = (3, .9, .04)
        self.check(True, 3, 12, "unknown", True, True)
        self.field[544] = 8
        self.check(False, 4, 12, "unknown", True, False)
        self.field[288] = 8
        self.check(False, 3, 12, "unknown", True, False)
        self.field.update({352: 3, 480: 3})
        self.check(True, 3, 8, "unknown", True, True)

    def test_only_extra_read_errors_are_ignored(self):
        self.hand[3] = ValueError()
        observation = {}
        self.assertTrue(self.reader.played(self.frame, self.board, 4, observation=observation))
        self.assertEqual(observation, {})
        self.hand[0] = ValueError()
        with self.assertRaises(ValueError):
            self.reader.played(self.frame, self.board, 4, observation=observation)
        self.frame.fill(255)
        self.assertFalse(self.reader.played(self.frame, self.board, 4, observation=observation))
        self.assertEqual(self.reader.detail["confirmation_stage"], 1)
        self.assertEqual(observation, {})
