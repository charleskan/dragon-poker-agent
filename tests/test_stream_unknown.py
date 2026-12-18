"""Passive assistance on a synthetic VMOS stream. No device or model traffic."""
import asyncio
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.semantic import Journey, Router
from drapo.stream import VideoLost, process
from drapo.vision import Board
from portal import vmos_unknown


class Stream:
    def __init__(self):
        self.now = 10.
        self.number = self.dropped = 0
        self.requested = []
        self.image = np.full((1200, 540, 3), 70, np.uint8)
        self.image[::4] = 110

    async def get(self, number, timeout):
        self.requested.append(number)
        await asyncio.sleep(.001)  # Let the asynchronous local outcome reader finish.
        self.number += 1
        self.now += .25
        return self.number, self.image, self.now


class UnknownStreamTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.live = Stream()
        self.phone = Mock(path="/offline")
        self.phone.call.return_value = {"data": {"foreground": True}}
        self.phone.cmd.return_value = b"mInputShown=false"
        self.phone.act.return_value = {"seq": 82}
        self.log, self.identity = Mock(), Mock()
        self.identity.owns.return_value = True
        self.events = []
        self.steps = ("dungeon", "stage", "depart")
        self.journey = Journey(2, steps=self.steps)
        self.route = SimpleNamespace(
            steps=self.steps, match=Mock(return_value=None), candidate=None, reset=Mock(),
            ready=lambda window, now, runs: window.facts()["motion"] == "steady",
            probe=Mock(), read_outcome=Mock(return_value=None), outcome_label=None,
            outcome=Mock(return_value=None), observed=Mock(), acknowledge=Mock(), open_for=lambda _: True,
        )
        self.args = SimpleNamespace(
            execute=True, launch=False, runs=2, idle=40, seconds=15, limit=10, team="mixed",
            screen_log=self.log, identity=self.identity, visual_route=self.route, calibrated=self.route,
            router=Router(), report=lambda **event: self.events.append(event), pool_guard=True, live_frame=Mock(),
        )

    async def play(self, reader=None, reopen=None):
        def decode(video, width, height, seq):
            return Frame(video, PACKAGE, width, height, seq)

        reader = reader or SimpleNamespace(detail={"marker": 0}, read=lambda _: None)
        clock = SimpleNamespace(monotonic=lambda: self.live.now)
        with (patch("drapo.stream.as_frame", side_effect=decode), patch("drapo.stream.time", clock),
              patch("drapo.vision.Reader", return_value=reader),
              patch("drapo.semantic.Journey", return_value=self.journey)):
            initial = decode(self.live.image, 1080, 2400, 81)
            return await process(self.phone, self.live, initial, self.args, Event(), reopen=reopen)

    async def preview_round(self, *, reconnect=False, bad_ack=False):
        # Start immediately after the verified difficulty selection.
        self.journey.commit(("stage", {}))
        self.journey.limit = 1
        pages = ["depart", "hand", "results", "dungeon"]
        self.route.match.side_effect = lambda _: (pages[0], dict(op="tap", x=10, y=15))
        self.route.outcome.side_effect = lambda _: "clear" if pages[0] == "results" else None
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        reader = Mock(detail={})

        def read(_):
            reader.detail["marker"] = .92 if pages[0] == "hand" else 0
            return hand if pages[0] == "hand" else None

        def act(action, *, frame):
            name = pages.pop(0)
            return {"seq": frame.seq + int(not (bad_ack and name == "hand"))}

        reader.read.side_effect = read
        self.phone.act.side_effect = act
        if reconnect:
            get = self.live.get

            async def dropped(*args, **kwargs):
                if pages[0] == "hand":
                    self.live.get = get
                    raise VideoLost()
                return await get(*args, **kwargs)

            self.live.get = dropped
        self.assertEqual(await self.play(reader, AsyncMock(return_value=self.live)), 1)
        self.assertEqual(self.phone.act.call_count, 3)
        self.phone.observe.assert_not_called()

    async def test_preview_reuses_only_the_two_acknowledged_combat_frames(self):
        sent = []
        self.args.live_frame.side_effect = lambda image, at, phase: sent.append(
            (image is self.live.image, at == self.live.now, phase, self.phone.act.call_count))
        await self.preview_round()
        self.assertEqual(sent, [(True, True, "battle", 2), (True, True, "results", 3)])

    async def test_no_preview_for_unverified_departure(self):
        self.identity.owns.return_value = False
        await self.preview_round()
        self.args.live_frame.assert_not_called()

    async def test_preview_ends_on_stream_loss(self):
        await self.preview_round(reconnect=True)
        self.route.reset.assert_called_once()
        self.args.live_frame.assert_not_called()

    async def test_results_must_match_role(self):
        self.identity.owns.side_effect = [True, False]
        await self.preview_round()
        self.args.live_frame.assert_called_once()
        self.assertEqual(self.args.live_frame.call_args.args[2], "battle")

    async def test_no_preview_on_lost_swipe_ack(self):
        with self.assertRaisesRegex(RuntimeError, "sequence"):
            await self.preview_round(bad_ack=True)
        self.args.live_frame.assert_not_called()

    async def test_preview_error_does_not_interrupt_or_repeat_actions(self):
        self.args.live_frame.side_effect = RuntimeError("preview unavailable")
        await self.preview_round()
        self.args.live_frame.assert_called_once()

    async def test_one_passive_wait_only_after_local_misses_discards_buffered_frames(self):
        observed = []

        def stamp(frame):
            # The decoder may reuse its buffer. Tag each observation independently.
            frame.image[350, 270, 0] = self.live.number

        self.route.match.side_effect = stamp

        def wait(phone, frame, identity, log, *, phase, previous, elapsed_ms, last_action):
            self.assertTrue(self.route.probe.called)
            self.assertGreaterEqual(frame.captured, 15.)
            self.assertEqual((phone, identity, log, phase), (self.phone, self.identity, self.log, "menu"))
            self.assertIsNone(last_action)
            self.assertFalse(np.shares_memory(previous, frame.image))
            self.assertEqual(elapsed_ms, (self.live.number - int(previous[350, 270, 0])) * 250)
            self.assertGreaterEqual(elapsed_ms, 5000)
            # Decoder keeps receiving frames while the model runs.
            self.live.number += 4
            self.live.now += 1.
            observed.append((len(self.live.requested), self.live.number))
            return "wait"

        with patch.object(vmos_unknown, "consult", side_effect=wait) as consult:
            self.assertEqual(await self.play(), 0)
        consult.assert_called_once()
        (index, latest), = observed
        self.assertEqual(self.live.requested[index], latest)
        self.phone.act.assert_not_called()
        self.phone.observe.assert_not_called()

    async def test_protected_previous_menu_vetoes_both_images(self):
        with (patch.object(vmos_unknown, "rectangles", return_value=[]),
              patch.object(vmos_unknown, "recognize", side_effect=[[], [{"text": "パスワード"}]]) as ocr,
              patch.object(vmos_unknown, "observe_menu") as observer, patch.object(vmos_unknown, "choose") as choose):
            await self.play()
        self.assertEqual(ocr.call_count, 2)
        observer.assert_not_called()
        choose.assert_not_called()
        self.log.unknown.assert_called_once_with("menu", image=None)
        self.phone.act.assert_not_called()

    async def test_event_tap_supplies_acknowledged_action_to_passive_observer(self):
        self.route.steps = ("special", "event_list", "collab", "difficulty", "depart")
        self.journey = Journey(2, steps=self.route.steps)
        page = ("event_list", dict(op="tap", x=20, y=50))
        self.route.match.side_effect = lambda _: None if self.phone.act.called else page
        self.route.acknowledge.side_effect = lambda _: setattr(self.route, "last_action", "collab")
        with (patch.object(vmos_unknown, "recognize", return_value=[]),
              patch.object(vmos_unknown, "observe_menu", return_value="wait") as observer):
            await self.play()
        self.phone.act.assert_called_once()
        self.route.acknowledge.assert_called_once_with(page)
        observer.assert_called_once()
        self.assertEqual(observer.call_args.kwargs["last_action"], "collab")

    async def test_aged_menu_is_not_supplied_as_history(self):
        self.route.ready = lambda window, now, runs: (now < 11 or now >= 22) and len(window.items) > 1
        with patch.object(vmos_unknown, "consult", return_value="stop") as consult:
            await self.play()
        consult.assert_called_once()
        self.assertEqual(consult.call_args.kwargs, {"phase": "menu"})
        self.phone.act.assert_not_called()

    async def test_known_menu_resets_episode_and_local_input_still_needs_fresh_frames(self):
        def menu(_):
            if 17 <= self.live.now < 18:
                return "dungeon", dict(op="tap", x=20, y=30)

        self.route.match.side_effect = menu
        with patch.object(vmos_unknown, "consult", return_value="wait") as consult:
            await self.play()
        self.assertEqual(consult.call_count, 2)
        self.assertTrue(self.log.known.called)
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=20, y=30))

    async def test_unknown_battle_requires_outcome_miss_and_stop_sends_nothing(self):
        self.journey.in_battle = True
        self.journey.started = 1
        with patch.object(vmos_unknown, "consult", return_value="stop") as consult:
            self.assertEqual(await self.play(), 0)
        self.assertTrue(self.route.read_outcome.called)
        self.route.probe.assert_not_called()
        consult.assert_called_once()
        self.assertEqual(consult.call_args.kwargs, {"phase": "battle"})
        self.assertIn("unknown_screen", [event.get("stopped") for event in self.events])
        self.phone.act.assert_not_called()
        self.args.live_frame.assert_not_called()

    async def test_local_clear_takes_priority_and_unrecognized_rewards_are_results(self):
        self.journey.in_battle = True
        self.journey.started = 1
        self.route.outcome.return_value = "clear"
        with patch.object(vmos_unknown, "consult", return_value="stop") as consult:
            self.assertEqual(await self.play(), 0)
        self.assertTrue(self.log.known.called)
        self.assertTrue(self.route.probe.called)
        consult.assert_called_once()
        self.assertEqual(consult.call_args.kwargs, {"phase": "results"})
        self.phone.act.assert_not_called()

    async def test_local_session_conflict_stops_without_upload(self):
        self.journey.in_battle = True
        self.journey.started = 1
        self.route.read_outcome.return_value = "session_conflict"
        with patch.object(vmos_unknown, "consult") as consult:
            await self.play()
        consult.assert_not_called()
        self.assertIn("session_conflict", [event.get("stopped") for event in self.events])
        self.phone.act.assert_not_called()

    async def test_scene_changes_restart_the_unknown_timer(self):
        def change_image(_):
            if self.live.number % 12 == 0:
                self.live.image[:] ^= 128

        self.route.match.side_effect = change_image
        with patch.object(vmos_unknown, "consult") as consult:
            await self.play()
        self.assertTrue(self.route.probe.called)
        consult.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_no_worker_log_or_positive_identity_never_consults(self):
        with patch.object(vmos_unknown, "consult") as consult:
            for missing in ("screen_log", "identity", "home", "owner"):
                with self.subTest(missing=missing):
                    self.live = Stream()
                    self.args.screen_log = None if missing == "screen_log" else self.log
                    self.args.identity = None if missing == "identity" else self.identity
                    self.journey.home_verified = missing != "home"
                    self.identity.owns.return_value = missing != "owner"
                    await self.play()
        consult.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_gaps_do_not_count_as_continuous_unknown(self):
        get = self.live.get

        async def paused(number, timeout):
            if number % 12 == 0:
                self.live.now += 1
            return await get(number, timeout)

        self.live.get = paused
        with patch.object(vmos_unknown, "consult") as consult:
            await self.play()
        self.assertTrue(self.route.probe.called)
        consult.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_departure_permit_excludes_passive_path(self):
        self.journey.permit = True
        with patch.object(vmos_unknown, "consult") as consult:
            await self.play()
        consult.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_sensitive_text_is_withheld_by_real_passive_guard(self):
        with (patch.object(vmos_unknown, "rectangles", return_value=[]),
              patch.object(vmos_unknown, "recognize", return_value=[{"text": "パスワード"}]),
              patch.object(vmos_unknown, "choose") as choose):
            await self.play()
        choose.assert_not_called()
        self.log.unknown.assert_called_once_with("menu", image=None)
        self.phone.act.assert_not_called()
