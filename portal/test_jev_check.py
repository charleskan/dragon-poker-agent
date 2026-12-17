"""Offline checks of the fixed, worker-only synthetic Jev probe."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import sys
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np

from drapo.jev import Decision, JevError
from drapo.jev_prompts import questions
from . import cloud


class JevCheckTests(TestCase):
    def setUp(self):
        for context in (
            patch.dict(os.environ, {"DRAPO_COMPONENT": "worker", "OPENROUTER_API_KEY": "test-key"}, clear=True),
            patch.object(sys, "argv", ["portal.cloud", "jev-check"]),
            patch("os.umask"),
            patch("django.setup", side_effect=AssertionError("unexpected Django setup")),
            patch("requests.Session.post", side_effect=AssertionError("unexpected HTTP request")),
            redirect_stdout(StringIO()), redirect_stderr(StringIO()),
        ):
            self.enterContext(context)

    def test_vision_probe_has_no_worker_startup_or_user_image_input(self):
        with patch("drapo.vision_agent.check") as check:
            sys.argv[1] = "vision-check"
            cloud.main()
            with patch.dict(os.environ, DRAPO_COMPONENT="web", clear=True), self.assertRaises(RuntimeError):
                cloud.main()
            sys.argv.append("user.png")
            with self.assertRaises(RuntimeError):
                cloud.main()
            check.assert_called_once_with()

    def test_menu_probe_uses_only_a_synthetic_label(self):
        with patch("drapo.vision_agent.get_agent") as factory:
            factory.return_value.classify.return_value = "unknown"
            sys.argv[1] = "vision-menu-check"
            cloud.main()
            crops, allowed = factory.return_value.classify.call_args.args
            self.assertEqual([c.shape for c in crops], [(65, 300, 3)])
            self.assertEqual(set(allowed), {"home", "unknown"})
            factory.return_value.decide.assert_not_called()

    def test_only_synthetic_loading_frame_and_confirm_questions(self):
        for choice in ("wait", "stop"):
            with (self.subTest(choice=choice), patch("drapo.jev.JevClient") as factory,
                  patch("cv2.putText", wraps=cv.putText) as text, redirect_stdout(StringIO()) as out):
                client = factory.return_value
                client.decide.return_value = Decision(choice, 1, 0, None)
                cloud.main()
                factory.assert_called_once_with("test-key", timeout=10)
                client.decide.assert_called_once()
                frame = client.decide.call_args.args[0]
                self.assertEqual(frame.shape, (1200, 540, 3))
                self.assertEqual(frame.dtype, np.uint8)
                self.assertIs(text.call_args.args[0], frame)
                self.assertEqual(text.call_args.args[1], "Loading...")
                self.assertTrue(0 < np.count_nonzero(frame) < frame.size // 10)
                self.assertEqual(client.decide.call_args.kwargs, questions("confirm"))
                client.close.assert_called_once_with()
                self.assertEqual(out.getvalue(), f"Jev check OK {choice}\n")
                self.assertEqual(sys.stderr.getvalue(), "")

    def test_failed_or_actionable_decision_closes_without_success_or_disclosure(self):
        for result in (JevError("request failed"), Decision("depart", 1, 1, None), Decision("test-key", 1, 0, None)):
            with self.subTest(result=result), patch("drapo.jev.JevClient") as factory:
                client = factory.return_value
                client.decide.side_effect = [result]
                with self.assertRaises(RuntimeError) as caught:
                    cloud.main()
                client.close.assert_called_once_with()
                self.assertNotIn("test-key", str(caught.exception))
                self.assertEqual(sys.stdout.getvalue() + sys.stderr.getvalue(), "")

    def test_missing_key_fails_before_http(self):
        del os.environ["OPENROUTER_API_KEY"]
        with self.assertRaises(JevError):
            cloud.main()

    def test_worker_only_no_parameters_and_credential_scopes_preserved(self):
        with patch("drapo.jev.JevClient") as factory:
            for env, argv in (({"DRAPO_COMPONENT": "web"}, []),
                              ({"DJANGO_SECRET_KEY": "wrong-scope"}, []),
                              ({}, ["extra"])):
                with patch.dict(os.environ, env), patch.object(sys, "argv", sys.argv + argv):
                    if env.get("DRAPO_COMPONENT") == "web":
                        del os.environ["OPENROUTER_API_KEY"]
                    with self.assertRaises(RuntimeError):
                        cloud.main()
            factory.assert_not_called()
