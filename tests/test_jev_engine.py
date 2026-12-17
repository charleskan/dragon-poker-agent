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
    if choice in ("wait", "stop", "between", "clear", "returned", "unknown", "unknown_notice"):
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

    def run(self, screen_log=None, *, live_frame=None, snapshot=None):
        return run_round(self, self, identity=self.identity, stop=self.stop, finish=self.finish,
                         deadline=monotonic() + 360, report=lambda **data: self.events.append(data),
                         screen_log=screen_log, live_frame=live_frame, snapshot=snapshot)

    def values(self, key):
        return [event[key] for event in self.events if event.get(key)]


class JevEngineTests(TestCase):
    def test_owned_menu_notice_gets_only_the_redacted_frame_and_resumes_same_phase(self):
        replay = Replay("dungeon", "unknown_notice", "everyone", "area", "stage", "depart", "play",
                        "clear", "results", "returned")
        log = Mock()

        def secondary(*args):
            log.unknown.assert_called_once()
            self.assertEqual(log.unknown.call_args.args, ("everyone",))
            self.assertIs(log.unknown.call_args.kwargs["image"], args[1])
            log.decision.assert_not_called()
            return answer("notice", elapsed_ms=178)

        with patch("portal.vmos_fallback.choose", side_effect=secondary) as choose:
            self.assertEqual(replay.run(log), 1)
        choose.assert_called_once()
        phase, image, actions = choose.call_args.args
        self.assertEqual(phase, "everyone")
        self.assertEqual(actions, {"notice"})
        self.assertEqual(image.shape, replay.pixels.shape)
        self.assertEqual(image[52, 60, 0], 0)
        self.assertEqual(replay.queries[1][1], replay.queries[2][1])
        self.assertEqual(replay.values("page")[:3], ["dungeon", "notice", "everyone"])
        proposed, executed = [c.kwargs for c in log.decision.call_args_list]
        self.assertEqual(proposed, dict(model="google/gemini-4-neon", action="notice", outcome="proposed",
                                        called=True, reason="", confidence=.99, elapsed_ms=178))
        self.assertEqual(executed["outcome"], "executed")
        self.assertFalse(executed["called"])
        self.assertEqual(log.method_calls[-1][0], "known")

    def test_risk_low_confidence_and_critical_phases_never_reach_notice_fallback(self):
        for steps in (("stop",), (answer("unknown", valid=.94),), (answer("unknown", probability=.89),),
                      (answer("unknown", confidence=.89),), (answer("unknown", box=BUTTON),),
                      ("stage", "unknown_notice"), ("stage", "depart", "unknown_notice"),
                      ("stage", "depart", "play", "clear", "unknown_notice"),
                      ("stage", "depart", "play", "clear", "results", "unknown_notice")):
            replay = Replay(*steps)
            log = Mock()
            with self.subTest(steps=steps), patch("portal.vmos_fallback.choose") as fallback:
                with self.assertRaises(Unrecognized):
                    replay.run(log)
                fallback.assert_not_called()
                if steps == ("stop",):
                    log.unknown.assert_not_called()
                    log.decision.assert_not_called()
                else:
                    log.unknown.assert_called_once()
                    self.assertIsNone(log.unknown.call_args.kwargs["image"])
                    log.decision.assert_called_once()
                    self.assertEqual(log.decision.call_args.kwargs["action"], "stop")
                    self.assertFalse(log.decision.call_args.kwargs["called"])
                self.assertFalse(replay.values("returned"))
                self.assertEqual(len(replay.actions), len(steps)-1-int("clear" in steps))

    def test_generic_unknowns_in_all_eight_phases_log_before_passive_fallback(self):
        phases = ["home", "everyone", "areas", "stage", "confirm", "battle", "results", "return"]
        steps = ("unknown dungeon unknown everyone unknown area unknown stage unknown depart "
                 "unknown play clear unknown results unknown returned").split()
        replay = Replay(*steps)
        log = Mock()

        def wait(phase, image, actions):
            self.assertEqual(actions, set())
            self.assertEqual(log.unknown.call_count, log.decision.call_count + 1)
            self.assertIs(log.unknown.call_args.kwargs["image"], image)
            self.assertEqual(image[52, 60, 0], 0)
            return answer("wait")

        with patch("portal.vmos_fallback.choose", side_effect=wait) as choose:
            self.assertEqual(replay.run(log), 1)
        self.assertEqual(choose.call_count, len(phases))
        self.assertEqual([c.args[0] for c in log.unknown.call_args_list], phases)
        self.assertTrue(all(c.kwargs["called"] and c.kwargs["outcome"] == "waiting"
                            for c in log.decision.call_args_list))
        self.assertEqual([choice for choice, _ in replay.actions],
                         ["dungeon", "everyone", "area", "stage", "depart", "play", "results"])
        self.assertEqual(replay.values("returned"), [True])

    def test_generic_unknowns_cannot_close_tap_play_or_claim_even_if_the_adapter_misbehaves(self):
        for steps in ("unknown", "stage unknown", "stage depart unknown", "stage depart play clear unknown"):
            for action in ("notice", "depart", "play", "results", "returned"):
                replay = Replay(*steps.split())
                log = Mock()
                with self.subTest(steps=steps, action=action), patch(
                        "portal.vmos_fallback.choose", return_value=answer(action)) as choose:
                    with self.assertRaises(Unrecognized):
                        replay.run(log)
                    self.assertEqual(choose.call_args.args[2], set())
                    self.assertEqual(log.decision.call_args.kwargs["outcome"], "rejected")
                    self.assertNotIn("unknown", [name for name, _ in replay.actions])
                    self.assertFalse(replay.values("victory"))
                    self.assertFalse(replay.values("returned"))

    def test_passive_fallback_limit_stops_consecutive_and_intermittent_unknowns(self):
        for steps, expected in ((["unknown"] * 4, 2), (["unknown", "wait"] * 9, 8)):
            replay = Replay(*steps)
            log = Mock()
            with self.subTest(expected=expected), patch("portal.vmos_fallback.choose",
                                                       return_value=answer("wait")) as choose:
                with self.assertRaises(Unrecognized):
                    replay.run(log)
                self.assertEqual(choose.call_count, expected)
                self.assertFalse(log.decision.call_args.kwargs["called"])
                self.assertEqual(log.decision.call_args.kwargs["reason"], "limit")
                self.assertFalse(replay.actions)

    def test_fallback_rejects_out_of_scope_actions_or_unverified_target(self):
        for result in (answer("download"), answer("transfer"), answer("depart"), answer("stop"),
                       answer("notice", valid=.94), answer("notice", box=None),
                       answer("notice", box=replace(BUTTON, confidence=.89))):
            replay = Replay("unknown_notice")
            with self.subTest(result=result), patch("portal.vmos_fallback.choose", return_value=result):
                with self.assertRaises(Unrecognized):
                    replay.run()
                self.assertFalse(replay.actions)
        replay = Replay("unknown")
        with patch("portal.vmos_fallback.choose", side_effect=JevError("untrusted")), self.assertRaises(Unrecognized):
            replay.run()
        self.assertFalse(replay.actions)

    def test_notice_wait_and_dispatch_are_bounded_and_never_repeated(self):
        replay = Replay("unknown_notice", "unknown_notice", "unknown_notice")
        with patch("portal.vmos_fallback.choose", side_effect=[answer("wait"), answer("notice")]) as choose:
            with self.assertRaises(Unrecognized):
                replay.run()
        self.assertEqual(choose.call_count, 2)
        self.assertEqual(replay.values("page"), ["notice"])
        self.assertEqual(len(replay.actions), 1)
        replay = Replay("unknown", "stage")
        with patch("drapo.jev_engine._MAX_REQUESTS", 1), patch("portal.vmos_fallback.choose") as fallback:
            with self.assertRaises(Unrecognized):
                replay.run()
            fallback.assert_not_called()
        self.assertFalse(replay.actions)

    def test_notice_rechecks_cancellation_freshness_role_and_form_after_model(self):
        for change in ("stop", "finish", "slow", "overlay", "role", "form", "keyboard"):
            replay = Replay("unknown_notice")
            with self.subTest(change=change), patch("drapo.jev_screen.monotonic", return_value=monotonic()) as clock:
                def decide(*_):
                    if change == "stop":
                        replay.stop.set()
                    elif change == "finish":
                        replay.finish.set()
                    elif change == "slow":
                        clock.return_value += 11
                    elif change == "overlay":
                        replay.pixels[640:760] ^= 90
                    elif change == "role":
                        replay.pixels[43:63, 18:126] = 45
                    elif change == "form":
                        replay.pixels[400:450, 110:430] = 255
                    elif change == "keyboard":
                        replay.cmd.return_value = b"mInputShown=true"
                    return answer("notice")

                log = Mock()
                with patch("portal.vmos_fallback.choose", side_effect=decide) as choose:
                    if change == "stop":
                        self.assertEqual(replay.run(log), 0)
                    else:
                        with self.assertRaises(Unrecognized):
                            replay.run(log)
                    choose.assert_called_once()
                self.assertFalse(replay.actions)
                records = [c.kwargs for c in log.decision.call_args_list]
                self.assertEqual([r["outcome"] for r in records], ["proposed", "rejected"])
                self.assertEqual([r["called"] for r in records], [True, False])

    def test_notice_failure_or_model_refusal_has_a_sanitized_decision_and_no_action(self):
        for reason, called, outcome in (("timeout", True, "failed"), ("unavailable", False, "failed"),
                                        ("low_confidence", True, "rejected"), ("risk", True, "stopped")):
            replay = Replay("unknown")
            log = Mock()
            failure = JevError("sensitive model error")
            failure.called, failure.reason = called, reason
            response = answer("stop") if reason == "risk" else failure
            with self.subTest(reason=reason), patch("portal.vmos_fallback.choose", side_effect=[response]):
                with self.assertRaises(Unrecognized):
                    replay.run(log)
                log.decision.assert_called_once()
                item = log.decision.call_args.kwargs
                self.assertEqual((item["action"], item["outcome"], item["reason"], item["called"]),
                                 ("stop", outcome, reason, called))
                self.assertNotIn("sensitive", str(item))
                self.assertFalse(replay.actions)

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
        home, snapshot = replay.pixels.copy(), Mock()
        self.assertEqual(replay.run(snapshot=snapshot), 1)
        snapshot.assert_called_once()
        self.assertEqual(snapshot.call_args.args[0], "dungeon")
        np.testing.assert_array_equal(snapshot.call_args.args[1], home)
        self.assertEqual(replay.seq, len(steps) + 2 * len(replay.actions) + 1)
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

    def test_live_view_rejects_unverified_and_unacknowledged_play(self):
        for reason in ("keyboard", "form", "overlay", "uncertain", "ack"):
            with self.subTest(reason=reason):
                replay = Replay("stage", "depart", answer("play", valid=.2 if reason == "uncertain" else .99))
                preview = Mock()
                if reason == "keyboard":
                    replay.cmd.side_effect = [b"mInputShown=false", b"mInputShown=false", b"mInputShown=true"]

                def change():
                    if replay.queries[-1][0] != "play":
                        return
                    if reason == "form":
                        replay.pixels[400:450, 110:430] = 255
                    elif reason == "overlay":
                        replay.pixels.fill(70)
                    elif reason == "ack":
                        replay.ack = False

                replay.after_decision = change
                with self.assertRaises(Unrecognized):
                    replay.run(live_frame=preview)
                preview.assert_not_called()
                self.assertEqual(len(replay.actions), 3 if reason == "ack" else 2)

    def test_live_view_does_not_interrupt_a_round_or_advance_the_adb_sequence(self):
        replay = Replay("stage", "depart", "play", "clear", "results", "returned")
        preview = Mock(side_effect=RuntimeError)
        self.assertEqual(replay.run(live_frame=preview), 1)
        self.assertEqual([item.args[2] for item in preview.call_args_list], ["battle", "results"])
        self.assertEqual(replay.seq, len(replay.queries) + 2 * len(replay.actions) + 1)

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
        preview = Mock()
        with self.assertRaises(Unrecognized):
            replay.run(live_frame=preview)
        self.assertEqual([item.args[2] for item in preview.call_args_list], ["battle"])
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

    def test_unacknowledged_home_tap_does_not_publish_a_snapshot(self):
        replay, snapshot = Replay("dungeon"), Mock()
        replay.ack = False
        with self.assertRaises(Unrecognized):
            replay.run(snapshot=snapshot)
        snapshot.assert_not_called()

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
