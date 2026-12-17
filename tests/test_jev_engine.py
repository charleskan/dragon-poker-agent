"""One Jev round using real Screen checks, synthetic pixels and scripted decisions."""
from dataclasses import replace
from threading import Event
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.jev_engine import JevUnavailableBeforeInput, run_round
from drapo.registration import Unrecognized


BUTTON = Box(.30, .55, .70, .62, .99)
CARD = Box(.10, .72, .31, .89, .99)
LIST = Box(.10, .16, .90, .90, .99)


def answer(choice, **changes):
    box = {"play": CARD, "scroll": LIST}.get(choice, BUTTON)
    if choice in ("wait", "stop", "between", "clear", "returned"):
        box = None
    return replace(Decision(choice, .99, .99, box), **changes)


class Replay:
    def __init__(self, *steps):
        self.steps = iter((*steps, "stop"))
        self.stop, self.finish = Event(), Event()
        self.stop.wait = lambda timeout: self.stop.is_set()
        self.seq = 0
        self.events, self.queries, self.actions = [], [], []
        self.pixels = np.full((1200, 540, 3), 30, np.uint8)
        self.pixels[::4] = 115
        self.pixels[43:63, 18:126] = 173  # Synthetic V08 name strip, private to the phone.
        self.identity = Mock()
        self.identity.owns.side_effect = lambda image: image[52, 60, 0] == 173
        self.check_game = Mock()
        self.cmd = Mock(return_value=b"mInputShown=false")
        self.ack = True
        self.lose_role_after = None
        self.after_decision = lambda: None

    def observe(self):
        self.seq += 1
        return Frame(self.pixels.copy(), PACKAGE, 1080, 2400, self.seq)

    def decide(self, image, **questions):
        item = next(self.steps)
        if isinstance(item, JevError):
            raise item
        result = answer(item) if isinstance(item, str) else item
        self.queries.append((result.choice, questions["criteria"], image[52, 60, 0]))
        self.after_decision()
        return result

    def act(self, action, *, frame, before_input):
        before_input()
        self.actions.append((self.queries[-1][0], action["op"]))
        self.seq += 1
        # Make the next menu visibly different while keeping each verification pair stable.
        self.pixels[200:600] ^= 64
        if self.queries[-1][0] == self.lose_role_after:
            self.pixels[43:63, 18:126] = 40
        return {"seq": self.seq} if self.ack else None

    def run(self):
        return run_round(self, self, identity=self.identity, stop=self.stop, finish=self.finish,
                         deadline=monotonic() + 360, report=lambda **data: self.events.append(data))

    def values(self, key):
        return [event[key] for event in self.events if event.get(key)]


