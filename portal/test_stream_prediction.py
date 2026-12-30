from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.stream_menu import ScreenObserver
from drapo.vision import Board
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession, NavigationIncomplete, Step
from .targets import describe
from .test_semantic_memory import menu
from .test_vmos_play_menu import OfflineStream, tool


class PredictionObserver(SimpleTestCase):
    def test_single_return_finish_tolerates_small_motion_only_in_the_same_menu(self):
        from drapo.window import menu_pixels
        from portal.visual_memory import embedding

        image = np.random.default_rng(4).integers(20, 175, (1200, 540, 3), dtype=np.uint8)
        pixels = menu_pixels(image)
        blink = pixels.copy()
        blink[80:88, 44:52] += 48
        frames = [SimpleNamespace(at=i*.4, pixels=p, sequence=1, cue="unknown")
                  for i, p in enumerate((blink, blink, pixels))]
        identity = Mock()
        identity.owns.return_value = True
        hud = dict(sp_label=0, cpu_seats=0)
        args = (SimpleNamespace(items=frames), image, identity, lambda _: hud,
                SimpleNamespace(at=0, image=image))
        stats = self.enterContext(patch("portal.vmos_hud.read_stats", return_value={"stp": 1, "capacity": 2}))
        check = ScreenObserver.menu_check
        self.assertEqual(check(*args), "wait_motion")
        self.assertEqual(check(*args, returning=True), "wait_motion")
        self.assertEqual(check(*args, neutral_finish=True), "wait_motion")

        def finish():
            return check(*args, returning=True, neutral_finish=True)

        with patch("portal.visual_memory.embedding", wraps=embedding) as encode:
            self.assertEqual(finish(), "motion_confirmed")
            self.assertEqual(encode.call_count, 3)
        with patch("portal.visual_memory.similar", return_value=False):
            self.assertEqual(finish(), "wait_motion")
        hud["cpu_seats"] = 1
        self.assertEqual(finish(), "reject")
        hud["cpu_seats"] = 0
        identity.owns.return_value = False
        self.assertEqual(finish(), "wait_identity")
        identity.owns.return_value = True
        stats.return_value = {}
        self.assertEqual(finish(), "wait_header")
        stats.return_value = {"stp": 1, "capacity": 2}
        frames[1].sequence = 2
        self.assertEqual(finish(), "wait_motion")
        frames[1].sequence, frames[1].cue = 1, "hand"
        self.assertEqual(finish(), "wait_motion")
        frames[1].cue = "unknown"
        with patch("portal.visual_memory.embedding") as encode:
            frames[0].pixels = pixels + 3
            self.assertEqual(finish(), "wait_motion")
            frames[0].pixels = pixels.copy()
            frames[0].pixels[60:130, 10:96] = 255
            self.assertEqual(finish(), "wait_motion")
            encode.assert_not_called()
        frames[0].pixels = frames[1].pixels = pixels
        self.assertEqual(finish(), "confirmed")

    def setUp(self):
        self.memory = Mock(edges={"prior": {"duration_ms": 12000}})
        self.session = MenuSession(clock=lambda: 2.)
        self.session.predictions = ("next",)
        self.session.predict = Mock(return_value=False)
        self.session.pending = Step("goal", "tap", replay="prior", sent_at=0)
        self.session.wait_until = 20
        self.observer = ScreenObserver()

    async def review(self, at, value, battle=False, hud=None, *, initial=False):
        image = np.full((193, 108, 3), value, np.uint8)
        frame = SimpleNamespace(at=at, pixels=image)
        return await self.observer.review(frame, image, self.session, self.memory, battle=battle, hud=hud, initial=initial)

    async def repeated_wait(self, repeats=1, replay=None):
        self.session.phase = "event_run"
        self.session.pending = None
        self.session.predictions = ()
        self.session.review_source = "model"
        self.session.waiting = SimpleNamespace(replay=replay)
        self.session.wait_until = 1
        self.observer.reviewed = np.full((193, 108, 3), 80, np.uint8)
        for seq in range(repeats + 1):
            self.session.frames.observe(self.observer.reviewed, seq, 0)
        self.assertFalse(await self.review(0, 80))

    async def test_repeated_model_wait_is_bounded(self):
        await self.repeated_wait(12)
        self.assertFalse(await self.review(3, 80))
        self.assertFalse(await self.review(29.9, 80))
        self.assertTrue(await self.review(30, 80))

    async def test_change_interrupts_repeated_wait(self):
        await self.repeated_wait()
        self.assertFalse(await self.review(1, 140))
        self.assertTrue(await self.review(2, 140))

    async def test_replayed_wait_keeps_its_original_deadline(self):
        await self.repeated_wait(replay=("wait", 1))
        self.assertTrue(await self.review(3, 80))

    async def test_hud_wait_uses_the_existing_deadline_without_extending_on_motion(self):
        hud = Mock(return_value={"sp_label": .90, "cpu_seats": 2})
        self.memory.wait_for.return_value = ("motion", 4000)
        self.assertFalse(await self.review(0, 30, True, hud))
        self.assertFalse(await self.review(1, 30, True, hud))
        self.assertIsNone(self.observer.reviewed)
        self.assertFalse(await self.review(20, 90, True, hud))
        self.assertFalse(await self.review(29, 90, True, hud))
        self.assertTrue(await self.review(30, 90, True, hud))
        self.assertTrue(await self.review(31, 90, True, hud))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["hud_waits", "hud_expiries"])

    async def test_hud_loss_or_prediction_wakes_without_a_new_wait(self):
        hud = Mock(return_value={"sp_label": .97, "cpu_seats": 3})
        self.assertFalse(await self.review(0, 90, True, hud))
        self.assertFalse(await self.review(1, 90, True, hud))
        hud.return_value = {"sp_label": .97, "cpu_seats": 1}
        self.assertTrue(await self.review(1.1, 90, True, hud))
        hud.return_value = {"sp_label": .97, "cpu_seats": 3}
        self.assertTrue(await self.review(2, 90, True, hud))
        self.observer = ScreenObserver()
        self.assertFalse(await self.review(3, 90, True, hud))
        self.session.predict.return_value = True
        self.assertTrue(await self.review(4, 90, True, hud))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["hud_waits", "hud_resumed"] * 2)

    async def test_reconnection_cannot_refresh_a_running_or_spent_hud_wait(self):
        self.session.predictions = {}
        self.session.wait_until = None
        hud = Mock(return_value={"sp_label": .96, "cpu_seats": 3})
        self.assertFalse(await self.review(1, 90, True, hud))
        self.assertFalse(await self.review(2, 90, True, hud))
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(20, 90, True, hud))
        self.assertFalse(await self.review(21, 90, True, hud))
        self.assertEqual(self.observer.hud_until, 31)
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(32, 90, True, hud))
        self.assertTrue(await self.review(32.1, 90, True, hud))
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(40, 90, True, hud))
        self.assertTrue(await self.review(41, 90, True, hud))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["hud_waits", "hud_expiries"])

    async def test_weak_or_unavailable_battle_evidence_does_not_defer(self):
        self.session.pending = self.session.wait_until = None
        self.session.predictions = {}
        hud = Mock(return_value={"sp_label": .89, "cpu_seats": 4})
        self.assertFalse(await self.review(0, 90, False, hud))
        self.assertTrue(await self.review(1, 90, False, hud))
        hud.assert_not_called()
        self.assertTrue(await self.review(2, 90, True, hud))
        hud.return_value = {}
        self.assertTrue(await self.review(3, 90, True, hud))
        self.memory.count.assert_not_called()

    def prepare_entry(self):
        self.session.phase = "event_run"
        self.session.pending = Step("goal", "tap", sent_at=0)
        self.session.predictions = {}
        self.session.wait_until = None
        return Mock(return_value={"sp_label": .95, "cpu_seats": 3})

    async def test_entry_extension_needs_the_same_ack_and_adjacent_strong_frames(self):
        from drapo.window import FrameWindow

        image = np.full((1200, 540, 3), 90, np.uint8)
        for case in ("expiry", "resumed", "unacknowledged", "changed", "sequence", "gap", "reconnect", "weak"):
            hud = self.prepare_entry()
            self.memory.reset_mock()
            window = FrameWindow()
            ack = None if case == "unacknowledged" else (self.session.pending, 8)
            observer = ScreenObserver(entry_ack=ack)

            async def review(at, seq=8):
                self.assertTrue(window.push(image, at=at, received=at, number=window.last_number+1,
                                            sequence=seq, cue="unknown"))
                return await observer.review(window.items[-1], image, self.session, self.memory,
                                             battle=False, hud=hud,
                                             previous_frame=window.items[-2] if len(window.items) > 1 else None)

            with self.subTest(case=case):
                for at in (0, .75, 6.5):
                    self.assertFalse(await review(at))
                if case == "weak":
                    hud.return_value = {"sp_label": .99, "cpu_seats": 1}
                if case == "changed":
                    self.session.pending = Step("goal", "tap", sent_at=0)
                if case == "gap":
                    window.reset()
                if case == "reconnect":
                    observer = ScreenObserver(hud_until=observer.hud_until)
                extended = case in ("expiry", "resumed")
                self.assertEqual(await review(6.875, 9 if case == "sequence" else 8), not extended)
                counts = ["entry_waits", "entry_expiries"]
                if extended:
                    self.assertEqual(observer.hud_until, 9.75)
                    counts.append("entry_extended")
                    if case == "resumed":
                        hud.return_value = {}
                        self.assertTrue(await review(7))
                        counts.append("entry_extended_resumed")
                    else:
                        for at in (7.25, 7.75, 8.25, 8.75, 9.25):
                            self.assertFalse(await review(at))
                        self.assertTrue(await review(9.75))
                        self.assertEqual(observer.hud_until, 0.)
                        self.assertFalse(await review(10))
                        self.assertTrue(await review(10.5))
                        counts.append("entry_extended_expiries")
                self.assertEqual(observer.hud_until, 0.)
                self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], counts)

    async def test_initial_hud_deadline_survives_reconnect_without_a_new_wait(self):
        self.session = MenuSession()
        hud = Mock(return_value={"sp_label": .99, "cpu_seats": 2})
        self.assertFalse(await self.review(0, 90, hud=hud, initial=True))
        self.assertFalse(await self.review(1, 90, hud=hud, initial=True))
        self.assertEqual(self.observer.hud_until, 7)
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(6.9, 110, hud=hud, initial=True))
        self.assertTrue(await self.review(7, 110, hud=hud, initial=True))
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(8, 110, hud=hud, initial=True))
        self.assertTrue(await self.review(9, 110, hud=hud, initial=True))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["entry_waits", "entry_expiries"])

    async def test_initial_wait_requires_opt_in_and_continuous_strong_hud(self):
        self.session = MenuSession()
        for initial, seats in ((False, 3), (True, 1), (True, 3)):
            self.observer = ScreenObserver()
            hud = Mock(return_value={"sp_label": .99, "cpu_seats": seats})
            self.assertFalse(await self.review(0, 90, hud=hud, initial=initial))
            self.assertEqual(await self.review(1, 90, hud=hud, initial=initial), not initial or seats == 1)
        hud.return_value = {}
        self.assertTrue(await self.review(1.1, 90, hud=hud, initial=True))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["entry_waits", "entry_resumed"])

    async def test_entry_hud_blocks_prediction_with_one_deadline_across_motion_and_reconnect(self):
        hud = self.prepare_entry()
        self.assertFalse(await self.review(0, 0, hud=hud))
        self.assertFalse(await self.review(.3, 90, hud=hud))
        self.session.predictions = {"goal": ("goal", (), 0)}
        self.session.predict.return_value = True
        self.assertFalse(await self.review(1.1, 90, hud=hud))
        self.assertEqual(self.observer.hud_until, 7.1)
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.assertFalse(await self.review(1.4, 90, hud=hud))
        self.assertFalse(await self.review(7, 110, hud=hud))
        self.assertTrue(await self.review(7.1, 130, hud=hud))
        self.session.predict.assert_not_called()
        self.assertEqual(self.observer.hud_until, 0)
        self.observer = ScreenObserver(hud_until=self.observer.hud_until)
        self.session.predictions = {}
        self.assertFalse(await self.review(8, 130, hud=hud))
        self.assertTrue(await self.review(9, 130, hud=hud))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list],
                         ["black_waits", "entry_waits", "entry_expiries"])

    async def test_entry_hud_loss_resumes_and_sp_alone_never_defers(self):
        hud = self.prepare_entry()
        self.assertFalse(await self.review(0, 0, hud=hud))
        self.assertFalse(await self.review(.1, 90, hud=hud))
        self.assertFalse(await self.review(1, 90, hud=hud))
        hud.return_value = {"sp_label": .99, "cpu_seats": 0}
        self.assertTrue(await self.review(1.1, 90, hud=hud))
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list],
                         ["black_waits", "entry_waits", "entry_resumed"])
        self.observer = ScreenObserver()
        self.assertFalse(await self.review(2, 90, hud=hud))
        self.assertTrue(await self.review(3, 90, hud=hud))
        self.assertIsNone(self.observer.hud_until)

    async def test_entry_without_a_fade_requires_a_tap_and_stops_on_unknown_hud(self):
        hud = self.prepare_entry()
        self.session.pending = None
        self.assertFalse(await self.review(0, 90, hud=hud))
        self.assertTrue(await self.review(1, 90, hud=hud))
        hud.assert_not_called()
        hud = self.prepare_entry()
        self.observer = ScreenObserver()
        self.assertFalse(await self.review(2, 90, hud=hud))
        self.assertFalse(await self.review(5, 120, hud=hud))
        self.assertEqual(self.observer.hud_until, 11)
        hud.return_value = {}
        self.assertTrue(await self.review(5.2, 120, hud=hud))
        self.assertEqual(self.observer.hud_until, 0)
        self.session.wait_until = 6
        hud.return_value = {"sp_label": .99, "cpu_seats": 4}
        self.assertTrue(await self.review(9, 120, hud=hud))

    async def test_black_loading_defers_both_prediction_and_review_once_per_tap(self):
        self.session.phase = "event_run"
        self.session.pending = Step("goal", "tap", sent_at=1)
        self.session.predictions = {"goal": ("goal", (), 0)}
        self.session.wait_until = None
        self.session.predict.return_value = True
        self.assertFalse(await self.review(1, 0))
        self.assertFalse(await self.review(2, 0))
        self.observer = ScreenObserver()
        self.assertFalse(await self.review(2.2, 0))
        self.assertTrue(await self.review(4, 0))
        self.session.predict.assert_not_called()
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list], ["black_waits", "black_expiries"])
        self.assertTrue(await self.review(4.1, 45))
        self.assertFalse(await self.review(4.2, 0))
        self.assertEqual(self.memory.count.call_count, 2)

    async def test_new_content_resumes_prediction_immediately_and_battle_is_unaffected(self):
        self.session.phase = "event_run"
        self.session.predict.return_value = True
        self.assertFalse(await self.review(10, 0))
        self.assertTrue(await self.review(10.1, 18))
        self.assertTrue(await self.review(10.5, 0, battle=True))
        self.memory.count.assert_called_once_with("black_waits")

    async def test_first_fade_gets_its_own_settle_interval_without_renewing_for_the_next_flash(self):
        self.session.phase = "event_run"
        self.session.pending = Step("goal", "tap", sent_at=0)
        self.session.predictions = {}
        self.session.wait_until = None
        self.assertFalse(await self.review(0, 0))
        self.assertFalse(await self.review(2.95, 12))
        self.assertFalse(await self.review(3.1, 65))
        self.assertFalse(await self.review(3.3, 0))
        self.assertFalse(await self.review(3.6, 165))
        self.assertTrue(await self.review(4.4, 165))
        self.assertEqual(self.observer.next_probe, 0)
        self.memory.count.assert_called_once_with("black_waits")

    async def test_target_interrupts_animation_and_wait_before_learned_duration(self):
        self.session.predict.side_effect = lambda image: image[0, 0, 0] == 150
        self.assertFalse(await self.review(0, 0))
        self.assertFalse(await self.review(.1, 70))
        self.assertTrue(await self.review(.25, 150))
        self.assertEqual(self.session.predict.call_count, 2)
        self.assertIsNone(self.session.wait_until)
        self.assertEqual(self.observer.reviewed[0, 0, 0], 150)
        self.memory.nav_miss.assert_not_called()

    async def test_static_transition_keeps_probing_until_next_target(self):
        self.session.wait_until = None
        self.assertFalse(await self.review(0, 0))
        self.assertFalse(await self.review(1, 120))
        self.assertFalse(await self.review(4, 120))
        self.session.predict.return_value = True
        self.assertTrue(await self.review(5, 120))
        self.memory.nav_miss.assert_not_called()

    async def test_missing_target_on_static_transition_falls_back_at_learned_time(self):
        self.session.wait_until = None
        self.assertFalse(await self.review(0, 0))
        self.assertFalse(await self.review(4, 0))
        self.assertTrue(await self.review(12, 0))

    async def test_no_prediction_skips_probes_and_stable_view_falls_back(self):
        self.session.predictions = ()
        self.assertFalse(await self.review(0, 0))
        self.assertTrue(await self.review(.75, 0))
        self.session.predict.assert_not_called()

    async def test_misses_do_not_postpone_normal_review(self):
        self.assertFalse(await self.review(0, 0))
        self.assertFalse(await self.review(4, 100))
        self.assertTrue(await self.review(20, 200))
        self.memory.nav_miss.assert_called_once_with("wait_expired")
        self.assertEqual(self.session.predict.call_count, 2)

    async def test_settlement_target_ends_motion_wait(self):
        self.memory.wait_for.return_value = None
        self.assertFalse(await self.review(0, 0, battle=True))
        self.session.predict.return_value = True
        self.assertTrue(await self.review(.3, 100, battle=True))
        self.assertFalse(self.observer.motion)
        self.assertIsNone(self.session.battle_wait)
        self.memory.wait_result.assert_called_once()


