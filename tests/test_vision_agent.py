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
from drapo.vision_agent import (MODEL, REFILL_GOAL, REFILL_HEADER_GOAL, REFILL_HEADINGS, SPLIT_RESULTS_GOAL,
                                VisionAgent, VisionError, check, configured, decide, get_agent, recover)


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
            (12.5, 120), (13.25, 180))]

    def recover(self, *calls, timeout=30, frames=None, phase="event_list", goal="Find an activity."):
        self.response._content = json.dumps(answer(*calls)).encode()
        return recover(self.history() if frames is None else frames, goal=goal,
                       phase=phase, last_action="special", hint="tap -> event_list", timeout=timeout)

    def test_split_results_requires_an_independent_choice_and_both_button_boxes(self):
        context = dict(phase="results", goal=SPLIT_RESULTS_GOAL)
        self.assertEqual(self.recover(tool("stop"), **context).choice, "stop")
        self.send.assert_called_once()
        body = json.loads(self.send.call_args.args[0].body)
        tools = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
        self.assertEqual(set(tools), {"tap", "stop"})
        text, latest = body["messages"][1]["content"]
        self.assertEqual(text["text"], SPLIT_RESULTS_GOAL)
        self.assertEqual(latest["type"], "image_url")
        left, right = [100, 900, 350, 960], [650, 900, 900, 960]
        args = dict(x=225, y=930, state="results_with_retry", intent="return_only", target="次へ",
                    shared=False, level_progress=True, target_box=left, retry_box=right)
        self.assertEqual(set(tools["tap"]["properties"]), set(args))
        self.assertEqual(set(tools["tap"]["required"]), set(args))
        for values in (args, dict(args, x=775, target_box=right, retry_box=left)):
            reply = self.recover(tool("tap", **values), **context)
            self.assertEqual(reply.points, (values["x"], 930))
            self.assertEqual(reply.target_box, tuple(values["target_box"]))
            self.assertEqual(reply.retry_box, tuple(values["retry_box"]))
            self.assertIs(reply.level_progress, True)
            self.assertIs(reply.shared, False)
            self.assertEqual((reply.state, reply.intent, reply.target), ("results_with_retry", "return_only", "次へ"))
            self.assertEqual((reply.win_box, reply.gain_box), ((), ()))
        invalid = [{k: v for k, v in args.items() if k != field} for field in args]
        invalid.extend(dict(args, **change) for change in (
            dict(shared=0), dict(shared=True), dict(level_progress=1), dict(level_progress=False),
            dict(state="results"), dict(intent="retry"), dict(target="再戦"), dict(x=775), dict(y=899),
            dict(win_box=left), dict(gain_box=right), dict(retry_box=left), dict(target_box=[80, 900, 510, 960]),
            dict(retry_box=[700, 960, 900, 910]), dict(retry_box=[600, 910, 1001, 960]),
            dict(retry_box=[650, 800, 920, 890]),
            dict(retry_box=[True, 910, 900, 960]), dict(retry_box=[650.0, 910, 900, 960])))
        for values in invalid:
            with self.assertRaises(VisionError) as caught:
                self.recover(tool("tap", **values), **context)
            self.assertEqual((caught.exception.reason, caught.exception.input_tokens, caught.exception.cost),
                             ("tool_args", 412, .001))
        for phase, goal in (("results", SPLIT_RESULTS_GOAL + " "), ("event_run", SPLIT_RESULTS_GOAL),
                            ("event_run", REFILL_GOAL), ("loss_return", SPLIT_RESULTS_GOAL)):
            with self.assertRaises(VisionError):
                self.recover(tool("tap", **args), phase=phase, goal=goal)

    def test_split_results_keeps_known_usage_even_for_unusable_decisions(self):
        for payload in (answer(tool("victory")), answer(tool("stop"), tool("stop")), answer({}),
                        answer(dict(type="function", function=dict(name="tap", arguments="{"))),
                        dict(answer(tool("stop")), choices=[])):
            self.response._content = json.dumps(payload).encode()
            with self.assertRaises(VisionError) as caught:
                recover(self.history(), phase="results", goal=SPLIT_RESULTS_GOAL, last_action=None, hint="", timeout=10)
            self.assertTrue(caught.exception.called)
            self.assertEqual((caught.exception.input_tokens, caught.exception.cost), (412, .001))
        with patch("drapo.openrouter_agent.monotonic", side_effect=[10., 15.]), self.assertRaises(VisionError) as caught:
            self.recover(tool("stop"), phase="results", goal=SPLIT_RESULTS_GOAL, timeout=5)
        self.assertEqual((caught.exception.reason, caught.exception.cost), ("timeout", .001))

    def test_restoration_notice_only_accepts_exact_free_dismissal_or_stop(self):
        context = dict(phase="event_run", goal=REFILL_GOAL, frames=self.history()[-1:])
        reply = self.recover(tool("stop"), **context)
        self.assertEqual((reply.choice, reply.input_tokens, reply.cost), ("stop", 412, .001))
        body = json.loads(self.send.call_args.args[0].body)
        tools = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
        self.assertEqual(set(tools), {"tap", "stop"})
        self.assertNotIn("teach future runs", body["messages"][0]["content"])
        self.assertNotIn("enter the requested dungeon", body["messages"][0]["content"])
        args = dict(x=500, y=555, state="refill_done", shared=False, target_box=[400, 535, 600, 575],
                    intent="dismiss_only", target="OK")
        self.assertEqual(set(tools["tap"]["required"]), set(args))
        self.assertFalse(tools["tap"]["additionalProperties"])
        for target in ("OK", "閉じる", "とじる", "クローズ", "CLOSE", "message"):
            intent = "tap_anywhere" if target == "message" else "dismiss_only"
            reply = self.recover(tool("tap", **dict(args, intent=intent, target=target)), **context)
            self.assertEqual((reply.state, reply.shared, reply.intent, reply.target), ("refill_done", False, intent, target))
            self.assertEqual((reply.points, reply.target_box, reply.cost), ((500, 555), (400, 535, 600, 575), .001))
        invalid = [tool("tap", **{k: v for k, v in args.items() if k != key}) for key in args]
        invalid += [tool("tap", **dict(args, **change)) for change in (
            dict(shared=True), dict(shared=0), dict(state="refill"), dict(intent="purchase"), dict(target="復活"),
            dict(target="message"), dict(intent="tap_anywhere"), dict(x=700), dict(target_box=[0, True, 540, 555]))]
        for call in (*invalid, tool("finish"), tool("wait", ms=1), tool("back"), tool("screenshot")):
            with self.subTest(call=call), self.assertRaises(VisionError) as caught:
                self.recover(call, **context)
            self.assertEqual((caught.exception.input_tokens, caught.exception.cost), (412, .001))
        with self.assertRaises(VisionError) as caught:
            self.recover(tool("tap", **args), tool("stop"), **context)
        self.assertEqual((caught.exception.reason, caught.exception.cost), ("tool_count", .001))
        for phase, goal in (("event_run", REFILL_GOAL + "x"), ("events", REFILL_GOAL)):
            self.assertEqual(self.recover(tool("back"), phase=phase, goal=goal).choice, "back")

    def test_restoration_heading_boxes_are_required_only_for_the_exact_header_goal(self):
        context = dict(phase="event_run", goal=REFILL_HEADER_GOAL, frames=self.history()[-1:])
        args = dict(x=500, y=555, state="refill_done", shared=False, target_box=[400, 535, 600, 575],
                    intent="dismiss_only", target="OK", heading="回復完了", heading_box=[367, 404, 634, 438],
                    restored_box=[308, 469, 702, 501])
        for heading in REFILL_HEADINGS:
            reply = self.recover(tool("tap", **dict(args, heading=heading)), **context)
            self.assertEqual((reply.heading, reply.heading_box, reply.restored_box),
                             (heading, tuple(args["heading_box"]), tuple(args["restored_box"])))
            self.assertEqual((reply.input_tokens, reply.cost), (412, .001))
        body = json.loads(self.send.call_args.args[0].body)
        tools = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
        self.assertEqual(set(tools), {"tap", "stop"})
        self.assertEqual(set(tools["tap"]["required"]), set(args))
        self.assertEqual(tools["tap"]["properties"]["heading"]["enum"], list(REFILL_HEADINGS))
        self.assertEqual(self.recover(tool("stop"), **context).heading_box, ())
        anywhere = dict(args, intent="tap_anywhere", target="message", restored_box=[401, 535, 600, 575])
        self.assertEqual(self.recover(tool("tap", **anywhere), **context).restored_box, tuple(anywhere["restored_box"]))
        invalid = [{k: v for k, v in args.items() if k != key} for key in args]
        invalid.extend(dict(args, heading=h) for h in ("", "購入", "回復完了 ", None, []))
        invalid.extend(dict(args, **{key: box}) for key in ("heading_box", "restored_box")
                       for box in (None, [1, 2, 3], [0, True, 10, 20], [0, 2.5, 3, 4], [-1, 2, 3, 4],
                                   [0, 0, 2, 1001], [4, 2, 3, 6], [1, 3, 9, 3]))
        for values in invalid:
            with self.assertRaises(VisionError) as caught:
                self.recover(tool("tap", **values), **context)
            self.assertEqual((caught.exception.reason, caught.exception.input_tokens, caught.exception.cost),
                             ("tool_args", 412, .001))
        for phase, goal in (("event_run", REFILL_GOAL), ("event_run", REFILL_HEADER_GOAL + "x"),
                            ("events", REFILL_HEADER_GOAL), ("results", REFILL_HEADER_GOAL)):
            with self.assertRaises(VisionError):
                self.recover(tool("tap", **args), phase=phase, goal=goal)

    def test_restoration_rejection_does_not_guess_price_or_take_another_models_usage(self):
        for payload, expected in ((dict(usage=dict(prompt_tokens=4)), (4, None)),
                                  (dict(usage=dict(prompt_tokens=True, cost=-1)), (0, None)),
                                  (dict(model="other"), (0, None))):
            self.response._content = json.dumps(answer(tool("tap", x=1, y=2)) | payload).encode()
            with self.assertRaises(VisionError) as caught:
                recover(self.history()[-1:], phase="event_run", goal=REFILL_GOAL, last_action=None, hint="", timeout=10)
            self.assertEqual((caught.exception.input_tokens, caught.exception.cost), expected)

    def test_navigation_tools_do_not_depend_on_page_or_button_names(self):
        for phase in ("event_run", "results", "login", "home", "sync", "difficulty", "event_list", "return_home", "menu"):
            self.assertEqual(self.recover(tool("screenshot"), phase=phase).choice, "screenshot")
            body = json.loads(self.send.call_args.args[0].body)
            schema = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
            self.assertNotIn("response_format", body)
            self.assertEqual(body["tool_choice"], "required")
            outcomes = {"victory", "defeat"} if phase == "results" else {"finish"}
            self.assertEqual(set(schema), {"screenshot", "wait", "stop", "tap", "swipe", "back"} | outcomes)
            self.assertEqual(schema["tap"]["required"], ["x", "y"])
            self.assertEqual(schema["swipe"]["required"], ["x1", "y1", "x2", "y2"])
            self.assertEqual(schema["back"]["required"], [])
            gestures = {name for name, params in schema.items() if "shared" in params["properties"]}
            self.assertEqual(gestures, {"tap", "swipe", "back"} if phase == "event_run" else set())
            self.assertEqual(schema["wait"]["required"], ["ms"])
        self.send.reset_mock()
        for frames in ([], self.history()*2, self.history()[::-1]):
            with self.assertRaises(VisionError):
                self.recover(tool("back"), frames=frames)
        self.send.assert_not_called()

    def test_only_results_can_report_victory_and_generic_finish_is_unavailable(self):
        proof = [100, 400, 800, 500]
        victory = self.recover(tool("victory", win_box=proof), phase="results")
        self.assertEqual(victory.choice, "victory")
        self.assertEqual(victory.win_box, tuple(proof))
        system = json.loads(self.send.call_args.args[0].body)["messages"][0]["content"]
        self.assertIn("call victory", system)
        self.assertNotIn("finish", system)
        for phase, action in (("results", "finish"), ("event_run", "victory"), ("events", "victory")):
            with self.subTest(phase=phase), self.assertRaises(VisionError) as caught:
                self.recover(tool(action), phase=phase)
            self.assertEqual(caught.exception.reason, "tool_forbidden")

    def test_defeat_and_return_tools(self):
        self.assertEqual(self.recover(tool("defeat"), phase="results").choice, "defeat")
        for phase in ("event_run", "loss_return"):
            with self.assertRaises(VisionError) as caught:
                self.recover(tool("defeat"), phase=phase)
            self.assertEqual(caught.exception.reason, "tool_forbidden")
        box = [350, 900, 650, 970]
        decision = self.recover(tool("tap", x=500, y=925, target="次へ", target_box=box), phase="loss_return")
        self.assertEqual(decision.target_box, tuple(box))
        body = json.loads(self.send.call_args.args[0].body)
        self.assertEqual({t["function"]["name"] for t in body["tools"]}, {"screenshot", "wait", "tap", "finish", "stop"})
        for args in (dict(target="次へ"), dict(target_box=box), dict(target="次へ", target_box=[0, 0, 10, 10])):
            with self.assertRaises(VisionError) as caught:
                self.recover(tool("tap", x=500, y=925, **args), phase="loss_return")
            self.assertEqual(caught.exception.reason, "tool_args")

    def test_only_event_run_gestures_can_opt_in_to_sharing(self):
        for name, coords in (("tap", dict(x=50, y=70)), ("swipe", dict(x1=0, y1=500, x2=950, y2=50)), ("back", {})):
            local = self.recover(tool(name, **coords), phase="event_run")
            shared = self.recover(tool(name, shared=True, **coords), phase="event_run")
            self.assertFalse(local.shared)
            self.assertTrue(shared.shared)
            self.assertEqual(local.gesture(), shared.gesture())
        for phase, call in (("event_run", tool("tap", shared=True, x=100)),
                            ("event_run", tool("back", shared=1)),
                            ("event_run", tool("wait", shared=True, ms=1000)),
                            ("results", tool("back", shared=True))):
            with self.subTest(phase=phase, call=call), self.assertRaises(VisionError) as caught:
                self.recover(call, phase=phase)
            self.assertEqual(caught.exception.reason, "tool_args")

    def test_public_event_label_guidance_keeps_the_box_optional(self):
        plain = self.recover(tool("tap", x=150, y=300, target="$event"), phase="event_run")
        system = json.loads(self.send.call_args.args[0].body)["messages"][0]["content"]
        self.assertIn("$event", system)
        self.assertIn("target_box", system)
        self.assertIn("counters", system)
        annotated = self.recover(tool("tap", x=150, y=300, target="$event",
                                      target_box=[100, 275, 240, 325]), phase="event_run")
        self.assertEqual(plain.gesture(), annotated.gesture())
        self.assertEqual(annotated.target_box, (100, 275, 240, 325))

    def test_win_annotation_is_optional_and_scoped_to_results(self):
        tap = tool("tap", x=150, y=300, win_box=[100, 400, 800, 500])
        self.assertEqual(self.recover(tap, phase="results").win_box, (100, 400, 800, 500))
        self.assertEqual(self.recover(tool("tap", x=150, y=300, win_box=[0]), phase="results").win_box, ())
        gain = tool("tap", x=150, y=300, gain_box=[100, 400, 800, 500])
        result = self.recover(gain, phase="results")
        self.assertEqual((result.gain_box, result.win_box), ((100, 400, 800, 500), ()))
        with self.assertRaises(VisionError):
            self.recover(gain, phase="event_run")
        with self.assertRaises(VisionError):
            self.recover(tap, phase="event_run")

    def test_grounded_tap_annotations_are_optional_and_never_change_the_input(self):
        for phase in ("events", "event_run", "results"):
            tap = self.recover(tool("tap", x=150, y=300, state="List", target="$difficulty",
                                    intent="choose level", target_box=[100, 200, 300, 400]), phase=phase)
            self.assertEqual((tap.state, tap.intent, tap.target), ("List", "choose level", "$difficulty"))
            self.assertEqual(tap.target_box, (100, 200, 300, 400))
            for crop in (None, "bad", [1, False, 300, 500], [1, 2], [3, 4, 1, 2], [1, 2, 1001, 500]):
                other = self.recover(tool("tap", x=150, y=300, target_box=crop,
                                          intent="a"*81, state=[1], target="bad\x00"), phase=phase)
                self.assertEqual(other.gesture(), tap.gesture())
                self.assertEqual((other.target_box, other.intent, other.state, other.target), ((), "", "", ""))
        for param in ("$deck", "$sp"):
            tap = self.recover(tool("tap", x=150, y=300, shared=True, target=param), phase="event_run")
            self.assertFalse(tap.shared)
        with self.assertRaises(VisionError):
            self.recover(tool("tap", x=150, y=300, target="$event"), phase="login")

    def test_agent_catalogue_and_departure_tools_are_scoped_to_the_task(self):
        event = dict(title="New ✨ Festival", until=None, levels=[dict(name="EX", stp=110, access="open")])
        partial = tool("record_event", title=event["title"], levels=[dict(name="EX")])
        self.assertEqual(self.recover(partial, phase="events").event,
                         dict(title=event["title"], until=None, levels=[dict(name="EX", stp=None, access="unknown")]))
        report = tool("record_event", **event)
        self.assertEqual(self.recover(report, phase="events").event, event)
        self.assertEqual(self.recover(tool("tap", x=550, y=812), phase="event_run").points, (550, 812))
        for phase in ("event_run", "login", "results"):
            with self.assertRaises(VisionError):
                self.recover(report, phase=phase)

    def test_catalogue_reports_share_one_response_and_optional_navigation(self):
        events = tuple(dict(title=name, levels=[], until=None) for name in ("Festival", "Raid"))
        first, second = (tool("record_event", **event) for event in events)
        self.assertEqual(self.recover(first, phase="events").events, ())
        reports = self.recover(first, second, phase="events")
        self.assertEqual((reports.choice, reports.event, reports.events), ("record_event", events[0], events))
        tap = self.recover(first, tool("tap", x=250, y=600, target="Next"), second, phase="events")
        self.assertEqual((tap.choice, tap.points, tap.target), ("tap", (250, 600), "Next"))
        self.assertEqual((tap.events, tap.event), (events, None))
        self.assertEqual((tap.input_tokens, tap.cost), (412, .001))
        finish = self.recover(first, second, tool("finish"), phase="events")
        self.assertEqual((finish.choice, finish.events), ("finish", events))
        wait = self.recover(first, tool("wait", ms=400), phase="events")
        self.assertEqual((wait.choice, wait.ms, wait.events), ("wait", 400, events[:1]))

    def test_catalogue_batches_reject_invalid_calls_and_multiple_actions(self):
        report = tool("record_event", title="Raid", levels=[])
        bad = tool("record_event", title="Raid", levels=[dict(name="EX", stp=False)])
        tap = tool("tap", x=250, y=600)
        for phase, calls, reason in (
            ("events", (report, tap, bad), "tool_args"),
            ("events", (report, tool("tap", x=-1, y=600)), "tool_args"),
            ("events", (report, tool("victory")), "tool_forbidden"),
            ("events", (report, tap, tool("finish")), "tool_count"),
            ("events", (tap, tap), "tool_count"),
            ("event_run", (report, tap), "tool_count"),
        ):
            with self.subTest(phase=phase, calls=calls), self.assertRaises(VisionError) as caught:
                self.recover(*calls, phase=phase)
            self.assertEqual(caught.exception.reason, reason)

    def test_agent_gestures_use_whole_image_normalized_coordinates(self):
        self.assertEqual(self.recover(tool("tap", x=1000, y=0)).gesture(), dict(op="tap", x=539, y=0))
        swipe = self.recover(tool("swipe", x1=800, y1=400, x2=100, y2=850))
        self.assertEqual(swipe.gesture(), dict(op="swipe", x=432, y=480, x2=54, y2=1020, ms=375))
        self.assertEqual(self.recover(tool("back")).gesture(), dict(op="back"))
        self.assertEqual(self.recover(tool("wait", ms=1200)).ms, 1200)

    def test_recovery_uses_masked_ordered_frames_and_its_own_deadline(self):
        result = self.recover(tool("tap", x=310, y=690), timeout=44)
        self.assertEqual((result.choice, result.points), ("tap", (310, 690)))
        request, = self.send.call_args.args
        self.assertEqual(sum(self.send.call_args.kwargs["timeout"]), 44)
        body = json.loads(request.body)
        self.assertIn("latest foreground", body["messages"][0]["content"])
        text, *parts = body["messages"][1]["content"]
        context = json.loads(text["text"])
        self.assertEqual(context, dict(
            goal="Find an activity.", phase="event_list", last_action="special",
            verified_hint="tap -> event_list", frame_ages_ms=[750, 0], span_ms=1000, duplicates=2))
        self.assertEqual(len(parts), 2)
        for n, part in zip((120, 180), parts):
            data = part["image_url"]["url"].split(",")[1]
            image = cv.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(image[500, 200, 0], n)
            self.assertFalse(image[:30].any() or image[45:60, 10:120].any() or image[-16:].any())
        self.assertEqual(self.recover(tool("finish"), timeout=1.3).choice, "finish")
        self.assertAlmostEqual(sum(self.send.call_args.kwargs["timeout"]), 1.3)

    def test_response_must_be_one_device_tool_and_nothing_else(self):
        for reply, reason in ((envelope("private"), "tool_count"), (answer(TAP, TAP), "tool_count"),
                              (answer(tool("shell")), "tool_forbidden"), (answer(TAP), "tool_forbidden"),
                              (answer(tool("tap", x=1)), "tool_args"), (answer(tool("back", click=True)), "tool_args"),
                              (answer(tool("tap", x=True, y=0)), "tool_args"),
                              (answer(tool("swipe", x1=0, y1=1, x2=1, y2=1001)), "tool_args"),
                              (answer(tool("wait", ms=-1)), "tool_args")):
            self.response._content = json.dumps(reply).encode()
            with self.subTest(reply=reply), self.assertRaises(VisionError) as caught:
                recover(self.history(), phase="login", goal="lobby", last_action=None, hint="", timeout=10)
            self.assertEqual(caught.exception.reason, reason)
            self.assertTrue(caught.exception.called)
            self.assertNotIn("private", str(caught.exception))
        self.send.reset_mock()
        with self.assertRaises(VisionError) as caught:
            self.recover(tool("back"), timeout=0)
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

    def test_exploration_distinguishes_rate_limits_from_request_rejections(self):
        for status, reason in ((403, "blocked"), (408, "timeout"), (429, "unavailable"), (503, "unavailable")):
            self.response.status_code = status
            with self.assertRaises(VisionError) as caught:
                self.recover(tool("wait", ms=1000), phase="events")
            self.assertEqual(caught.exception.reason, reason)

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
                                        (None, 307, "unavailable"), (None, 403, "blocked"),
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
