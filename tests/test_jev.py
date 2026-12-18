import base64
import json
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np
import requests

from drapo.jev import Box, JevClient, JevError


PROMPT = dict(instructions="Which screen?", criteria={"lobby": "Home", "wait": "Other"},
              valid={"lobby": "Is the dungeon button available?"},
              target={"lobby": "Dungeon button in screenshot"})


def sample():
    return {
        "model": "typesafe/jev-1.16-20261216",
        "answers": {
            "choice": {"type": "choice", "choice": "lobby", "confidence": .95,
                       "probabilities": {"lobby": .98, "wait": .02}},
            "valid_lobby": {"type": "noul", "noul": .99},
            "target_lobby": {"type": "box", "box": {"left": .32, "top": .75, "right": .68, "bottom": .83},
                             "confidence": .91},
        },
        "usage": {"input_tokens": 3100, "cost": .0000651},
    }


class JevTests(TestCase):
    def setUp(self):
        self.send = self.enterContext(patch("requests.adapters.HTTPAdapter.send"))
        self.client = JevClient("fake-key", timeout=3)
        self.addCleanup(self.client.close)
        self.frame = np.zeros((600, 320, 3), np.uint8)
        self.response = requests.Response()
        self.response.status_code = 200
        self.send.return_value = self.response

    def decide(self, payload, prompt=PROMPT):
        self.response._content = json.dumps(payload).encode()
        return self.client.decide(self.frame, **prompt)

    def test_single_request_entire_frame_and_three_parallel_questions(self):
        self.frame = np.zeros((2400, 1080, 3), np.uint8)
        self.frame[:200, :200] = (200, 0, 0)
        self.frame[-200:, -200:] = (0, 0, 200)
        result = self.decide(sample())
        self.send.assert_called_once()
        request, = self.send.call_args.args
        self.assertEqual(request.url, "https://openrouter.ai/api/v1/decisions")
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["Authorization"], "Bearer fake-key")
        self.assertEqual(self.send.call_args.kwargs["timeout"], 3)
        body = json.loads(request.body)
        self.assertEqual(body["model"], "typesafe/jev-1.16")
        self.assertNotIn(b"fake-key", request.body)
        label, part = body["state"]
        self.assertIn("screenshot", label)
        self.assertEqual(part["type"], "image_url")
        prefix, data = part["image_url"]["url"].split(",")
        self.assertEqual(prefix, "data:image/jpeg;base64")
        image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
        self.assertEqual(image.shape, (1568, 706, 3))
        self.assertGreater(image[50, 50, 0], 190)
        self.assertGreater(image[-50, -50, 2], 190)
        self.assertEqual(body["questions"], {
            "choice": {"type": "choice", "instructions": PROMPT["instructions"], "criteria": PROMPT["criteria"]},
            "valid_lobby": {"type": "noul", "instructions": PROMPT["valid"]["lobby"]},
            "target_lobby": {"type": "box", "instructions": PROMPT["target"]["lobby"]},
        })
        self.assertEqual((result.choice, result.confidence, result.valid), ("lobby", .95, .99))
        self.assertEqual(result.box, Box(.32, .75, .68, .83, .91))
        self.assertEqual((result.input_tokens, result.cost), (3100, .0000651))
        self.assertGreaterEqual(result.elapsed_ms, 0)

    def test_absent_target_is_independent_of_box_confidence(self):
        payload = sample()
        payload["model"] = "typesafe/jev-1.16"
        payload["answers"]["valid_lobby"]["noul"] = 0
        payload["answers"]["choice"]["confidence"] = .04
        result = self.decide(payload)
        self.assertEqual((result.valid, result.confidence, result.box.confidence), (0, .04, .91))

    def test_active_proposal_orders_previous_before_current_in_the_wire_payload(self):
        previous = np.full_like(self.frame, 55)
        self.frame.fill(176)
        result = self.decide(sample(), dict(PROMPT, previous=previous))
        self.send.assert_called_once()
        body = json.loads(self.send.call_args.args[0].body)
        first, old, last, new = body["state"]
        self.assertIn("Previous", first)
        self.assertIn("Current", last)
        for part, expected in ((old, 55), (new, 176)):
            data = base64.b64decode(part["image_url"]["url"].split(",")[1])
            image = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image.shape, self.frame.shape)
            self.assertAlmostEqual(image.mean(), expected, delta=2)
        self.assertEqual(set(body["questions"]), {"choice", "valid_lobby", "target_lobby"})
        self.assertEqual(result.box, Box(.32, .75, .68, .83, .91))

    def test_selected_choice_cannot_borrow_unrelated_evidence(self):
        prompt = dict(PROMPT,
                      criteria=dict(PROMPT["criteria"], stage="Choose stage", clear="Victory", stop="Unsafe"),
                      valid=dict(PROMPT["valid"], stage="Is this the stage?", clear="Battle won?"),
                      target=dict(PROMPT["target"], stage="Grassland row"))
        payload = sample()
        answers = payload["answers"]
        answers["choice"].update(choice="stage", probabilities=dict(stage=.98, lobby=.02, clear=0, wait=0, stop=0))
        answers["valid_stage"] = {"type": "noul", "noul": 0}
        answers["target_stage"] = {"type": "box", "confidence": .72,
                                   "box": {"left": .15, "top": .2, "right": .8, "bottom": .35}}
        answers["valid_clear"] = {"type": "noul", "noul": .01}
        result = self.decide(payload, prompt)
        self.assertEqual((result.choice, result.valid, result.probability), ("stage", 0, .98))
        self.assertEqual(result.box, Box(.15, .2, .8, .35, .72))
        questions = json.loads(self.send.call_args.args[0].body)["questions"]
        self.assertEqual(set(questions), {"choice", "valid_lobby", "target_lobby", "valid_stage",
                                          "target_stage", "valid_clear"})
        self.assertEqual(questions["target_stage"]["instructions"], "Grassland row")
        answers["valid_stage"]["noul"] = .99
        for missing in ("valid_stage", "target_stage"):
            with self.subTest(missing=missing), self.assertRaises(JevError):
                self.decide(dict(payload, answers={k: v for k, v in answers.items() if k != missing}), prompt)

    def test_passive_choice_ignores_unrelated_box(self):
        prompt = dict(PROMPT, criteria=dict(PROMPT["criteria"], clear="Victory", stop="Unsafe"),
                      valid=dict(PROMPT["valid"], clear="Battle won?"))
        payload = sample()
        answers = payload["answers"]
        answers["valid_clear"] = {"type": "noul", "noul": .96}
        for choice in ("clear", "wait", "stop"):
            with self.subTest(choice=choice):
                scores = {name: float(name == choice) for name in prompt["criteria"]}
                answers["choice"].update(choice=choice, probabilities=scores)
                result = self.decide(payload, prompt)
                self.assertEqual(result.valid, .96 if choice == "clear" else 0)
                self.assertIsNone(result.box)

    def test_omitted_cost_is_distinct_from_free_usage(self):
        payload = sample()
        payload["usage"] = {"input_tokens": 476, "output_tokens": 70}
        result = self.decide(payload)
        self.assertEqual(result.input_tokens, 476)
        self.assertIsNone(result.cost)
        payload["usage"]["cost"] = 0
        self.assertEqual(self.decide(payload).cost, 0)

    def test_tied_scores_or_missing_evidence_never_authorize_a_choice(self):
        payload = sample()
        payload["answers"]["choice"]["probabilities"] = {"lobby": .5, "wait": .5}
        with self.assertRaises(JevError):
            self.decide(payload)
        for missing in ("confidence", "probabilities"):
            payload = sample()
            del payload["answers"]["choice"][missing]
            with self.subTest(missing=missing), self.assertRaises(JevError):
                self.decide(payload)

    def test_untrusted_answers_fail_closed(self):
        for path, bad in (
            ("model", "typesafe/jev-1.14"),
            ("answers", None),
            ("answers.choice.choice", "arbitrary"),
            ("answers.choice.choice", "wait"),
            ("answers.choice.confidence", float("nan")),
            ("answers.choice.probabilities.wait", .4),
            ("answers.valid_lobby.type", "choice"),
            ("answers.valid_lobby.noul", True),
            ("answers.valid_lobby.noul", 1.1),
            ("answers.target_lobby.box.top", -1),
            ("answers.target_lobby.box.left", .8),
            ("answers.target_lobby.box.bottom", .75),
            ("answers.target_lobby.confidence", None),
            ("usage.cost", float("inf")),
            ("usage.input_tokens", -1),
        ):
            with self.subTest(path=path, value=bad), self.assertRaises(JevError):
                payload = sample()
                *parts, field = path.split(".")
                row = payload
                for part in parts:
                    row = row[part]
                row[field] = bad
                self.decide(payload)

    def test_regional_403_is_specific_and_other_errors_remain_private(self):
        self.response.status_code = 403
        with self.assertRaises(JevError) as regional:
            self.decide({"error": {"message": "This model is not available in your region.",
                                   "metadata": "private"}})
        self.assertEqual(str(regional.exception), "OpenRouter 暫不支援在目前地區使用 Jev（HTTP 403）。")
        self.send.assert_called_once()
        for body in (b"private", b"null", b'{"error":{}}', b'{"error":{"message":"private"}}'):
            self.response._content = body
            with self.subTest(body=body), self.assertRaisesRegex(JevError, "^Jev HTTP 403$"):
                self.client.decide(self.frame, **PROMPT)

    def test_no_redirect_retry_or_private_error_details(self):
        self.response.headers["Location"] = "https://example.invalid/untrusted"
        self.response._content = b"private"
        for status in (307, 401, 429, 503, 200):
            self.response.status_code = status
            self.send.reset_mock()
            with self.subTest(status=status), self.assertRaises(JevError) as error:
                self.client.decide(self.frame, **PROMPT)
            self.assertNotIn("private", str(error.exception))
            self.send.assert_called_once()
        for failure in (requests.Timeout, requests.ConnectionError):
            self.send.reset_mock()
            self.send.side_effect = failure("fake-key")
            with self.assertRaises(JevError) as error:
                self.decide(sample())
            self.assertNotIn("fake-key", str(error.exception))
            self.send.assert_called_once()

    def test_no_request_for_bad_frames_or_missing_key(self):
        for key in (None, "", " ", "test\nheader"):
            with self.assertRaises(JevError):
                JevClient(key)
        for image in (None, self.frame[:, :, 0], self.frame[:0], self.frame[:20], self.frame.astype(float)):
            with self.assertRaises(JevError):
                self.client.decide(image, **PROMPT)
        self.send.assert_not_called()

    def test_incomplete_questions_and_closed_client_never_send(self):
        for changes in (dict(valid={}), dict(valid={"lobby": ""}), dict(target={"lobby": ""}),
                        dict(valid={"lobby": "Visible?", "wait": "Loading?"}),
                        dict(target={"other": "Unknown control"})):
            with self.subTest(changes=changes), self.assertRaises(JevError):
                self.client.decide(self.frame, **dict(PROMPT, **changes))
        self.client.close()
        with self.assertRaises(JevError):
            self.client.decide(self.frame, **PROMPT)
        self.send.assert_not_called()