class AnimatedNavigation(OfflineStream, SimpleTestCase):
    async def test_first_hand_preempts_strong_initial_hud_without_model_or_menu_action(self):
        self.log.trace_selection, self.log.round = True, "1"
        self.frame.image[:] = 100
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)

        def read(_):
            playing = self.now >= 13
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        reader.read.side_effect = read
        with (patch("drapo.skills.SkillReader.battle_indicators", return_value={"sp_label": .99, "cpu_seats": 3}),
              patch("drapo.vision_agent.recover", side_effect=AssertionError("model")) as model):
            await self.run_stream(reader=reader)
        model.assert_not_called()
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list if c.args[0].startswith("entry_")],
                         ["entry_waits", "entry_hands"])
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list], ["swipe"])

    async def test_strong_hud_after_entry_finish_yields_to_first_hand_without_results_call(self):
        reader = Mock(detail={})
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        entered = None

        def read(_):
            nonlocal entered
            if entered is None and self.events and self.events[-1].get("entered_battle"):
                entered = self.now
            playing = entered is not None and self.now - entered >= 17
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        reader.read.side_effect = read
        self.frame.image[:] = 100
        with (patch("drapo.skills.SkillReader.battle_indicators", return_value={"sp_label": .9937, "cpu_seats": 4}),
              patch("drapo.vision_agent.recover", side_effect=[tool("finish")]) as model):
            await self.run_stream(reader=reader)
        self.assertEqual([c.kwargs["phase"] for c in model.call_args_list], ["event_run"])
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list if c.args[0].startswith("hud_")],
                         ["hud_waits", "hud_hands"])
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list], ["swipe"])

    async def test_first_hand_preempts_a_passive_entry_wait_without_model_finish(self):
        await self.first_hand_during_entry(0, ["entry_waits", "entry_hands"])

    async def test_first_hand_preempts_extended_entry_without_model_finish(self):
        await self.first_hand_during_entry(7, ["entry_waits", "entry_expiries", "entry_extended", "entry_extended_hands"])

    async def first_hand_during_entry(self, delay, counts):
        self.memory.recommend.return_value = self.memory.wait_for.return_value = None
        self.memory.predict.return_value = None
        reader = Mock(detail={})
        reader.played.return_value = False
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        initial_get = self.get
        frames = 0
        started = None

        async def transition(*args, **kwargs):
            nonlocal frames
            if self.phone.act.called:
                frames += 1
                self.frame.image[:] = 0 if frames <= 2 else 100
            return await initial_get(*args, **kwargs)

        def read(_):
            playing = started is not None and self.now - started >= delay and self.phone.act.call_count == 1
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        def indicators(_):
            nonlocal started
            if started is None and self.phone.act.call_count == 1:
                started = self.now
            return {"sp_label": .98, "cpu_seats": 3} if self.phone.act.call_count == 1 else {}

        self.frame.image[:] = 70
        self.get = transition
        reader.read.side_effect = read
        with patch("drapo.skills.SkillReader.battle_indicators", side_effect=indicators), \
             patch("drapo.vision_agent.recover", side_effect=[tool("tap", 300, 400), tool("victory")]) as model, \
             self.assertRaises(NavigationIncomplete):
            await self.run_stream(reader=reader, limit=8)
        self.assertFalse(any("victory" in e for e in self.events))
        self.assertEqual([c.kwargs["phase"] for c in model.call_args_list], ["event_run", "results"])
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list if c.args[0].startswith("entry_")], counts)
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list], ["tap", "swipe"])

    def prepare(self):
        start = RecoveryDecision("tap", None, None, None, points=(400, 400),
                                 state="home", target="open", intent="open list")
        next_tap = RecoveryDecision("tap", None, None, None, points=(500, 300),
                                    state="list", target="row", intent="choose",
                                    target_box=(200, 250, 800, 350))
        key = ("scope", "cue", "tap", "battle")
        self.memory.edges = {key: describe(next_tap, menu("ROW"))}
        self.memory.recommend.return_value = None
        self.memory.wait_for.return_value = None
        self.memory.predict.return_value = ("goal", {key}, 0)
        self.memory.match_prediction.return_value = ("tap", "battle", None, next_tap.points, key)
        return start

    async def test_prepared_target_executes_in_motion_without_another_model_call(self):
        start = self.prepare()
        stop = Event()
        initial_get = self.get
        times = []

        async def animate(*args):
            if times:
                self.frame.image = menu("ROW")
                self.frame.image[500:900] = 100 * (1 + self.number % 2)
            return await initial_get(*args)

        def act(action, *, frame, before_input):
            before_input()
            times.append(self.now)
            if len(times) == 2:
                stop.set()
            return {"seq": frame.seq + 1}

        self.get = animate
        with patch("drapo.vision_agent.recover", return_value=start) as model:
            await self.run_stream(act=act, stop=stop)
        model.assert_called_once()
        self.assertEqual(len(times), 2)
        self.assertLess(times[1] - times[0], ScreenObserver.NAV_REVIEW)
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=540, y=720))

    async def test_hand_supersedes_matched_target_before_input(self):
        start = self.prepare()
        reader = Mock(detail={})
        reader.played.return_value = False
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)

        def read(_):
            playing = self.memory.match_prediction.called and self.phone.act.call_count == 1
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        reader.read.side_effect = read
        self.frame.image = menu("ROW")
        with patch("drapo.vision_agent.recover", side_effect=[start, tool("victory")]), self.assertRaises(NavigationIncomplete):
            await self.run_stream(reader=reader, limit=8)
        self.assertFalse(any("victory" in e for e in self.events))
        self.assertEqual([c.args[0]["op"] for c in self.phone.act.call_args_list], ["tap", "swipe"])
        self.memory.replayed.assert_not_called()
