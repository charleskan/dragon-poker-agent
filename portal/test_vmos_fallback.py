"""Synthetic frames. Never contact OpenRouter or a handset."""
import json
import os
from time import monotonic
from unittest import TestCase
from unittest.mock import ANY, Mock, patch

import numpy as np
from requests import Response

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.vision_agent import MODEL, RecoveryDecision, VisionError, recover
from drapo.registration import Unrecognized, recognize
from .menu_session import MenuSession
from .vmos_fallback import choose, decide


def labels(*text):
    return [dict(text=s, confidence=.97, x=98, y=718, w=74, h=28) for s in text]


class FallbackTests(TestCase):
    def setUp(self):
        self.single = self.enterContext(patch("drapo.vision_agent.decide"))
        self.primary = self.enterContext(patch("portal.vmos_fallback.read_menu",
                                               return_value=Decision("unknown", 0, 0, None)))
        self.post = self.enterContext(patch("drapo.vision_agent.recover"))
        self.log = Mock()
        self.ocr = self.enterContext(patch("portal.vmos_fallback.recognize", return_value=labels("お知らせ", "閉じる")))
        self.enterContext(patch("portal.menu_session.recognize", self.ocr))
        self.im = np.zeros((1200, 540, 3), np.uint8)
        self.im[:70, :120] = 218
        self.im[720:746, 100:170:3] = 230
        self.frame = Frame(self.im, PACKAGE, 1080, 2400, 7, monotonic())
        self.next = Frame(self.im.copy(), PACKAGE, 1080, 2400, 8, monotonic())
        self.visit = Mock(sequence=7, menu_session=MenuSession())
        self.visit.runner.current = {}
        self.visit.runner.screen_log = self.log
        self.visit.runner.vmos_download = self.visit.runner.vmos_transfer = True
        self.visit.phone.cmd.return_value = b"mInputShown=false"
        self.visit.rental.lease = dict(restored=True, transfer_sent=True, transfer_confirmed=True)
        self.visit.capture.side_effect = self.capture
        self.reply()

    def capture(self):
        self.visit.sequence = self.next.seq
        return self.next

    def reply(self, action="tap", winner=None, gate=.99):
        choice = winner or action
        self.single.return_value = Decision(choice, .99, gate, None if winner else Box(.19, .60, .31, .62, .99))
        self.post.return_value = RecoveryDecision(choice, .99, gate, None, points=() if winner else (250, 610))

    def login(self):
        # These cases exercise the second opinion after an inconclusive first observation.
        self.visit.menu_session.reset()
        self.visit.menu_session.misses = 1
        return decide(self.visit, self.frame, deadline=monotonic() + 60)

    def test_single_compact_masked_image_and_dynamic_button_on_fresh_frame(self):
        proposal = self.login()
        self.assertEqual((proposal.kind, proposal.target), ("tap", (135, 732)))
        self.assertIs(proposal.frame, self.next)
        self.post.assert_called_once()
        (observation,), = self.post.call_args.args
        image = observation.image
        self.assertGreater(self.post.call_args.kwargs["timeout"], 55)
        self.assertNotIn("options", self.post.call_args.kwargs)
        self.log.unknown.assert_called_once_with("login", image=None)
        self.log.decision.assert_called_once_with(model=MODEL, action="tap", outcome="proposed", reason="",
                                                  confidence=.99, elapsed_ms=ANY, called=True,
                                                  input_tokens=0, cost=None, phase="login", frame_ids=[7], frame_ages_ms=[0],
                                                  duplicates=0, span_ms=0)
        self.assertEqual(image.shape, (1200, 540, 3))
        self.assertFalse(image[:30, :50].any())
        self.assertTrue(self.im[:30, :50].all())
        self.visit.tap.assert_not_called()
        self.visit.rental.update.assert_called_once_with()

    def test_before_transfer_only_opens_verified_title(self):
        self.visit.rental.lease = dict(restored=True)
        self.ocr.return_value = labels("TOUCH START", "機種変更はこちら")
        self.reply("transfer")
        proposal = decide(self.visit, self.frame, before_transfer=True)
        self.assertEqual(proposal.kind, "transfer")
        self.single.assert_called_once_with(ANY, {"transfer"}, phase="transfer")
        self.primary.assert_not_called()
        self.post.assert_not_called()
        self.log.unknown.assert_called_once_with("transfer", image=None)
        self.assertIs(proposal.frame, self.next)
        self.visit.tap.assert_not_called()

    def test_primary_notice_after_download_needs_a_fresh_target(self):
        self.visit.rental.lease["download_sent"] = True
        self.primary.return_value = self.post.return_value
        proposal = decide(self.visit, self.frame, deadline=monotonic() + 60)
        self.assertEqual((proposal.kind, proposal.source, proposal.target), ("tap", "jev", (135, 732)))
        self.assertIs(proposal.frame, self.next)
        self.assertEqual(set(self.primary.call_args.kwargs["options"]), {"tap", "home"})
        self.ocr.assert_called_once_with(self.im)
        self.post.assert_not_called()
        self.visit.tap.assert_not_called()

    def test_failed_ocr_keeps_the_latest_frame_and_gesture(self):
        self.visit.rental.lease["download_sent"] = True
        session = self.visit.menu_session
        session.frames.observe(np.full_like(self.im, 150), 6, self.frame.captured - 1)
        session.frames[-1].image[:71] = 0
        session.frames[-1].image[-24:] = 0
        session.review_source = "model"
        self.ocr.side_effect = Unrecognized("local OCR failure")
        result = decide(self.visit, self.frame, deadline=monotonic() + 60)
        self.assertEqual(result.gesture, dict(op="tap", x=135, y=732))
        self.assertEqual([frame.seq for frame in self.post.call_args.args[0]], [7])
        self.primary.assert_not_called()
        self.visit.tap.assert_not_called()

    @patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fake")
    @patch("requests.adapters.HTTPAdapter.send")
    def test_secondary_schema_and_fresh_proposal_using_mocked_http(self, send):
        self.post.side_effect = recover
        response = send.return_value = Response()
        response.status_code = 200
        function = dict(name="tap", arguments=json.dumps(dict(x=250, y=610)))
        message = dict(role="assistant", tool_calls=[dict(type="function", function=function)])
        response._content = json.dumps(dict(model=MODEL, choices=[dict(message=message, finish_reason="tool_calls")])).encode()
        self.ocr.return_value = labels("お知らせ", "閉じる", "PrivateMarker")
        deadline = monotonic() + 60
        prior = Frame(self.im.copy(), PACKAGE, 1080, 2400, 6, self.frame.captured - 1)
        prior.image[600:700] = 170
        self.visit.sequence = prior.seq
        self.assertEqual(decide(self.visit, prior, deadline=deadline).kind, "wait")
        send.assert_not_called()
        self.visit.sequence = self.frame.seq
        result = decide(self.visit, self.frame, deadline=deadline)
        self.assertEqual(self.primary.call_count, 2)
        self.assertEqual(result.target, (135, 732))
        self.assertIs(result.frame, self.next)
        send.assert_called_once()
        request, = send.call_args.args
        self.assertNotIn(b"PrivateMarker", request.body)
        body = json.loads(request.body)
        self.assertEqual(body["model"], MODEL)
        text, *images = body["messages"][1]["content"]
        self.assertEqual(len(images), 2)
        self.assertEqual(json.loads(text["text"])["frame_ages_ms"], [1000, 0])
        entry = self.log.decision.call_args.kwargs
        self.assertEqual((entry["outcome"], entry["frame_ids"], entry["frame_ages_ms"]),
                         ("proposed", [6, 7], [1000, 0]))

    @patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fake")
    @patch("requests.adapters.HTTPAdapter.send")
    def test_repeated_observation_only_uploads_and_logs_the_latest_frame(self, send):
        self.post.side_effect = recover
        response = send.return_value = Response()
        response.status_code = 200
        function = dict(name="screenshot", arguments="{}")
        message = dict(role="assistant", tool_calls=[dict(type="function", function=function)])
        response._content = json.dumps(dict(model=MODEL, choices=[dict(message=message, finish_reason="tool_calls")])).encode()
        session = self.visit.menu_session
        for seq in range(1, 7):
            session.read(np.full_like(self.im, seq * 25), phase="results", goal="Observe", options={},
                         seq=seq, at=seq, reader=None, screen_log=self.log, memory=None, deadline=monotonic()+30)
            self.assertEqual(session.review().choice, "wait")
            body = json.loads(send.call_args.args[0].body)
            context, image = body["messages"][1]["content"]
            self.assertEqual(image["type"], "image_url")
            self.assertEqual(json.loads(context["text"])["frame_ages_ms"], [0])
            entry = self.log.decision.call_args.kwargs
            self.assertEqual((entry["frame_ids"], entry["frame_ages_ms"]), ([seq], [0]))

    def test_download_completion_text_does_not_block_the_next_ok(self):
        self.ocr.return_value = labels("データのダウンロードが完了しました", "OK")
        self.visit.rental.lease["download_sent"] = True
        self.visit.runner.vmos_download = False
        self.assertEqual(self.login().gesture, dict(op="tap", x=135, y=732))
        self.ocr.assert_called_once_with(self.im)
        self.post.assert_called_once()

    def test_spent_download_permission_returns_control_to_agent_without_repeating_input(self):
        self.ocr.return_value = labels("Now Loading", "ゲームデータのダウンロード", "キャンセル", "OK")
        self.visit.rental.lease["download_sent"] = True
        with patch("portal.vmos_fallback.download_point", return_value=(135, 732)):
            self.assertEqual(self.login().kind, "wait")
        self.assertEqual(self.visit.menu_session.review_source, "model")
        self.assertIn("Do not initiate another download", self.post.call_args.kwargs["goal"])
        self.visit.sequence = self.frame.seq
        self.visit.rental.lease["download_sent"] = False
        self.visit.runner.vmos_download = False
        self.assertEqual(self.login().kind, "wait")
        self.visit.sequence = self.frame.seq
        self.visit.runner.vmos_download = True
        self.assertEqual(self.login().kind, "download")

    def test_new_public_prompt_accepts_gesture_without_close_label_or_download_permission(self):
        self.visit.runner.vmos_download = False
        self.ocr.return_value = labels("新しいイラスト", "春の風景")
        self.reply(winner="wait")
        self.assertEqual(self.login().kind, "wait")
        self.log.unknown.assert_called_once_with("login", image=None)
        self.reply()
        self.assertEqual(self.login().gesture, dict(op="tap", x=135, y=732))

    def test_nonblank_unknown_without_readable_labels_can_receive_a_tap(self):
        self.ocr.return_value = []
        self.reply(winner="wait")
        self.assertEqual(self.login().kind, "wait")
        self.post.assert_called_once()
        self.visit.capture.assert_not_called()
        self.reply()
        self.assertEqual(self.login().kind, "tap")

    @patch.dict(os.environ, DRAPO_COMPONENT="worker")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_cloud_reader_coordinates_match_normalized_model_box(self, run):
        self.ocr.side_effect = recognize
        run.return_value.stdout = "header\n5\t1\t1\t1\t1\t1\t196\t1436\t148\t56\t97\t閉じる\n".encode()
        self.assertEqual(self.login().target, (135, 732))
        self.assertEqual(run.call_count, 2)
        self.assertIn("jpn+eng", run.call_args.args[0])

    def test_passive_gameplay_dispatch_excludes_all_actions(self):
        with self.assertRaises(JevError):
            choose("login", self.im, set())
        self.reply(winner="wait")
        self.assertEqual(choose("login", self.im, set()).choice, "wait")
        self.reply(winner="stop")
        self.assertEqual(choose("login", self.im, set()).choice, "stop")
        self.assertEqual(self.single.call_args.args[1], set())
        self.post.assert_not_called()

    def test_no_old_game_tool_can_authorize_a_download(self):
        self.ocr.return_value = labels("データのダウンロード", "OK")
        self.reply("download")
        self.assertEqual(self.login().kind, "wait")
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "invalid")
        self.visit.capture.assert_not_called()
        self.visit.tap.assert_not_called()

    def test_gemini_can_close_a_new_notice_regardless_of_item_and_background_labels(self):
        self.ocr.return_value = [*labels("竜石 × 1個 プレゼント!!", "ガチャ", "広告", "閉じる"),
                                 dict(labels("購入")[0], x=340, y=220)]
        self.assertEqual(self.login().kind, "tap")
        self.primary.assert_called_once()
        self.post.assert_called_once()

    def test_another_identical_glyph_outside_the_chosen_control_does_not_veto_it(self):
        self.ocr.return_value = [*labels("×"), dict(labels("×")[0], x=300, y=400)]
        self.assertEqual(self.login().target, (135, 732))
        self.assertEqual(self.ocr.call_count, 2)

    def test_unconfirmed_transfer_and_active_form_stay_out_of_navigation(self):
        self.visit.rental.lease = dict(restored=True)
        for rows in (labels("unknown"), labels("TOUCH START", "機種変更はこちら", "パスワード")):
            self.ocr.return_value = rows
            with self.assertRaises(Unrecognized):
                decide(self.visit, self.frame, before_transfer=True)
        self.ocr.return_value = labels("TOUCH START", "機種変更はこちら")
        self.im[512:542, 95:441] = 255
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame, before_transfer=True)
        self.im[512:542, 95:441] = 0
        for state in (b"mInputShown=true", b"", b"mInputShown=false mInputShown=true"):
            self.visit.phone.cmd.return_value = state
            with self.assertRaises(Unrecognized):
                decide(self.visit, self.frame, before_transfer=True)
        self.single.assert_not_called()
        self.primary.assert_not_called()
        self.post.assert_not_called()
        self.assertTrue(all(x.kwargs["image"] is None for x in self.log.unknown.call_args_list))

    def test_agent_can_back_out_when_jev_abstains_on_purchase(self):
        self.ocr.return_value = labels("竜石を購入", "OK")
        self.primary.return_value = Decision("stop", .9, 0, None)
        self.post.return_value = RecoveryDecision("back", None, None, None)
        self.assertEqual(self.login().gesture, {"op": "back"})
        self.post.assert_called_once()
        self.visit.tap.assert_not_called()

    def test_no_upload_when_transfer_state_is_not_confirmed(self):
        self.visit.runner.current["transferStep"] = "submitted"
        with self.assertRaises(Unrecognized):
            self.login()
        self.visit.runner.current.clear()
        for flag in ("transfer_sent", "transfer_confirmed", "restored"):
            with patch.dict(self.visit.rental.lease, {flag: False}), self.assertRaises(Unrecognized):
                self.login()
        self.visit.rental.lease["imported"] = True
        with self.assertRaises(Unrecognized):
            self.login()
        self.primary.assert_not_called()
        self.post.assert_not_called()

    def test_wait_loading_or_stop_never_captures_for_input(self):
        self.visit.rental.lease["download_sent"] = True
        self.ocr.return_value = []
        self.reply(winner="wait")
        with patch.object(self.frame, "image", np.zeros_like(self.im)):
            self.assertEqual(self.login().kind, "wait")
        self.post.assert_called_once()
        self.assertFalse(self.post.call_args.args[0][-1].image.any())
        self.ocr.return_value = labels("データダウンロード中")
        self.reply(winner="wait")
        self.assertEqual(self.login().kind, "wait")
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "waiting")
        self.reply(winner="stop")
        with self.assertRaises(Unrecognized):
            self.login()
        self.visit.capture.assert_not_called()
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "stopped")

    def test_provider_outage_bad_tool_and_incomplete_tap_never_send_input(self):
        outage = VisionError("unavailable", called=False)
        outage.args = ("UNTRUSTED",)
        self.post.side_effect = outage
        with self.assertRaises(Unrecognized):
            self.login()
        self.assertNotIn("UNTRUSTED", str(self.log.decision.call_args))
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "failed")
        self.assertFalse(self.log.decision.call_args.kwargs["called"])
        self.post.side_effect = None
        self.post.return_value = None
        self.assertEqual(self.login().kind, "wait")
        self.assertTrue(self.log.decision.call_args.kwargs["called"])
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "invalid")
        self.post.return_value = Decision("tap", .99, 1, None)
        self.assertEqual(self.login().kind, "wait")
        self.visit.capture.assert_not_called()

    def test_device_tool_does_not_require_secondary_model_scores(self):
        self.reply(gate=0.)
        self.assertEqual(self.login().target, (135, 732))

    def test_agent_can_correct_malformed_calls_within_the_same_task_budget(self):
        self.post.side_effect = [VisionError("tool_args", called=True), VisionError("invalid", called=True),
                                 RecoveryDecision("finish", None, None, None)]
        deadline = monotonic() + 60
        self.visit.menu_session.misses = 1
        for seq, expected in enumerate(("wait", "wait", "home"), start=7):
            self.visit.sequence = seq
            frame = Frame(self.im.copy(), PACKAGE, 1080, 2400, seq, monotonic())
            self.assertEqual(decide(self.visit, frame, deadline=deadline).kind, expected)
        self.assertEqual(self.visit.menu_session.until, deadline)
        self.assertIn("malformed", self.post.call_args.kwargs["goal"])
        self.primary.assert_called_once()
        self.visit.capture.assert_not_called()

    def test_animation_and_ocr_labels_do_not_override_agent_tap(self):
        self.next.image[720:746, 100:170] = 0
        self.assertEqual(self.login().gesture, dict(op="tap", x=135, y=732))
        self.next.image[:] = self.im
        self.visit.sequence = self.frame.seq
        self.ocr.side_effect = [labels("お知らせ", "閉じる"), labels("パスキー", "閉じる")]
        self.assertEqual(self.login().gesture, dict(op="tap", x=135, y=732))
        self.visit.tap.assert_not_called()
