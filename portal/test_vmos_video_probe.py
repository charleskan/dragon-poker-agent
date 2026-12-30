from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase

from drapo.device import PACKAGE
from .provision import SetupError
from .screen_log import ScreenLog
from .vmos_runtime import VIDEO_SECONDS, VMOS, valid_video_stats


class VideoProbeTests(SimpleTestCase):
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
        self.phone.foreground.return_value = PACKAGE
        identity = Mock()
        identity.owns.return_value = True
        self.args = SimpleNamespace(quest="stage", runs=1, quest_entry=SimpleNamespace(event=True), identity=identity,
                                    visual_route=SimpleNamespace(identity=identity), vmos_until=self.phone.deadline,
                                    screen_log=log)
        self.live = self.enterContext(patch("portal.vmos_runtime.run_live", new=AsyncMock(return_value=1)))
        self.enterContext(patch("portal.game_memory.game_version"))
        self.enterContext(patch("portal.vmos_update.check_prompt"))
        self.observe = Mock(return_value=self.stats)
        self.enterContext(patch.dict("sys.modules", {"scripts.vmos_video": SimpleNamespace(observe_video=self.observe)}))

    def session(self):
        return self.vm.session(self.phone, self.rental, self.args, None, self.runner.stop)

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
