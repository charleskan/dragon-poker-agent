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
from drapo.vision_agent import MODEL, VisionAgent, VisionError, check, configured, decide, get_agent, recover


def tool(name="notice", **args):
    return dict(type="function", function=dict(name=name, arguments=json.dumps(args)))


def answer(*calls):
    payload = envelope(None)
    payload["choices"][0].update(finish_reason="tool_calls", message=dict(role="assistant", tool_calls=calls))
    return payload


TAP = tool(box_2d=[611, 310, 690, 551])
WAIT = tool("wait")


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
        self.response._content = json.dumps(answer(value)).encode()
        return decide(self.frame, actions)

    def history(self):
        return [SimpleNamespace(at=t, first_at=t-.25, duplicates=1, image=np.full_like(self.frame, n)) for t, n in (
            (12., 60), (12.5, 120), (13.25, 180))]

    def recover(self, value, *, timeout=30, actions=("notice", "category")):
        self.response._content = json.dumps(answer(value)).encode()
        return recover(self.history(), actions, goal="Find an activity.", options={"observe": ("menu", None)},
                       phase="event_list", last_action="special", hint="notice -> event_list", timeout=timeout)

    def test_login_shares_history_schema_but_only_offers_its_authorized_controls(self):
        def request(actions, value, *, frames=None, timeout=30):
            self.response._content = json.dumps(answer(value)).encode()
            return recover(self.history() if frames is None else frames, actions, goal="Reach the lobby",
                           options={}, phase="login", last_action=None, hint="notice -> home", timeout=timeout)

        wait = WAIT
        self.assertEqual(request({"notice"}, wait).choice, "wait")
        body = json.loads(self.send.call_args.args[0].body)
        context = json.loads(body["messages"][1]["content"][0]["text"])
        self.assertEqual(context["verified_hint"], "notice -> home")
        self.assertEqual({t["function"]["name"] for t in body["tools"]}, {"notice", "wait", "stop"})
        self.assertEqual(context["phase"], "login")
        download = tool("download", box_2d=[611, 310, 690, 551])
        self.assertEqual(request({"notice", "download"}, download).choice, "download")
        with self.assertRaises(VisionError):
            request({"notice"}, download)
        self.send.reset_mock()
        for frames in ([], self.history()*2, self.history()[::-1]):
            with self.assertRaises(VisionError):
                request({"notice"}, wait, frames=frames)
        for action in ("transfer", "home", "category"):
            with self.assertRaises(VisionError):
                request({action}, wait)
        with self.assertRaises(VisionError):
            self.recover(download, actions={"download"})
        self.send.assert_not_called()

    def test_recovery_uses_masked_ordered_frames_and_its_own_deadline(self):
        result = self.recover(tool(box_2d=[611, 310, 690, 551], landmark=[200, 480]), timeout=44)
        self.assertEqual((result.choice, result.landmark, result.box.left), ("notice", (.2, .48), .31))
        request, = self.send.call_args.args
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 30)
        body = json.loads(request.body)
        self.assertNotIn("response_format", body)
        self.assertEqual(body["tool_choice"], "required")
        schema = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
        self.assertEqual(set(schema), {"wait", "stop", "resume", "notice", "category"})
        self.assertEqual(schema["notice"]["required"], ["box_2d"])
        self.assertEqual(set(schema["notice"]["properties"]), {"box_2d", "landmark"})
        self.assertEqual(schema["wait"]["properties"], {})
        self.assertIn("latest foreground", body["messages"][0]["content"])
        text, *parts = body["messages"][1]["content"]
        context = json.loads(text["text"])
        self.assertEqual(context, dict(
            goal="Find an activity.", phase="event_list", task_options=["observe"], last_action="special",
            verified_hint="notice -> event_list", frame_ages_ms=[1250, 750, 0], span_ms=1500, duplicates=3))
        self.assertEqual(len(parts), 3)
        for n, part in zip((60, 120, 180), parts):
            data = part["image_url"]["url"].split(",")[1]
            image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image[500, 200, 0], n)
            self.assertFalse(image[:30].any() or image[45:60, 10:120].any() or image[-16:].any())
        self.assertEqual(self.recover(tool("resume"), timeout=1.3).choice, "resume")
        self.assertAlmostEqual(sum(self.send.call_args.kwargs["timeout"]), 1.3)

    def test_response_must_be_one_permitted_tool_and_learning_is_optional(self):
        for reply, reason in ((envelope("private"), "tool_count"), (answer(TAP, TAP), "tool_count"),
                              (answer(tool("confirm")), "tool_forbidden"), (answer(tool("notice")), "tool_args"),
                              (answer(tool("wait", click=True)), "tool_args")):
            self.response._content = json.dumps(reply).encode()
            with self.subTest(reply=reply), self.assertRaises(VisionError) as caught:
                recover(self.history(), ["notice"], phase="login", goal="lobby", options={},
                        last_action=None, hint="", timeout=10)
            self.assertEqual(caught.exception.reason, reason)
            self.assertTrue(caught.exception.called)
            self.assertNotIn("private", str(caught.exception))
        result = self.recover(tool(box_2d=[610, 200, 650, 400], landmark=[-5, 0]))
        self.assertEqual((result.choice, result.landmark), ("notice", None))
        self.send.reset_mock()
        for arg in (dict(timeout=0), dict(actions={"transfer"})):
            with self.assertRaises(VisionError) as caught:
                self.recover(WAIT, **arg)
            self.assertFalse(caught.exception.called)
        self.send.assert_not_called()

    def test_recovery_discards_late_results_without_changing_passive_timeout(self):
        with patch("drapo.openrouter_agent.monotonic", side_effect=[10., 15.]), self.assertRaises(VisionError) as caught:
            self.recover(TAP, timeout=5)
        self.assertEqual(caught.exception.reason, "timeout")
        self.send.assert_called_once()
        self.result(TAP)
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
        self.response._content = json.dumps(answer(TAP)).encode()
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
                        envelope('{"page":"unknown","page":"home"}'), envelope(json.dumps({"choice": "notice"})), with_tool):
            self.response._content = json.dumps(payload).encode()
            with self.assertRaises(VisionError) as caught:
                get_agent().classify([self.frame[:20]], pages)
            self.assertTrue(caught.exception.called)
            self.assertEqual(caught.exception.reason, "invalid")
            self.assertNotIn("private", str(caught.exception))
            self.assertIsNone(caught.exception.__context__)

    def test_one_redacted_observation_no_self_scores_or_failover(self):
        decision = self.result(TAP)
        self.assertIsInstance(decision, Decision)
        self.assertEqual((decision.choice, decision.valid, decision.probability, decision.confidence),
                         ("notice", None, None, None))
        self.assertEqual(decision.box, Box(.31, .611, .551, .69, None))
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
        self.assertEqual(body["tool_choice"], "required")
        self.assertNotIn("models", body)
        self.assertFalse(body["provider"]["allow_fallbacks"])
        self.assertTrue(body["provider"]["require_parameters"])
        self.assertEqual(body["provider"]["data_collection"], "deny")
        self.assertEqual(body["reasoning"], {"effort": "low", "exclude": True})
        self.assertNotIn("response_format", body)
        self.assertEqual({t["function"]["name"] for t in body["tools"]}, {"notice", "wait", "stop"})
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
        for action in ("download", "transfer"):
            call = tool(action, box_2d=[610, 200, 650, 400])
            result = self.result(call, {action})
            self.assertEqual(result.choice, action)
            self.assertIsNone(result.box.confidence)
            with self.assertRaises(VisionError):
                self.result(call)

    def test_passive_only_tools_reject_unoffered_gestures(self):
        self.assertEqual(self.result(WAIT, set()).choice, "wait")
        body = json.loads(self.send.call_args.args[0].body)
        self.assertEqual({t["function"]["name"] for t in body["tools"]}, {"wait", "stop"})
        self.assertEqual(self.result(tool("stop"), set()).choice, "stop")
        with self.assertRaises(VisionError):
            self.result(TAP, set())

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

    def test_bad_coordinates_and_duplicate_arguments_never_enable_a_tap(self):
        duplicated = tool()
        duplicated["function"]["arguments"] = '{"box_2d":[0,0,20,30],"box_2d":[0,0,20,30]}'
        for obj in (duplicated, tool(extra="private", box_2d=[0,0,20,30]), tool(box_2d=[1, 2, 3]),
                    tool(box_2d=[0, 0, 10, 1001]), tool(box_2d=[100, 20, 10, 30]),
                    tool(box_2d=[0, 0, 40, False]), tool(box_2d=[1, 1, 2, 1])):
            with self.subTest(obj=obj), self.assertRaises(VisionError) as caught:
                self.result(obj)
            self.assertTrue(caught.exception.called)
            self.assertEqual(caught.exception.reason, "tool_args")

    def test_untrusted_message_rejected_and_optional_usage_cannot_block_a_tool(self):
        for key, value in (("function_call", {"name": "tap"}), ("role", "user"), ("refusal", "private")):
            response = answer(TAP)
            response["choices"][0]["message"][key] = value
            self.response._content = json.dumps(response).encode()
            with self.assertRaises(VisionError):
                decide(self.frame, {"notice"})
        ok = answer(TAP)
        self.response._content = json.dumps(dict(ok, usage={"cost": -1})).encode()
        self.assertIsNone(decide(self.frame, {"notice"}).cost)
        for response in (dict(ok, model="other"), dict(ok, choices=ok["choices"]*2),
                         dict(ok, choices=[dict(ok["choices"][0], finish_reason="length")]), envelope("private")):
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
            self.result(TAP)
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
