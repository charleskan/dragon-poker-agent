from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import uuid4

from django.test import SimpleTestCase

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from scripts.vmos_android import V08
from .provision import SetupError
from .screen_log import ScreenLog
from .vmos_runtime import VIDEO_SECONDS, VMOS, _LiveGuard, valid_live_video_stats, valid_video_stats


class VideoProbeTests(SimpleTestCase):
    focus = f"  mCurrentFocus=Window{{123abc u0 {PACKAGE}/.MainActivity}}\n".encode()
    live_reply = b"fixture\n" + focus + b"FOCUS_OK\n"

    def setUp(self):
        self.stats = dict(code=0, fresh=210, late=0, span_ms=209000, pts_span_ms=209000,
                          gap_ms=1000, lag_ms=0, first_ms=100)
        self.log = log = ScreenLog(uuid4(), "worker")
        log.trace_selection = True
        log.start_round(1)
        log.remember(object())
        self.data = dict(id="stage", phase="returned", count=1, done=1, sent=3, verified=3, outcome_unknown=True)
        self.runner = SimpleNamespace(
            current=self.data, action="run", job_id=log.job_id, execution=log.execution, update=Mock(), set_device=Mock(),
            leg_count=1, round_offset=0, screen_log=log, memory=Mock(), router=SimpleNamespace(counts={"nav_menu_confirmed": 1}),
            neutral_returned=True, loss_returned=False, neutral_conflict=False, stop=Event(), finish=Event(),
            video_probe=True, video_probe_allowed=Mock(return_value=True))
        self.vm = VMOS(SimpleNamespace(device="original", pool={"bound": True}), self.runner)
        self.rental = SimpleNamespace(update=Mock(), just_restored=False, lease=dict(verified=True, assigned="original"))
        self.phone = Mock(deadline=monotonic()+1200, screen_log=log)
        self.phone.foreground = Mock(return_value=PACKAGE)
        identity = Mock()
        identity.owns.return_value = True
        self.args = SimpleNamespace(quest="stage", runs=1, quest_entry=SimpleNamespace(event=True), identity=identity,
                                    visual_route=SimpleNamespace(identity=identity), vmos_until=self.phone.deadline,
                                    screen_log=log)
        self.live = self.enterContext(patch("portal.vmos_runtime.run_live", new=AsyncMock(return_value=1)))
        self.enterContext(patch("portal.game_memory.game_version"))
        self.enterContext(patch("portal.vmos_update.check_prompt"))
        self.observe = Mock(return_value=self.stats)
        self.source = Mock()
        video = SimpleNamespace(observe_video=self.observe, live_video=self.source)
        self.enterContext(patch.dict("sys.modules", {"scripts.vmos_video": video}))

    def session(self):
        return self.vm.session(self.phone, self.rental, self.args, None, self.runner.stop)

    def enable_live(self):
        self.runner.video_probe = False
        self.runner.live_video = True
        self.runner.live_video_allowed = Mock(return_value=True)
        self.runner.same_slot = str(uuid4())
        self.runner.worker_until = monotonic()+1200
        self.log.round = "0"
        self.data.clear()
        self.data.update(id="stage", count=1, done=0, sent=0, verified=0, phase="check")

        async def live(phone, args, stop):
            self.assertIs(args.live_source, self.source.return_value)
            args.live_source = None
            original, guard, stats = self.source.call_args.args
            self.assertIs(original, self.phone)
            self.assertIs(phone.live_guard, guard)
            stats.update(self.stats)
            return 1

        self.live.side_effect = live

    def test_live_video_requires_the_authorized_original_single_run(self):
        self.enable_live()
        for obj, field, value in (
                (self.runner, "same_slot", None), (self.runner, "leg_count", 2), (self.runner, "round_offset", 1),
                (self.runner, "worker_until", monotonic()+60), (self.runner, "execution", "other"),
                (self.log, "trace_selection", False), (self.rental, "just_restored", True),
                (self.rental, "lease", dict(verified=True, assigned="other")),
                (self.phone, "foreground", Mock(return_value="other")),
                (self.runner, "live_video_allowed", Mock(return_value=False))):
            with self.subTest(field=field), patch.object(obj, field, value), self.assertRaises(Unrecognized):
                self.session()
        for change in (dict(sent=False), dict(count=True), dict(done=1), dict(verified=1)):
            with patch.dict(self.data, change), self.assertRaises(Unrecognized):
                self.session()
        self.live.assert_not_awaited()
        self.source.assert_not_called()
        self.phone.act.assert_not_called()
        self.assertNotIn("liveVideoStats", self.data)
        self.runner.live_video_allowed.reset_mock()
        self.assertEqual(self.session(), 1)
        self.source.assert_called_once()
        self.live.assert_awaited_once()
        self.observe.assert_not_called()
        self.assertEqual(self.data["liveVideoStats"], self.stats)
        self.assertIsNot(self.data["liveVideoStats"], self.stats)
        self.assertEqual(self.runner.live_video_allowed.call_args_list[0].args, (655,))
        self.assertTrue(self.phone.live_guard.ended.is_set())

    def test_live_identity_or_clean_start_failure_does_not_quarantine(self):
        self.enable_live()
        self.live.side_effect = RuntimeError
        with self.assertRaises(Unrecognized):
            self.session()
        self.assertNotIn("liveVideoStats", self.data)
        del self.args.live_source

        async def closed(phone, args, stop):
            args.live_source = None
            self.source.call_args.args[2]["code"] = 9
            raise RuntimeError

        self.live.side_effect = closed
        with self.assertRaises(Unrecognized):
            self.session()
        self.assertEqual(self.data["liveVideoStats"]["code"], 9)
        self.assertFalse(getattr(self.runner, "pool_conflict", False))

    def test_live_completed_round_keeps_result_after_confirmed_cleanup(self):
        self.enable_live()
        self.stats["code"] = 9
        self.assertEqual(self.session(), 1)
        self.assertEqual(self.data["liveVideoStats"]["code"], 9)

    def test_live_unconfirmed_cleanup_quarantines(self):
        self.enable_live()
        self.stats["code"] = 8
        with self.assertRaises(SetupError):
            self.session()
        self.assertIs(self.runner.pool_conflict, True)
        self.assertIs(self.runner.pool_closed, False)

    def test_live_stats_allow_longer_sessions_but_never_zero_span_success(self):
        limit = dict(self.stats, fresh=2, span_ms=630000, pts_span_ms=635000, lag_ms=630000)
        self.assertTrue(valid_live_video_stats(limit))
        for change in (dict(fresh=True), dict(fresh=1), dict(span_ms=0), dict(pts_span_ms=0),
                       dict(span_ms=630001), dict(pts_span_ms=635001), dict(lag_ms=630001), dict(extra=1)):
            self.assertFalse(valid_live_video_stats(limit | change))

    def test_live_inputs_reauthorize_inside_commit_and_stop_after_revocation(self):
        phone = V08("offline", "fixture")
        phone.cmd = Mock(return_value=self.live_reply)
        phone.screen_log = self.log
        phone.sequence = 1
        frame = SimpleNamespace(package=PACKAGE, seq=1, captured=9.95)
        self.runner.live_video_allowed = allowed = Mock(side_effect=[True, False])
        phone.live_guard = _LiveGuard(self.runner, 630)
        with self.assertRaises(RuntimeError):
            phone.act(dict(op="open_app", package=PACKAGE))
        before = Mock()
        tap = dict(op="tap", x=120, y=240)
        with patch("scripts.vmos_android.time") as clock:
            clock.monotonic.side_effect = [10., 10.02, 10.13]
            self.assertEqual(phone.act(tap, frame=frame, before_input=before), {"seq": 2})
        expected = dict(live_prepares=1, live_frames=1, live_check_ms=20, live_auth_ms=110, live_frame_ms=180)
        self.assertEqual(self.log.counts, expected)
        query, injection = phone.cmd.call_args_list
        shell, command = query.args
        self.assertEqual(shell, "shell")
        for part in ("settings get secure android_id", "dumpsys window", "mCurrentFocus=", "FOCUS_OK"):
            self.assertIn(part, command)
        self.assertNotIn("fixture", command)
        self.assertEqual(injection, call("shell", "input", "tap", 120, 240))
        phone.cmd.reset_mock()
        frame.seq = 2
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                phone.act(tap, frame=frame)
        self.assertEqual(allowed.call_count, 2)
        self.assertEqual(self.log.counts, expected)
        before.assert_called_once_with()
        self.runner.live_video_allowed = Mock(return_value=True)
        phone.live_guard = _LiveGuard(self.runner, 630)

        def expire():
            self.runner.live_video_allowed.assert_called_once()
            raise RuntimeError("expired decision")

        with patch("scripts.vmos_android.time") as clock:
            clock.monotonic.side_effect = [11., 11.02, 11.5, 12., 12.01, 12.03]
            frame.captured = 11.
            with self.assertRaisesRegex(RuntimeError, "expired decision"):
                phone.act(tap, frame=frame, before_input=expire)
            frame.captured = None
            with self.assertRaises(RuntimeError):
                phone.act(tap, frame=frame, before_input=phone.live_guard.ended.set)
        self.assertEqual(phone.sequence, 2)
        self.assertTrue(all(item == query for item in phone.cmd.call_args_list))
        self.assertEqual(self.log.counts, dict(live_prepares=3, live_frames=2, live_check_ms=50,
                                               live_auth_ms=610, live_frame_ms=680))
        self.assertTrue(all(type(v) is int for v in self.log.counts.values()))

    def test_live_check_rejects_ambiguous_focus_wrong_identity_and_query_failure(self):
        phone = V08("offline", "fixture")
        phone.sequence = 1
        frame = SimpleNamespace(package=PACKAGE, seq=1)
        self.runner.live_video_allowed = Mock(return_value=True)
        phone.live_guard = _LiveGuard(self.runner, 630)
        good = self.live_reply
        for i, response in enumerate((
                b"", good.removeprefix(b"fixture\n"), good.replace(b"fixture", b"other"),
                good.replace(self.focus, b"mCurrentFocus=null\n"), good.removesuffix(b"FOCUS_OK\n"),
                good + b"FOCUS_OK\n", good.replace(self.focus, self.focus * 2),
                good.replace(PACKAGE.encode(), PACKAGE.encode() + b".other"),
                good.replace(b"/.MainActivity", b""), good + b"extra\n",
                good.replace(b"123abc", b"\xff"), good.replace(b"123abc", b"a"*1024),
                TimeoutError("fixture"))):
            with self.subTest(i=i):
                phone.cmd = Mock(side_effect=[response])
                phone.screen_log = Mock(counts={})
                with self.assertRaises(RuntimeError) as error:
                    phone.act(dict(op="back"), frame=frame)
                self.assertNotIn("fixture", str(error.exception))
                phone.cmd.assert_called_once()
                phone.screen_log.remember.assert_called_once_with(None)
                self.assertEqual(phone.screen_log.counts, {})
                self.assertEqual(phone.sequence, 1)
        self.runner.live_video_allowed.assert_not_called()

    def test_standard_v08_keeps_separate_pin_and_foreground_checks(self):
        phone = V08("offline", "fixture")
        phone.sequence = 1
        phone.cmd = Mock(side_effect=[b"fixture\n", self.focus, b""])
        self.assertEqual(phone.act(dict(op="back"), frame=SimpleNamespace(package=PACKAGE, seq=1)), {"seq": 2})
        self.assertEqual(phone.cmd.call_args_list, [
            call("shell", "settings", "get", "secure", "android_id"),
            call("shell", "dumpsys", "window"),
            call("shell", "input", "keyevent", "KEYCODE_BACK")])

    def test_after_original_stream_only_same_phone_and_no_image_input_or_log_change(self):
        calls = []

        async def live(*args):
            calls.append("open")
            try:
                return 1
            finally:
                calls.append("closed")

        def observe(phone, stop):
            calls.append("probe")
            self.assertIs(phone, self.phone)
            self.assertIsNone(phone.screen_log)
            self.assertLessEqual(phone.deadline, monotonic()+VIDEO_SECONDS)
            self.assertFalse(stop.is_set())
            return self.stats

        self.live.side_effect = live
        self.observe.side_effect = observe
        self.assertEqual(self.session(), 1)
        self.assertEqual(calls, ["open", "closed", "probe"])
        self.assertEqual(self.data["videoStats"], self.stats)
        self.assertIsNot(self.data["videoStats"], self.stats)
        self.assertIs(self.phone.screen_log, self.log)
        self.assertEqual(self.phone.deadline, self.args.vmos_until)
        self.args.identity.owns.assert_called_once_with(self.log._latest)
        self.phone.act.assert_not_called()
        self.phone.observe.assert_not_called()
        self.phone.image.assert_not_called()

    def test_only_authorized_verified_single_return_and_sufficient_time(self):
        for obj, field, value in (
                (self.runner, "video_probe", False), (self.runner, "video_probe", 1),
                (self.runner, "round_offset", 1), (self.runner, "neutral_conflict", True),
                (self.runner, "neutral_returned", False), (self.runner, "leg_count", 2),
                (self.runner, "execution", "other"), (self.runner, "job_id", uuid4()),
                (self.runner.router, "counts", {}), (self.runner.router, "counts", {"nav_menu_confirmed": 1, "agentInputs": 1}),
                (self.log, "trace_selection", False),
                (self.log, "failed", True), (self.log, "round", "2"), (self.log, "_latest", None),
                (self.rental, "just_restored", True)):
            with self.subTest(field=field), patch.object(obj, field, value):
                self.session()
        for mock in (self.live, self.args.identity.owns, self.runner.video_probe_allowed):
            with self.subTest(mock=mock):
                prior, mock.return_value = mock.return_value, False
                self.session()
                mock.return_value = prior
        for changes in (dict(verified=2), dict(sent=True), dict(count=2), dict(phase="battle"), dict(victories=1)):
            with self.subTest(changes=changes), patch.dict(self.data, changes):
                self.session()
        self.phone.foreground.side_effect = [PACKAGE, "other"]
        self.session()
        self.phone.foreground.side_effect = None
        self.live.side_effect = lambda *args: setattr(self.args, "vmos_until", monotonic()+230) or 1
        self.assertEqual(self.session(), 1)
        self.observe.assert_not_called()
        self.assertNotIn("videoStats", self.data)
        self.assertIs(self.phone.screen_log, self.log)

    def test_known_outcomes_and_clean_probe_errors_keep_run_result(self):
        self.runner.neutral_returned = False
        self.runner.neutral_conflict = True
        self.data.pop("outcome_unknown")
        for loss, code in ((True, 3), (False, 9)):
            self.runner.loss_returned = loss
            self.data["victories"] = int(not loss)
            self.observe.return_value = dict(self.stats, code=code)
            self.assertEqual(self.session(), 1)
            self.assertEqual(self.data.pop("videoStats")["code"], code)

    def test_stop_finish_revocation_and_authorization_error_end_only_the_probe(self):
        def observe(phone, stop):
            for _ in range(10):
                self.assertFalse(stop.is_set())
            self.assertEqual(self.runner.video_probe_allowed.call_count, 1)
            if cause in ("stop", "finish"):
                getattr(self.runner, cause).set()
            else:
                stop.next_check = 0
                if cause == "foreground":
                    phone.foreground.return_value = "other"
                else:
                    self.runner.video_probe_allowed.side_effect = [False if cause == "revoked" else OSError]
            self.assertTrue(stop.is_set())
            return dict(self.stats, code=1)

        self.observe.side_effect = observe
        for cause in ("stop", "finish", "revoked", "error", "foreground"):
            with self.subTest(cause=cause):
                self.runner.stop.clear()
                self.runner.finish.clear()
                self.runner.video_probe_allowed.reset_mock(side_effect=True)
                self.assertEqual(self.session(), 1)
                self.assertEqual(self.data.pop("videoStats")["code"], 1)

    def test_unconfirmed_cleanup_isolated_without_fabricating_a_receipt(self):
        for result in (dict(self.stats, code=8), dict(self.stats, raw="unexpected"), RuntimeError):
            self.data.pop("videoStats", None)
            self.runner.pool_conflict = False
            self.observe.side_effect = [result]
            with self.assertRaises(SetupError):
                self.session()
            self.assertIs(self.runner.pool_conflict, True)
            self.assertIs(self.runner.pool_closed, False)
            self.assertIs(self.phone.screen_log, self.log)
            self.assertEqual(self.data.get("videoStats"), result if isinstance(result, dict) and result["code"] == 8 else None)

    def test_only_eight_bounded_integers_and_both_success_spans(self):
        for change in (dict(code=-1), dict(code=10), dict(fresh=True), dict(fresh=1), dict(late=-1),
                       dict(span_ms=180000), dict(pts_span_ms=180000), dict(gap_ms=5001),
                       dict(lag_ms=210001), dict(first_ms=8001), dict(extra=1)):
            self.assertFalse(valid_video_stats(dict(self.stats, **change)))
        self.assertFalse(valid_video_stats({}))
        self.assertTrue(valid_video_stats(self.stats))
