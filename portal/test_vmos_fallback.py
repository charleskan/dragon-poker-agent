"""Synthetic frames. Never contact OpenRouter or a handset."""
import json
import os
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from requests import Response

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.vision_agent import MODEL, decide as vision_decide
from drapo.registration import Unrecognized, recognize
from .vmos_fallback import choose, decide


def labels(*text):
    return [dict(text=s, confidence=.97, x=98, y=718, w=74, h=28) for s in text]


class FallbackTests(TestCase):
    def setUp(self):
        self.post = self.enterContext(patch("drapo.vision_agent.decide"))
        self.log = Mock()
        self.ocr = self.enterContext(patch("portal.vmos_fallback.recognize", return_value=labels("お知らせ", "閉じる")))
        self.im = np.zeros((1200, 540, 3), np.uint8)
        self.im[:70, :120] = 218
        self.im[720:746, 100:170:3] = 230
        self.frame = Frame(self.im, PACKAGE, 1080, 2400, 7, monotonic())
        self.next = Frame(self.im.copy(), PACKAGE, 1080, 2400, 8, monotonic())
        self.visit = Mock(sequence=7)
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

    def reply(self, action="notice", winner=None, gate=.99, left=.19, right=.31):
        self.post.return_value = Decision(winner or action, .99, gate, Box(left, .60, right, .62, .99),
                                          elapsed_ms=81, probability=.98)

    def test_single_compact_masked_image_and_dynamic_button_on_fresh_frame(self):
        proposal = decide(self.visit, self.frame)
        self.assertEqual((proposal.kind, proposal.point), ("notice", (135, 732)))
        self.assertIs(proposal.frame, self.next)
        self.post.assert_called_once()
        image, actions = self.post.call_args.args
        self.assertEqual(actions, {"notice", "download"})
        self.log.unknown.assert_called_once_with("login", image=image)
        self.log.decision.assert_called_once_with(model=MODEL, action="notice", outcome="proposed", reason="",
                                                  confidence=.99, elapsed_ms=81, called=True)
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
        self.assertEqual(self.log.unknown.call_args.args, ("transfer",))
        self.assertIs(proposal.frame, self.next)
        self.visit.tap.assert_not_called()

    @patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fake")
    @patch("requests.adapters.HTTPAdapter.send")
    def test_secondary_schema_and_fresh_proposal_using_mocked_http(self, send):
        self.post.side_effect = vision_decide
        response = send.return_value = Response()
        response.status_code = 200
        content = dict(choice="notice", reason="public_notice", confidence=.99, probability=.98,
                       valid=.99, box_confidence=.99, box_2d=[600, 190, 620, 310])
        message = dict(role="assistant", content=json.dumps(content))
        response._content = json.dumps(dict(model=MODEL, choices=[dict(message=message, finish_reason="stop")])).encode()
        self.ocr.return_value = labels("お知らせ", "閉じる", "PrivateMarker")
        result = decide(self.visit, self.frame)
        self.assertEqual(result.point, (135, 732))
        self.assertIs(result.frame, self.next)
        send.assert_called_once()
        request, = send.call_args.args
        self.assertNotIn(b"PrivateMarker", request.body)
        self.assertEqual(json.loads(request.body)["model"], MODEL)
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "proposed")

    def test_game_data_without_size_and_no_repeat(self):
        self.ocr.return_value = labels("Now Loading", "ゲームデータのダウンロード", "OK")
        self.reply("download")
        self.visit.rental.lease["download_sent"] = True
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.assertEqual(self.post.call_args.args[1], {"notice"})
        self.post.reset_mock()
        self.visit.rental.lease["download_sent"] = False
        self.visit.runner.vmos_download = False
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.post.assert_not_called()
        self.visit.runner.vmos_download = True
        self.assertEqual(decide(self.visit, self.frame).kind, "download")

    def test_new_public_prompt_reaches_model_but_a_tap_still_needs_local_proof(self):
        self.ocr.return_value = labels("新しいイラスト", "春の風景")
        self.reply(winner="wait")
        self.assertEqual(decide(self.visit, self.frame).kind, "wait")
        self.assertEqual(self.post.call_args.args[1], {"notice", "download"})
        self.assertEqual(self.log.unknown.call_args.kwargs["image"].shape, (1200, 540, 3))
        self.reply("notice")
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.visit.capture.assert_not_called()
        self.ocr.return_value = labels("新しいイラスト", "閉じる")
        self.assertEqual(decide(self.visit, self.frame).kind, "notice")

    def test_nonblank_unknown_without_readable_labels_can_only_wait_or_stop(self):
        self.ocr.return_value = []
        self.reply(winner="wait")
        self.assertEqual(decide(self.visit, self.frame).kind, "wait")
        self.post.assert_called_once()
        self.assertIsNotNone(self.log.unknown.call_args.kwargs["image"])
        self.reply("notice")
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.visit.capture.assert_not_called()

    @patch.dict(os.environ, DRAPO_COMPONENT="worker")
    @patch("drapo.linux_ocr.subprocess.run")
    def test_cloud_reader_coordinates_match_normalized_model_box(self, run):
        self.ocr.side_effect = recognize
        run.return_value.stdout = "header\n5\t1\t1\t1\t1\t1\t196\t1436\t148\t56\t97\t閉じる\n".encode()
        self.assertEqual(decide(self.visit, self.frame).point, (135, 732))
        self.assertEqual(run.call_count, 2)
        self.assertIn("jpn+eng", run.call_args.args[0])

    def test_passive_gameplay_dispatch_excludes_all_actions(self):
        with self.assertRaises(JevError):
            choose("login", self.im, set())
        self.reply(winner="wait")
        self.assertEqual(choose("login", self.im, set()).choice, "wait")
        self.reply(winner="stop")
        self.assertEqual(choose("login", self.im, set()).choice, "stop")
        self.assertEqual(self.post.call_args.args[1], set())

    def test_no_upload_of_risk_or_unknown_sensitive_screens(self):
        for risk in ("ユーザー認証", "パスキー", "password", "利用規約に同意", "別の端末", "引き継ぎ",
                     "購入", "竜石", "Google", "支払い", "削除", "許可", "example@example.com"):
            self.ocr.return_value = labels("お知らせ", risk, "閉じる")
            with self.subTest(risk=risk), self.assertRaises(Unrecognized):
                decide(self.visit, self.frame)
        self.ocr.return_value = labels("unknown")
        self.visit.rental.lease = dict(restored=True)
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame, before_transfer=True)
        self.post.assert_not_called()
        self.assertTrue(all(x.kwargs["image"] is None for x in self.log.unknown.call_args_list))

    def test_no_upload_of_form_keyboard_or_unauthorized_state(self):
        self.im[512:542, 95:441] = 255
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.ocr.assert_not_called()
        self.log.unknown.assert_called_once_with("login", image=None)
        self.assertFalse(self.log.decision.call_args.kwargs["called"])
        self.im[512:542, 95:441] = 0
        for state in (b"mInputShown=true", b"", b"mInputShown=false mInputShown=true"):
            self.visit.phone.cmd.return_value = state
            with self.assertRaises(Unrecognized):
                decide(self.visit, self.frame)
        self.visit.phone.cmd.return_value = b"mInputShown=false"
        for flag in ("transfer_sent", "transfer_confirmed", "restored"):
            with patch.dict(self.visit.rental.lease, {flag: False}), self.assertRaises(Unrecognized):
                decide(self.visit, self.frame)
        self.visit.rental.lease["imported"] = True
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.post.assert_not_called()

    def test_wait_loading_or_stop_never_captures_for_input(self):
        self.visit.rental.lease["download_sent"] = True
        self.ocr.return_value = []
        with patch.object(self.frame, "image", np.zeros_like(self.im)):
            self.assertEqual(decide(self.visit, self.frame).kind, "wait")
        self.ocr.return_value = labels("データダウンロード中")
        self.assertEqual(decide(self.visit, self.frame).kind, "wait")
        self.post.assert_not_called()
        self.log.unknown.assert_not_called()
        self.log.decision.assert_not_called()
        self.ocr.return_value = labels("お知らせ", "閉じる")
        self.reply(winner="wait")
        self.assertEqual(decide(self.visit, self.frame).kind, "wait")
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "waiting")
        self.reply(winner="stop")
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.visit.capture.assert_not_called()
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "stopped")

    def test_missing_model_bad_output_and_ungrounded_or_low_confidence_boxes(self):
        outage = JevError("UNTRUSTED")
        outage.called = False
        outage.reason = "unavailable"
        self.post.side_effect = outage
        with self.assertRaises(Unrecognized) as error:
            decide(self.visit, self.frame)
        self.assertNotIn("UNTRUSTED", str(error.exception))
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "failed")
        self.assertFalse(self.log.decision.call_args.kwargs["called"])
        self.post.side_effect = None
        self.post.return_value = None
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.assertTrue(self.log.decision.call_args.kwargs["called"])
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "invalid")
        for params in (dict(left=.41, right=.50), dict(gate=.9), dict(left=.01, right=.98)):
            self.reply(**params)
            with self.assertRaises(Unrecognized):
                decide(self.visit, self.frame)
        self.visit.capture.assert_not_called()

    def test_changed_target_and_fresh_risk_veto(self):
        self.next.image[720:746, 100:170] = 0
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.next.image[:] = self.im
        self.visit.sequence = self.frame.seq
        self.ocr.side_effect = [labels("お知らせ", "閉じる"), labels("お知らせ", "購入", "閉じる")]
        with self.assertRaises(Unrecognized):
            decide(self.visit, self.frame)
        self.visit.tap.assert_not_called()
