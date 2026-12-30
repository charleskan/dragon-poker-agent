import base64
import json
import os
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
import requests

from drapo.jev import API, MODEL
from .vmos_observer import observe_menu


class MenuObserverTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fixture-only"))
        self.send = self.enterContext(patch("requests.adapters.HTTPAdapter.send"))
        self.log = Mock()
        self.previous = np.zeros((1200, 540, 3), np.uint8)
        self.previous[200:500, 200:400] = 70
        self.current = self.previous.copy()
        self.current[200:500, 200:400] = 190
        self.response = requests.Response()
        self.response.status_code = 200
        self.send.return_value = self.response
        self.answer("stable")

    def answer(self, label, *, confidence=.96, probability=.97, extra=None):
        scores = {key: probability if key == label else (1-probability) / 3
                  for key in ("stable", "danger", "wait", "unknown")}
        choice = dict(type="choice", choice=label, confidence=confidence, probabilities=scores)
        payload = dict(model=MODEL, usage={"input_tokens": 1200, "cost": .000090405},
                       answers={"choice": choice, **(extra or {})})
        self.response._content = json.dumps(payload).encode()

    def observe(self, **changes):
        params = dict(previous=self.previous, current=self.current, elapsed_ms=625,
                      last_action="everyone", screen_log=self.log)
        return observe_menu(**{**params, **changes})

    def test_one_request_orders_frames_and_sends_only_a_choice(self):
        self.log.game.hint.return_value = "everyone -> everyone -> areas"
        self.assertEqual(self.observe(), "stable")
        self.send.assert_called_once()
        request, = self.send.call_args.args
        self.assertEqual(request.url, API)
        self.assertEqual(request.method, "POST")
        self.assertEqual(self.send.call_args.kwargs["timeout"], 3)
        self.assertNotIn(b"fixture-only", request.body)
        body = json.loads(request.body)
        self.assertEqual(body["model"], MODEL)
        first, old, last, new = body["state"]
        self.assertIn("Previous", first)
        self.assertIn("Current", last)
        for part, expected in ((old, 70), (new, 190)):
            self.assertEqual(part["type"], "image_url")
            jpeg = base64.b64decode(part["image_url"]["url"].split(",")[1])
            image = cv.imdecode(np.frombuffer(jpeg, np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image.shape, (1200, 540, 3))
            self.assertAlmostEqual(image[300, 300].mean(), expected, delta=3)
            self.assertEqual(image[50, 50].max(), 0)
        self.assertEqual(set(body["questions"]), {"choice"})
        question = body["questions"]["choice"]
        self.assertEqual(question["type"], "choice")
        self.assertEqual(set(question["criteria"]), {"wait", "stable", "unknown", "danger"})
        self.assertIn("625 ms", question["instructions"])
        self.log.game.hint.assert_called_once_with("everyone")
        self.assertIn("everyone -> everyone -> areas", question["instructions"])
        self.log.decision.assert_called_once()
        row = self.log.decision.call_args.kwargs
        self.assertGreaterEqual(row.pop("elapsed_ms"), 0)
        self.assertEqual(row, dict(model=MODEL, action="rescan", outcome="proposed", reason="",
                                   confidence=.96, called=True, cost=.000090405))

    def test_passive_classification_keeps_a_missing_price_distinct_from_zero(self):
        payload = json.loads(self.response.content)
        del payload["usage"]["cost"]
        self.response._content = json.dumps(payload).encode()
        self.assertEqual(self.observe(), "stable")
        self.assertIsNone(self.log.decision.call_args.kwargs["cost"])
        payload["usage"]["cost"] = 0
        self.response._content = json.dumps(payload).encode()
        self.assertEqual(self.observe(), "stable")
        self.assertEqual(self.log.decision.call_args.kwargs["cost"], 0)

    def test_deduplicates_minor_noise_and_accepts_a_single_current_frame(self):
        near = self.current.copy()
        near[200:500, 200:400] += 1
        for prior in (near, self.current, None):
            self.assertEqual(self.observe(previous=prior, last_action=None), "stable")
            body = json.loads(self.send.call_args.args[0].body)
            caption, _ = body["state"]
            self.assertIn("Current", caption)
            self.assertEqual("omitted" in body["questions"]["choice"]["instructions"], prior is not None)
        self.assertEqual(self.send.call_count, 3)
        self.log.game.hint.assert_not_called()

    def test_a_small_changed_control_survives_deduplication(self):
        prior = self.current.copy()
        prior[570:586, 194:218] = 180
        self.assertEqual(self.observe(previous=prior), "stable")
        body = json.loads(self.send.call_args.args[0].body)
        self.assertEqual(len(body["state"]), 4)

    def test_classification_never_outputs_a_gesture(self):
        for label, action, reason in (("wait", "wait", ""), ("unknown", "unknown", "unknown"),
                                      ("danger", "stop", "risk")):
            self.answer(label)
            self.assertEqual(self.observe(), label)
            row = self.log.decision.call_args.kwargs
            self.assertEqual((row["action"], row["reason"]), (action, reason))
        for label in ("wait", "stable", "danger"):
            for scores in ({"confidence": .79}, {"probability": .79}):
                self.answer(label, **scores)
                risk = label == "danger"
                self.assertEqual(self.observe(), "wait" if risk else "unknown")
                row = self.log.decision.call_args.kwargs
                self.assertEqual(row["reason"], "risk" if risk else "low_confidence")

    def test_invalid_context_or_unmasked_pixels_never_leave_worker(self):
        for row, column in ((4, 300), (59, 24), (-3, 400)):
            raw = self.current.copy()
            raw[row, column] = 255
            for field in ("current", "previous"):
                self.assertEqual(self.observe(**{field: raw}), "unknown")
        for bad in (dict(last_action="raw OCR"), dict(last_action=["area"]), dict(elapsed_ms=-3),
                    dict(elapsed_ms=True), dict(previous=self.previous[1:]), dict(current=None),
                    dict(current=self.current.astype(float))):
            self.assertEqual(self.observe(**bad), "unknown")
        self.log.game.hint.assert_not_called()
        for env in (dict(DRAPO_COMPONENT="web"), dict(OPENROUTER_API_KEY="")):
            with patch.dict(os.environ, **env):
                self.assertEqual(self.observe(), "unknown")
        with patch("drapo.jev.cv.imencode", return_value=(False, None)):
            self.assertEqual(self.observe(), "unknown")
        self.send.assert_not_called()
        self.assertNotIn("raw OCR", str(self.log.mock_calls))
        self.assertTrue(all(not call.kwargs["called"] for call in self.log.decision.call_args_list))

    def test_wrong_schema_bad_network_or_provider_failure_returns_unknown_without_retry(self):
        self.answer("stable", extra={"target_stable": {"type": "box", "data": "private"}})
        self.assertEqual(self.observe(), "unknown")
        self.answer("stable", confidence=float("nan"))
        self.assertEqual(self.observe(), "unknown")
        self.response._content = b"private"
        for status in (200, 403, 429):
            self.response.status_code = status
            self.assertEqual(self.observe(), "unknown")
        for error in (requests.Timeout, requests.ConnectionError, RuntimeError):
            self.send.side_effect = error("private")
            self.assertEqual(self.observe(), "unknown")
            if error is requests.Timeout:
                self.assertEqual(self.log.decision.call_args.kwargs["reason"], "timeout")
        self.assertEqual(self.send.call_count, 8)
        self.assertEqual(self.log.decision.call_count, 8)
        self.assertNotIn("private", str(self.log.mock_calls))
        self.assertNotIn("fixture-only", str(self.log.mock_calls))
