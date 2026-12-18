"""Offline transport and output validation of the advisory vision agent."""
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np
import requests

from drapo.jev import Box, Decision
from drapo.openrouter_agent import API, OpenRouterAgent
from drapo.vision_agent import MODEL, VisionAgent, VisionError, check, configured, decide, decide_login, get_agent, recover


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

    def history(self):
        return [SimpleNamespace(at=t, first_at=t-.25, duplicates=1, image=np.full_like(self.frame, n)) for t, n in (
            (12., 60), (12.5, 120), (13.25, 180))]

    def recover(self, value, *, timeout=30, actions=("notice", "category")):
        self.response._content = json.dumps(envelope(json.dumps(value))).encode()
        return recover(self.history(), actions, goal="Find an activity.", options={"observe": ("menu", None)},
                       phase="event_list", last_action="special", hint="notice -> event_list", timeout=timeout)

    def test_post_transfer_download_waits_with_only_masked_public_history(self):
        wait = sample(choice="wait", reason="loading", valid=0, box_confidence=0, box_2d=[0]*4)
        self.response._content = json.dumps(envelope(json.dumps(wait))).encode()
        frames = self.history()
        decision = decide_login(frames, {"notice"}, timeout=40)
        self.assertIs(type(decision), Decision)
        self.assertEqual((decision.choice, decision.box), ("wait", None))
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 30)
        body = json.loads(self.send.call_args.args[0].body)
        props = body["response_format"]["json_schema"]["schema"]["properties"]
        self.assertNotIn("expected", props)
        self.assertEqual(set(props["choice"]["enum"]), {"notice", "wait", "stop"})
        self.assertEqual(set(props["reason"]["enum"]), {"public_notice", "loading", "risk"})
        system, user = body["messages"]
        self.assertIn("latest foreground", system["content"])
        self.assertIn("progress bar", system["content"])
        text, *parts = user["content"]
        context = json.loads(text["text"])
        self.assertEqual(set(context.pop("controls")), {"notice"})
        self.assertEqual(context, dict(phase="login", frame_ages_ms=[1250, 750, 0], span_ms=1500, duplicates=3))
        self.assertEqual(len(parts), 3)
        for original, part in zip(frames, parts):
            data = part["image_url"]["url"].split(",")[1]
            image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image[500, 200, 0], original.image[0, 0, 0])
            self.assertFalse(image[:30].any() or image[45:60, 10:120].any() or image[-16:].any())

    def test_login_only_allows_current_download_or_notice(self):
        data = sample(choice="download", reason="game_data")
        self.response._content = json.dumps(envelope(json.dumps(data))).encode()
        frames = self.history()[:1]
        result = decide_login(frames, {"notice", "download"}, timeout=2.5)
        self.assertEqual((result.choice, result.box.left), ("download", .31))
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 2.5)
        with self.assertRaises(VisionError):
            decide_login(frames, {"notice"}, timeout=10)
        self.response._content = json.dumps(envelope(json.dumps(sample(expected="home")))).encode()
        with self.assertRaises(VisionError):
            decide_login(frames, {"notice"}, timeout=10)

    def test_login_rejects_invalid_history_transfer_and_expired_budget_before_send(self):
        frames = self.history()
        for history, actions, timeout in (([], set(), 10), (frames*2, set(), 10), (frames[::-1], set(), 10),
                                          (frames, {"notice", "transfer"}, 10), (frames, {"home"}, 10),
                                          (frames, {"notice"}, 0)):
            with self.assertRaises(VisionError) as caught:
                decide_login(history, actions, timeout=timeout)
            self.assertFalse(caught.exception.called)
        self.send.assert_not_called()

    def test_recovery_uses_masked_ordered_frames_and_its_own_deadline(self):
        result = self.recover(sample(expected="event_list"), timeout=44)
        self.assertEqual((result.choice, result.expected, result.box.left), ("notice", "event_list", .31))
        request, = self.send.call_args.args
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 30)
        body = json.loads(request.body)
        props = body["response_format"]["json_schema"]["schema"]["properties"]
        self.assertEqual(set(props["choice"]["enum"]), {"wait", "stop", "unknown", "notice", "category"})
        self.assertIn("category", props["expected"]["enum"])
        self.assertIn("latest foreground", body["messages"][0]["content"])
        text, *parts = body["messages"][1]["content"]
        context = json.loads(text["text"])
        self.assertEqual(set(context.pop("controls")), {"notice", "category"})
        self.assertEqual(context, dict(
            goal="Find an activity.", phase="event_list", task_options=["observe"], last_action="special",
            verified_hint="notice -> event_list", frame_ages_ms=[1250, 750, 0], span_ms=1500, duplicates=3))
        self.assertEqual(len(parts), 3)
        for n, part in zip((60, 120, 180), parts):
            data = part["image_url"]["url"].split(",")[1]
            image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image[500, 200, 0], n)
            self.assertFalse(image[:30].any() or image[45:60, 10:120].any() or image[-16:].any())
        self.assertEqual(self.recover(sample(expected="category"), timeout=1.3).expected, "category")
        self.assertAlmostEqual(sum(self.send.call_args.kwargs["timeout"]), 1.3)

    def test_recovery_only_allows_expected_typed_menu_proposals(self):
        for obj in (sample(expected="depart"), sample(expected="none"), sample(),
                    sample(choice="confirm", expected="home"), sample(choice="category", expected="home")):
            with self.subTest(obj=obj), self.assertRaises(VisionError):
                self.recover(obj)
        self.assertEqual(self.recover(sample(reason="risk", expected="home")).choice, "stop")
        passive = sample(choice="unknown", reason="unrecognized", valid=0, box_2d=[0]*4,
                         box_confidence=0, expected="none")
        result = self.recover(passive)
        self.assertEqual((result.choice, result.expected, result.box), ("unknown", "", None))
        self.send.reset_mock()
        for arg in (dict(timeout=0), dict(actions={"transfer"})):
            with self.assertRaises(VisionError) as caught:
                self.recover(passive, **arg)
            self.assertFalse(caught.exception.called)
        self.send.assert_not_called()

    def test_recovery_discards_late_results_without_changing_passive_timeout(self):
        with patch("drapo.openrouter_agent.monotonic", side_effect=[10., 15.]), self.assertRaises(VisionError) as caught:
            self.recover(sample(expected="menu"), timeout=5)
        self.assertEqual(caught.exception.reason, "timeout")
        self.send.assert_called_once()
        self.result(sample())
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 8)

    def test_facade_uses_shared_worker_configuration_without_request(self):
        agent = get_agent()
        self.assertIsInstance(agent, VisionAgent)
        self.assertIsInstance(agent, OpenRouterAgent)
        self.assertEqual(agent.model, MODEL)
        self.assertTrue(configured())
        for env in ({"DRAPO_COMPONENT": "web"}, {"OPENROUTER_API_KEY": ""}, {"OPENROUTER_API_KEY": "bad key"}):
            with patch.dict(os.environ, env):
                self.assertFalse(configured())
                self.assertFalse(agent.configured())
                with self.assertRaises(VisionError) as caught:
                    agent.classify([self.frame[:16]], {"unknown": "uncertain"})
                self.assertFalse(caught.exception.called)
                self.assertEqual(caught.exception.reason, "unavailable")
        self.send.assert_not_called()

    def test_swapping_provider_at_the_facade_replaces_preflight_and_decision(self):
        result = Decision("wait", 1, 0, None)
        with patch("drapo.vision_agent.get_agent") as select:
            stand_in = select.return_value
            stand_in.configured.return_value = False
            stand_in.decide.return_value = result
            self.assertFalse(configured())
            self.assertIs(decide(self.frame, set(), phase="sync"), result)
            stand_in.decide.assert_called_once_with(self.frame, set(), phase="sync")
        self.send.assert_not_called()

    def test_facade_forwards_only_allowlisted_phase_context(self):
        self.response._content = json.dumps(envelope(json.dumps(sample()))).encode()
        for phase, expected in (("areas", "areas"), ("battle", "battle"), ("private input", "unknown")):
            decide(self.frame, {"notice"}, phase=phase)
            req, = self.send.call_args.args
            self.assertNotIn(b"private input", req.body)
            instructions = json.loads(req.body)["messages"][1]["content"][0]["text"]
            self.assertIn("Current phase: " + expected, instructions)

    def test_menu_request_only_sends_the_supplied_label_strips_and_page_enum(self):
        pages = {"home": "home lobby", "stage": "quest labels", "unknown": "uncertain"}
        self.frame[::2, :, 1] = 10
        crops = (self.frame[:18, :240], self.frame[80:155, 10:330])
        self.response._content = json.dumps(envelope('{"page":"home"}')).encode()
        self.assertEqual(get_agent().classify(crops, pages), "home")
        self.send.assert_called_once()
        req, = self.send.call_args.args
        self.assertEqual((req.method, req.url), ("POST", API))
        body = json.loads(req.body)
        self.assertEqual(body["model"], MODEL)
        self.assertNotIn("tools", body)
        self.assertFalse(body["provider"]["allow_fallbacks"])
        self.assertEqual(body["provider"]["data_collection"], "deny")
        schema = body["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        self.assertEqual(schema["schema"], {"type": "object", "additionalProperties": False,
                         "required": ["page"], "properties": {"page": {"type": "string", "enum": list(pages)}}})
        system, query = body["messages"]
        self.assertIsInstance(system["content"], str)
        text, *parts = query["content"]
        self.assertEqual(json.loads(text["text"]), pages)
        self.assertEqual(len(parts), len(crops))
        for part, crop in zip(parts, crops):
            prefix, data = part["image_url"]["url"].split(",")
            self.assertEqual(prefix, "data:image/png;base64")
            image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
            np.testing.assert_array_equal(image, crop)

    def test_bad_menu_crops_and_missing_unknown_are_never_sent(self):
        good = self.frame[:18, :240]
        for crops in ([], [good] * 6, [self.frame], [good[:7]], [good[:, :11]], [good[:, :, 0]]):
            with self.assertRaises(VisionError) as caught:
                get_agent().classify(crops, {"home": "lobby", "unknown": "uncertain"})
            self.assertFalse(caught.exception.called)
        with self.assertRaises(VisionError):
            get_agent().classify([good], {"home": "lobby"})
        self.send.assert_not_called()

    def test_menu_rejects_out_of_schema_pages_gestures_and_tools(self):
        pages = {"home": "lobby", "unknown": "uncertain"}
        with_tool = envelope('{"page":"home"}')
        with_tool["choices"][0]["message"]["tool_calls"] = [{"name": "tap"}]
        for payload in (envelope('{"page":"private"}'), envelope('{"page":"home","tap":true}'),
                        envelope('{"page":"unknown","page":"home"}'), envelope(json.dumps(sample())), with_tool):
            self.response._content = json.dumps(payload).encode()
            with self.assertRaises(VisionError) as caught:
                get_agent().classify([self.frame[:20]], pages)
            self.assertTrue(caught.exception.called)
            self.assertEqual(caught.exception.reason, "invalid")
            self.assertNotIn("private", str(caught.exception))
            self.assertIsNone(caught.exception.__context__)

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
        self.assertEqual(body["model"], "google/gemini-4-neon")
        self.assertEqual(body["max_tokens"], 2048)
        self.assertNotIn("tools", body)
        self.assertNotIn("models", body)
        self.assertFalse(body["provider"]["allow_fallbacks"])
        self.assertTrue(body["provider"]["require_parameters"])
        self.assertEqual(body["provider"]["data_collection"], "deny")
        self.assertEqual(body["reasoning"], {"effort": "low", "exclude": True})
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

    def test_late_success_is_discarded_without_replay(self):
        with patch("drapo.openrouter_agent.monotonic", side_effect=[12., 20.]), self.assertRaises(VisionError) as caught:
            self.result(sample())
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertTrue(caught.exception.called)
        self.send.assert_called_once()

    def test_timeout_redirect_or_http_error_never_retried_or_echoed(self):
        self.response.headers["Location"] = "https://example.invalid/private"
        self.response._content = b"private diagnostics"
        for failure, status, reason in ((requests.Timeout("private"), 200, "timeout"),
                                        (requests.ConnectionError("private"), 200, "unavailable"),
                                        (None, 408, "timeout"), (None, 504, "timeout"), (None, 524, "timeout"),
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
