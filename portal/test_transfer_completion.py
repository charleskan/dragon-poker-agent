"""Offline Japanese transfer dialogs and the VMOS confirmation checkpoint."""
from unittest import TestCase
from unittest.mock import Mock, patch

from drapo.registration import Unrecognized
from scripts.vmos_android import V08
from .screen_log import ScreenLog
from .transfer_screen import Field, Page, classify
from .vmos_transfer import Transfer


OK = ("OK", 270, 640)


def dialog(*lines, buttons=(OK,), keyboard=False):
    labels = [(line, 270, 330 + i * 35) for i, line in enumerate(lines)]
    return classify([*labels, *buttons], (), buttons, keyboard)


class TransferCompletion(TestCase):
    def test_only_the_transfer_reader_recognizes_the_title_control_and_rejects_addresses(self):
        title = ("機種変更はこちら", 410, 1100)
        rows = [dict(text=title[0], x=310, y=1090, w=200, h=20, confidence=.9)]
        image = Mock()
        self.assertEqual(classify([title], (), [title], False, image=image, rows=rows), Page("title", title[1:]))
        rows.append(dict(rows[0], text="a@example.org", confidence=.1))
        self.assertEqual(classify([title], (), [title], False, image=image, rows=rows).kind, "blocked")

    def test_affirmative_sentence_or_transfer_heading(self):
        for lines in (("機種変更完了",), ("機種変更", "完了"), ("ユーザー情報の変更が完了致しました。",),
                      ("引き継ぎが完了", "しました!"), ("引継ぎは完了いたしました。", "タイトルに戻ります。")):
            with self.subTest(lines=lines):
                self.assertEqual(dialog(*lines), Page("complete", OK[1:]))

    def test_incomplete_or_unrelated_dialog(self):
        for lines in (("完了",), ("ダウンロード完了",), ("機種変更が完了していません",),
                      ("機種変更が完了", "するまでお待ちください"), ("引き継ぎが完了", "しませんでした。"),
                      ("機種変更が完了しましたか?",), ("機種変更完了", "ではありません"),
                      ("引き継ぎが完了しました。", "認証失敗")):
            with self.subTest(lines=lines):
                self.assertNotEqual(dialog(*lines).kind, "complete")

    def test_completion_requires_one_unambiguous_ok(self):
        for buttons in ((), (("OK", 100, 200),), (OK, ("OK", 380, 640)), (("移行する", 270, 640),)):
            with self.subTest(buttons=buttons):
                self.assertNotEqual(dialog("機種変更完了", buttons=buttons).kind, "complete")
        self.assertNotEqual(dialog("機種変更完了", keyboard=True).kind, "complete")

    def transfer(self, target):
        visit = Mock()
        visit.phone = V08("offline", "test")
        visit.phone.screen_log = visit.runner.screen_log = ScreenLog(None, None)
        visit.runner.screen_log.unknown = Mock()
        visit.runner.screen_log.remember("public title")
        visit.runner.tenant.pool = {"bound": False, "saved": True}
        visit.runner.current = {}
        visit.args.vmos_until = float("inf")
        visit.rental.receive.return_value = ["", ""]
        transfer = Transfer(visit)
        transfer.enter = Mock()
        empty = tuple(Field((270, y), False, False) for y in (512, 579))
        filled = tuple(Field((270, y), True, False) for y in (512, 579))
        transfer.stable = Mock(side_effect=[
            ("empty", Page("form", fields=empty)),
            ("filled", Page("form", (340, 660), filled)),
            ("result", Page("complete", target)),
        ])
        return transfer

    def test_failure_before_form_keeps_public_title(self):
        transfer = self.transfer(OK[1:])
        transfer.stable.side_effect = [("title", Page("title", (411, 1106))), Unrecognized("no form")]
        with self.assertRaises(Unrecognized):
            transfer.run()
        log = transfer.visit.runner.screen_log
        self.assertIs(transfer.phone.screen_log, log)
        log.failure("transfer", "timeout")
        log.unknown.assert_called_once_with("transfer", "public title", final=True)

    def test_editor_failure_clears_cached_frame_and_leaves_capture_detached(self):
        transfer = self.transfer(OK[1:])

        def enter(values):
            self.assertIsNone(transfer.phone.screen_log)
            transfer.phone.image()
            raise Unrecognized("editor changed")

        transfer.enter.side_effect = enter
        with patch("drapo.adb_runtime.Android.image", return_value="native editor"), self.assertRaises(Unrecognized):
            transfer.run()
        self.assertIsNone(transfer.phone.screen_log)
        log = transfer.visit.runner.screen_log
        log.failure("transfer", "unknown_screen")
        log.unknown.assert_called_once_with("transfer", None, final=True)

    def test_unavailable_or_failed_final_tap_never_records_confirmation(self):
        for target in (None, OK[1:]):
            transfer = self.transfer(target)
            visit = transfer.visit
            visit.tap.side_effect = [None, Unrecognized("lost ack")]
            with self.subTest(target=target), self.assertRaises(Unrecognized):
                transfer.run()
            self.assertIsNone(visit.phone.screen_log)
            self.assertEqual(visit.tap.call_count, 2 if target else 1)
            self.assertFalse(any(c.kwargs.get("transfer_confirmed") for c in visit.rental.update.call_args_list))

    def test_confirmation_recorded_only_after_final_ack(self):
        transfer = self.transfer(OK[1:])
        visit = transfer.visit
        checkpoints = []
        visit.tap.side_effect = lambda frame, point: checkpoints.append(frame)

        def checkpoint(**kw):
            self.assertIsNone(visit.phone.screen_log)
            checkpoints.extend(k for k in kw if k.startswith("transfer_"))

        visit.rental.update.side_effect = checkpoint
        transfer.run()
        self.assertIs(visit.phone.screen_log, visit.runner.screen_log)
        self.assertEqual(checkpoints, ["transfer_sent", "filled", "result", "transfer_confirmed"])
