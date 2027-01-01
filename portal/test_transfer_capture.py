from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from scripts.vmos_android import V08
from .transfer_screen import BLOCKED, reject
from .vmos_transfer import Transfer
from .vmos_visit import VmosVisit


class TransferCapture(TestCase):
    def setUp(self):
        self.image = np.zeros((1600, 720, 3), np.uint8)
        self.image[800:840, 340:380, 2] = 180
        self.enterContext(patch("drapo.adb_runtime.decode", return_value=self.image))
        self.enterContext(patch("portal.vmos_transfer.keyboard", return_value=False))
        self.reader = self.enterContext(patch("portal.vmos_transfer.recognize", return_value=[]))
        self.classify = self.enterContext(patch("portal.vmos_transfer.classify", return_value=BLOCKED))
        self.visit = visit = VmosVisit(None, Mock())
        visit.check = Mock()
        visit.sequence = 0
        visit.runner = Mock(operator_receipt=None, current={})
        visit.runner.tenant.pool = {"saved": True}
        visit.rental = Mock(lease=dict(transfer_sent=True, restored=True))
        self.phone = visit.phone = V08("offline", "test")
        self.phone.size = (720, 1600)
        self.phone.cmd = Mock()
        self.phone.check_game = Mock()
        self.phone.act = Mock()
        self.transfer = Transfer(visit)

    def test_unassisted_recheck_uses_one_native_capture_and_normalized_geometry(self):
        row = dict(text="OK", x=252, y=608, w=36, h=24, confidence=.95, _literal_button=True)
        self.reader.return_value = [row]
        self.classify.side_effect = lambda *args, probe, **kw: reject(probe, "panel_crossing")
        with self.assertRaises(Unrecognized):
            self.transfer.resume_complete()
        self.phone.cmd.assert_called_once_with("exec-out", "screencap", "-p")
        self.assertEqual(self.phone.check_game.call_count, 2)
        self.assertEqual(self.visit.sequence, 1)
        self.reader.assert_called_once()
        self.assertIs(self.reader.call_args.args[0], self.image)
        self.assertEqual(self.reader.call_args.kwargs, {"mark_words": True})
        call = self.classify.call_args
        self.assertEqual(call.args[0], [("OK", 270, 620)])
        self.assertEqual(call.kwargs["rows"], [row])
        expected = cv.resize(self.image, (540, 1200), interpolation=cv.INTER_AREA)
        np.testing.assert_array_equal(call.kwargs["image"], expected)
        self.assertEqual(self.visit.runner.current, {"transfer_probe": "panel_crossing"})
        self.assertEqual(self.visit.images, [])
        self.assertIsNone(self.phone.screen_log)
        self.visit.rental.update.assert_called_once_with()
        self.phone.act.assert_not_called()

    def test_native_ocr_failure_has_no_second_read_or_input(self):
        self.reader.side_effect = Unrecognized("ocr")
        with self.assertRaises(Unrecognized):
            self.transfer.resume_complete()
        self.phone.cmd.assert_called_once()
        self.reader.assert_called_once()
        self.classify.assert_not_called()
        self.phone.act.assert_not_called()

    def test_ordinary_submission_still_reads_the_reduced_image(self):
        with self.assertRaises(Unrecognized):
            self.transfer.stable({"complete"}, 5)
        self.reader.assert_called_once()
        self.assertEqual(self.reader.call_args.args[0].shape, (1200, 540, 3))
        self.assertEqual(self.reader.call_args.kwargs, {})

    def test_native_capture_keeps_foreground_size_and_sequence_checks(self):
        self.phone.check_game.side_effect = RuntimeError("foreground")
        with self.assertRaises(RuntimeError):
            self.transfer.resume_complete()
        self.phone.cmd.assert_not_called()
        self.phone.check_game.side_effect = None
        self.phone.size = (540, 1200)
        with self.assertRaises(RuntimeError):
            self.transfer.resume_complete()
        for frame in (Frame(self.image, PACKAGE, 720, 1600, 1),
                      Frame(self.image, PACKAGE, 1080, 2400, 2),
                      Frame(self.image, "other", 1080, 2400, 1)):
            self.phone.observe = Mock(return_value=frame)
            with self.assertRaises(Unrecognized):
                self.transfer.resume_complete()
        self.assertEqual(self.visit.sequence, 0)
        self.reader.assert_not_called()
        self.phone.act.assert_not_called()
