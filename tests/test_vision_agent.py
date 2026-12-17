"""Offline transport and output validation of the advisory vision agent."""
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np
import requests

from drapo.jev import Box, Decision
from drapo.vision_agent import API, MODEL, VisionError, check, decide


def sample(**overrides):
    data = dict(choice="notice", reason="public_notice", confidence=.97, probability=.91,
                valid=.96, box_confidence=.98, box_2d=[611, 310, 690, 551])
    return dict(data, **overrides)


def envelope(content):
    message = dict(role="assistant", content=content)
    return dict(model=MODEL, choices=[dict(finish_reason="stop", message=message)],
                usage=dict(prompt_tokens=412, cost=.001))


class VisionAgentTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="test-only-key"))
        self.send = self.enterContext(patch("requests.adapters.HTTPAdapter.send"))
        self.response = requests.Response()
        self.response.status_code = 200
        self.response.request = requests.Request("POST", API).prepare()
        self.send.return_value = self.response
        self.frame = np.full((1200, 540, 3), 190, np.uint8)

    def result(self, value, actions=("notice",)):
        self.response._content = json.dumps(envelope(json.dumps(value))).encode()
        return decide(self.frame, actions)

    def test_one_redacted_observation_no_tools_or_failover(self):
        decision = self.result(sample())
        self.assertIsInstance(decision, Decision)
        self.assertEqual((decision.choice, decision.valid, decision.probability, decision.confidence),
                         ("notice", .96, .91, .97))
        self.assertEqual(decision.box, Box(.31, .611, .551, .69, .98))
        self.assertEqual((decision.input_tokens, decision.cost), (412, .001))
        self.send.assert_called_once()
        req, = self.send.call_args.args
        self.assertEqual((req.method, req.url), ("POST", "https://openrouter.ai/api/v1/chat/completions"))
        self.assertEqual(req.url, API)
        self.assertEqual(req.headers["Authorization"], "Bearer test-only-key")
        self.assertNotIn(b"test-only-key", req.body)
        self.assertLessEqual(sum(self.send.call_args.kwargs["timeout"]), 8)
        body = json.loads(req.body)
        self.assertEqual(body["model"], "google/gemini-3.5-flash")
        self.assertNotIn("tools", body)
        self.assertNotIn("models", body)
        self.assertFalse(body["provider"]["allow_fallbacks"])
        self.assertTrue(body["provider"]["require_parameters"])
        self.assertEqual(body["provider"]["data_collection"], "deny")
        self.assertEqual(body["reasoning"], {"effort": "minimal", "exclude": True})
        schema = body["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        props = schema["schema"]["properties"]
        self.assertEqual(set(props["choice"]["enum"]), {"notice", "wait", "stop"})
        self.assertFalse(schema["schema"]["additionalProperties"])
        self.assertEqual(set(schema["schema"]["required"]), props.keys())
        system, query = body["messages"]
        self.assertEqual([system["role"], query["role"]], ["system", "user"])
        _, part = query["content"]
        prefix, data = part["image_url"]["url"].split(",")
        self.assertEqual(prefix, "data:image/jpeg;base64")
        image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
        self.assertEqual(image.shape, self.frame.shape)
        self.assertFalse(image[:30].any())
        self.assertFalse(image[43:63, 18:126].any())
        self.assertGreater(image[1190, 520, 0], 180)
        self.assertTrue((self.frame == 190).all())

    def test_only_offered_actions_and_no_implicit_confidence(self):
        for action, reason in (("download", "game_data"), ("transfer", "title_link")):
            result = self.result(sample(choice=action, reason=reason, probability=0, valid=0,
                                        confidence=0, box_confidence=0), {action})
            self.assertEqual(result.choice, action)
            self.assertEqual((result.valid, result.probability, result.confidence, result.box.confidence), (0,)*4)
            with self.assertRaises(VisionError):
                self.result(sample(choice=action, reason=reason))

    def test_risk_overrides_an_apparently_confident_action(self):
        for obj in (sample(reason="risk"), sample(choice="stop"),
                    sample(choice="wait", reason="risk")):
            result = self.result(obj)
            self.assertEqual((result.choice, result.box, result.valid), ("stop", None, 0))
        wait = self.result(sample(choice="wait", reason="loading", valid=0, box_confidence=0, box_2d=[0]*4))
        self.assertEqual((wait.choice, wait.box), ("wait", None))

    def test_passive_only_schema_rejects_unoffered_gestures(self):
        wait = sample(choice="wait", reason="loading", valid=0, box_confidence=0, box_2d=[0]*4)
        self.assertEqual(self.result(wait, set()).choice, "wait")
        body = json.loads(self.send.call_args.args[0].body)
        fields = body["response_format"]["json_schema"]["schema"]["properties"]
        self.assertEqual(set(fields["choice"]["enum"]), {"wait", "stop"})
        self.assertEqual(set(fields["reason"]["enum"]), {"loading", "risk"})
        self.assertEqual(self.result(sample(choice="stop", reason="risk"), set()).choice, "stop")
        with self.assertRaises(VisionError):
            self.result(sample(), set())

    def test_worker_check_sends_only_synthetic_loading_with_no_gesture(self):
        with patch("drapo.vision_agent.decide") as probe, redirect_stdout(StringIO()) as output:
            probe.return_value = Decision("wait", 1, 0, None)
            check()
            probe.assert_called_once()
            frame, actions = probe.call_args.args
            self.assertEqual(actions, set())
            self.assertEqual(frame.shape, (1200, 540, 3))
            self.assertTrue(frame[550:620].any())
            self.assertFalse(frame[:550].any() or frame[620:].any())
            self.assertEqual(output.getvalue(), f"Vision agent check OK {MODEL} wait\n")
            probe.return_value = Decision("notice", 1, 1, Box(.2, .3, .4, .35, 1))
            with self.assertRaises(VisionError):
                check()
            self.assertEqual(output.getvalue(), f"Vision agent check OK {MODEL} wait\n")

    def test_bad_evidence_never_enables_a_tap(self):
        for obj in (sample(choice="purchase"), sample(reason="loading"), sample(choice="wait", reason="loading"),
                    sample(extra="private"), sample(valid=True), sample(confidence="1"), sample(probability=1.1),
                    sample(box_confidence=float("nan")), sample(box_2d=[1, 2, 3]), sample(box_2d=[0, 0, 10, 1001]),
                    sample(box_2d=[100, 20, 10, 30]), sample(box_2d=[0, 0, 40, False]), sample(box_2d=[1, 1, 2, 1]),
                    *({k: v for k, v in sample().items() if k != key} for key in sample())):
            with self.subTest(obj=obj), self.assertRaises(VisionError) as caught:
                self.result(obj)
            self.assertTrue(caught.exception.called)
            self.assertEqual(caught.exception.reason, "invalid")

    def test_untrusted_message_or_metadata_is_rejected(self):
        for key, value in (("tool_calls", [{"name": "tap"}]), ("function_call", {"name": "tap"}),
                           ("role", "user"), ("refusal", "private")):
            response = envelope(json.dumps(sample()))
            response["choices"][0]["message"][key] = value
            self.response._content = json.dumps(response).encode()
            with self.assertRaises(VisionError):
                decide(self.frame, {"notice"})
        ok = envelope(json.dumps(sample()))
        for response in (dict(ok, model="other"), dict(ok, usage={"cost": -1}), dict(ok, choices=ok["choices"]*2),
                         dict(ok, choices=[dict(ok["choices"][0], finish_reason="length")]),
                         envelope('{"reason":"risk",' + json.dumps(sample())[1:]), envelope("private")):
            self.response._content = json.dumps(response).encode()
            with self.assertRaises(VisionError) as caught:
                decide(self.frame, {"notice"})
            self.assertNotIn("private", str(caught.exception))
            self.assertIsNone(caught.exception.__context__)

    def test_worker_key_actions_and_image_required_before_request(self):
        for env in ({"DRAPO_COMPONENT": "web"}, {"OPENROUTER_API_KEY": ""}, {"OPENROUTER_API_KEY": "bad key"}):
            with patch.dict(os.environ, env), self.assertRaises(VisionError) as caught:
                decide(self.frame, {"notice"})
            self.assertFalse(caught.exception.called)
            self.assertEqual(caught.exception.reason, "unavailable")
        for actions in (None, {"unknown"}, {"notice", "play"}, {"stop"}, "notice"):
            with self.assertRaises(VisionError) as caught:
                decide(self.frame, actions)
            self.assertFalse(caught.exception.called)
        with self.assertRaises(VisionError) as caught:
            decide(None, {"download"})
        self.assertFalse(caught.exception.called)
        self.send.assert_not_called()

    def test_timeout_redirect_or_http_error_never_retried_or_echoed(self):
        self.response.headers["Location"] = "https://example.invalid/private"
        self.response._content = b"private diagnostics"
        for failure, status, reason in ((requests.Timeout("private"), 200, "timeout"),
                                        (requests.ConnectionError("private"), 200, "unavailable"),
                                        (None, 307, "unavailable"), (None, 403, "unavailable"),
                                        (None, 500, "unavailable"), (None, 200, "invalid")):
            self.send.reset_mock()
            self.send.side_effect = failure
            self.response.status_code = status
            with self.assertRaises(VisionError) as caught:
                decide(self.frame, {"notice"})
            self.assertTrue(caught.exception.called)
            self.assertEqual(caught.exception.reason, reason)
            self.assertNotIn("private", str(caught.exception))
            self.assertIsNone(caught.exception.__context__)
            self.send.assert_called_once()