class JevEngineTests(TestCase):
    def test_model_outage_is_distinct_only_until_first_input(self):
        for steps in ((), ("wait",), ("stage",)):
            replay = Replay(*steps, JevError("Jev HTTP 429"))
            with self.subTest(steps=steps):
                with self.assertRaises(Unrecognized) as raised:
                    replay.run()
                self.assertEqual(isinstance(raised.exception, JevUnavailableBeforeInput), steps != ("stage",))
                self.assertEqual(len(replay.actions), int(steps == ("stage",)))
                self.assertFalse(replay.values("returned"))

    def test_round_with_scroll_two_turns_and_confirmed_return(self):
        steps = "dungeon everyone scroll area stage depart play between play clear results returned".split()
        replay = Replay(*steps)
        self.assertEqual(replay.run(), 1)
        self.assertEqual([q[0] for q in replay.queries], steps)
        for choice, criteria, name_pixel in replay.queries:
            self.assertIn(choice, criteria)
            self.assertNotEqual(name_pixel, 173)
        self.assertEqual(replay.actions, [
            ("dungeon", "tap"), ("everyone", "tap"), ("scroll", "swipe"), ("area", "tap"),
            ("stage", "tap"), ("depart", "tap"), ("play", "swipe"), ("play", "swipe"),
            ("results", "tap"),
        ])
        self.assertEqual(replay.values("page").count("depart"), 1)
        self.assertEqual(replay.values("victory"), [1])
        self.assertEqual([e.get("results") for e in replay.events if e.get("returned")], [1])

    def test_wait_does_not_unlock_repeated_turn(self):
        replay = Replay("stage", "depart", "play", "wait", "play", "stop")
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.actions, [("stage", "tap"), ("depart", "tap"), ("play", "swipe")])

    def test_invalid_or_absent_target_never_tapped(self):
        for decision in (answer("stage", valid=.01), answer("stage", confidence=.2),
                         answer("stage", probability=.34),
                         answer("stage", box=replace(BUTTON, confidence=.1)), answer("stop")):
            replay = Replay(decision)
            with self.subTest(decision=decision), self.assertRaises(Unrecognized):
                replay.run()
            self.assertFalse(replay.actions)
            self.assertFalse(replay.values("victory"))

    def test_depart_requires_stage_and_is_never_repeated(self):
        for steps, expected in [(("depart",), []), (("stage", "results"), ["stage"]),
                                (("stage", "depart", "depart"), ["stage", "depart"])]:
            replay = Replay(*steps)
            with self.subTest(steps=steps), self.assertRaises(Unrecognized):
                replay.run()
            self.assertEqual([k for k, _ in replay.actions], expected)
            self.assertFalse(replay.values("returned"))

    def test_stop_during_inference_prevents_dispatch(self):
        replay = Replay("stage")
        replay.after_decision = replay.stop.set
        try:
            self.assertEqual(replay.run(), 0)
        except Unrecognized:
            pass
        self.assertFalse(replay.actions)

    def test_finish_requested_during_confirmation_prevents_departure(self):
        replay = Replay("stage", "depart")

        def finish():
            if replay.queries[-1][0] == "depart":
                replay.finish.set()

        replay.after_decision = finish
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.actions, [("stage", "tap")])

    def test_slow_decision_cannot_act_even_on_identical_pixels(self):
        replay = Replay("stage")
        with patch("drapo.jev_screen.monotonic", return_value=monotonic()) as clock:
            replay.after_decision = lambda: setattr(clock, "return_value", clock.return_value + 30)
            with self.assertRaises(Unrecognized):
                replay.run()
        self.assertFalse(replay.actions)

    def test_new_overlay_cancels_an_otherwise_valid_decision(self):
        replay = Replay("stage")
        replay.after_decision = lambda: replay.pixels.fill(70)
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertFalse(replay.actions)

    def test_wrong_character_or_private_form_held_locally(self):
        for region in (np.s_[43:63, 18:126], np.s_[400:450, 110:430]):
            replay = Replay("stage")
            replay.pixels[region] = 255
            with self.assertRaises(Unrecognized):
                replay.run()
            self.assertFalse(replay.queries)
            self.assertFalse(replay.actions)

    def test_battle_keyboard_blocks_model_even_without_visible_form(self):
        replay = Replay("stage", "depart", "play")
        replay.cmd.side_effect = [b"mInputShown=false", b"mInputShown=false", b"mInputShown=true"]
        with self.assertRaisesRegex(Unrecognized, "鍵盤"):
            replay.run()
        self.assertEqual([q[0] for q in replay.queries], ["stage", "depart"])
        self.assertEqual(replay.actions, [("stage", "tap"), ("depart", "tap")])

    def test_results_and_return_require_the_original_role(self):
        for lost_after in ("play", "results"):
            replay = Replay("stage", "depart", "play", "clear", "results", "returned")
            replay.lose_role_after = lost_after
            with self.subTest(lost_after=lost_after), self.assertRaises(Unrecognized):
                replay.run()
            self.assertEqual(replay.actions[-1][0], lost_after)
            self.assertFalse(replay.values("returned"))
            self.assertFalse(replay.values("results"))

    def test_role_changed_during_results_decision_vetoes_next(self):
        replay = Replay("stage", "depart", "play", "clear", "results")

        def change_owner():
            if replay.queries[-1][0] == "results":
                replay.pixels[43:63, 18:126] = 40

        replay.after_decision = change_owner
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.actions[-1][0], "play")
        self.assertFalse(replay.values("victory"))

    def test_victory_without_a_confirmed_play_is_rejected(self):
        replay = Replay("stage", "depart", "clear", "results", "returned")
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.actions, [("stage", "tap"), ("depart", "tap")])
        self.assertFalse(replay.values("victory"))

    def test_missed_clear_requires_a_turn_transition_after_the_swipe(self):
        for turns in (("play",), ("between", "play"), ("play", "wait"),
                      ("play", answer("between", valid=.05)), ("play", answer("clear", probability=.34))):
            replay = Replay("stage", "depart", *turns, "results", "returned")
            with self.subTest(turns=turns):
                with self.assertRaises(Unrecognized):
                    replay.run()
                self.assertEqual(replay.actions[-1], ("play", "swipe"))
                self.assertFalse(replay.values("victory"))
                self.assertFalse(replay.values("returned"))

    def test_reward_veto_preserves_missed_clear_requirements(self):
        replay = Replay("stage", "depart", "play", "between", "results", "results", "returned")
        attempts = []

        def change_first_target():
            choice, criteria, _ = replay.queries[-1]
            if choice == "results":
                attempts.append(criteria)
                if len(attempts) == 1:
                    h, w = replay.pixels.shape[:2]
                    replay.pixels[round(h * BUTTON.top):round(h * BUTTON.bottom),
                                  round(w * BUTTON.left):round(w * BUTTON.right)] ^= 90

        replay.after_decision = change_first_target
        self.assertEqual(replay.run(), 1)
        battle = replay.queries[2][1]
        self.assertEqual(attempts, [battle, battle])
        self.assertEqual(replay.actions.count(("results", "tap")), 1)
        self.assertEqual(replay.values("victory"), [1])

    def test_menu_credit_requires_a_fresh_matching_role_and_unobstructed_screen(self):
        for region in (np.s_[43:63, 18:126], np.s_[400:450, 110:430], np.s_[200:900, 30:510]):
            replay = Replay("stage", "depart", "play", "clear", "results", "returned")

            def replace_menu():
                if replay.queries[-1][0] == "returned":
                    replay.pixels[region] = 255

            replay.after_decision = replace_menu
            with self.subTest(region=region):
                with self.assertRaises(Unrecognized):
                    replay.run()
                self.assertFalse(replay.values("returned"))
                self.assertFalse(replay.values("results"))

    def test_near_tie_on_return_cannot_claim_a_round(self):
        replay = Replay("stage", "depart", "play", "clear", "results", answer("returned", probability=.34))
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertFalse(replay.values("returned"))
        self.assertFalse(replay.values("results"))

    def test_unknown_ack_terminates_without_retry(self):
        replay = Replay("stage", "stage", "depart")
        replay.ack = False
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.actions, [("stage", "tap")])
        self.assertEqual(len(replay.queries), 1)

    def test_rewards_alone_do_not_complete_a_round(self):
        replay = Replay("stage", "depart", "play", "clear", "results", "stop")
        with self.assertRaises(Unrecognized):
            replay.run()
        self.assertEqual(replay.values("victory"), [1])
        self.assertFalse(replay.values("returned"))
        self.assertFalse(replay.values("results"))
