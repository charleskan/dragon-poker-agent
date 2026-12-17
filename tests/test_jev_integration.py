"""A full 720 x 1600 round with only HTTP and the ADB command boundary simulated."""
import base64
import json
import os
from threading import Event
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
import requests

from drapo.adb_runtime import Android
from drapo.device import PACKAGE
from drapo.jev import API, MODEL, JevClient
from drapo.jev_engine import run_round
from drapo import openrouter_agent, vision_agent


class JevIntegration(TestCase):
    def test_complete_round(self):
        steps = ("dungeon everyone unknown_notice scroll area stage depart wait play unknown between play "
                 "clear unknown results teammates returned").split()
        pending = iter(steps)
        events, commands, previews = [], [], []
        pixels = np.full((1600, 720, 3), 50, np.uint8)
        pixels[::4] = 120
        pixels[55:85, 25:168] = 170
        phone = Android("simulation", "offline")

        def adb(*args):
            if args[:2] == ("shell", "input"):
                commands.append(args[2:])
                pixels[200:800] ^= 64
                return b""
            if args == ("exec-out", "screencap", "-p"):
                return cv.imencode(".png", pixels)[1].tobytes()
            return {
                ("shell", "settings", "get", "secure", "android_id"): b"offline",
                ("shell", "wm", "size"): b"Physical size: 720x1600",
                ("shell", "pm", "list", "packages", PACKAGE): f"package:{PACKAGE}".encode(),
                ("shell", "dumpsys", "window"): f"mCurrentFocus=Window{{ 0 {PACKAGE}/.Game}}".encode(),
                ("shell", "dumpsys", "input_method"): b"mInputShown=false",
            }[args]

        def send(request, **kwargs):
            body = json.loads(request.body)
            if request.url == openrouter_agent.API:
                self.assertEqual(body["model"], "google/gemini-4-neon")
                self.assertEqual(request.headers["Authorization"], "Bearer offline-secondary")
                phase, = log.unknown.call_args.args
                self.assertIn(phase, ("areas", "battle", "results"))
                fields = body["response_format"]["json_schema"]["schema"]["properties"]
                allowed = {"notice", "wait", "stop"} if phase == "areas" else {"wait", "stop"}
                self.assertEqual(set(fields["choice"]["enum"]), allowed)
                url = body["messages"][1]["content"][1]["image_url"]["url"]
                jpeg = base64.b64decode(url.split(",")[1])
                screen = cv.imdecode(np.frombuffer(jpeg, np.uint8), cv.IMREAD_COLOR)
                self.assertLess(screen[65, 80].max(), 5)
                answer = dict(choice="wait", reason="loading", confidence=.99, probability=.99,
                              valid=0, box_confidence=0, box_2d=[0, 0, 0, 0])
                if phase == "areas":
                    answer.update(choice="notice", reason="public_notice", valid=.99,
                                  box_confidence=.99, box_2d=[300, 700, 350, 800])
                result = dict(finish_reason="stop", message=dict(role="assistant", content=json.dumps(answer)))
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps(dict(model=vision_agent.MODEL, choices=[result])).encode()
                return response
            winner = next(pending)
            self.assertEqual(request.url, API)
            self.assertEqual(body["model"], MODEL)
            jpeg = base64.b64decode(body["state"][1]["image_url"]["url"].split(",")[1])
            screen = cv.imdecode(np.frombuffer(jpeg, np.uint8), cv.IMREAD_COLOR)
            self.assertEqual(screen.shape, (1568, 706, 3))
            self.assertLess(screen[65, 80].max(), 5)  # Character tag stays local.
            questions = body["questions"]
            choices = set(questions["choice"]["criteria"])
            self.assertIn(winner, choices)
            gates = choices - {"wait", "stop"}
            actions = gates - {"between", "clear", "returned", "unknown", "unknown_notice"}
            expected = {"choice": "choice", **{"valid_" + k: "noul" for k in gates},
                        **{"target_" + k: "box" for k in actions}}
            self.assertEqual({k: v["type"] for k, v in questions.items()}, expected)
            answers = {"choice": dict(type="choice", choice=winner, confidence=.99,
                                      probabilities={k: int(k == winner) for k in choices})}
            for name in gates:
                answers["valid_" + name] = dict(type="noul", noul=.99 if name == winner else .01)
            for name in actions:
                edges = {"scroll": (.3, .2, .8, .8), "play": (.5, .7, .7, .86),
                         "depart": (.65, .45, .85, .55)}.get(name, (.1, .35, .3, .45))
                box = dict(zip(("left", "top", "right", "bottom"), edges))
                answers["target_" + name] = dict(type="box", box=box, confidence=.98 if name == winner else .01)
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(dict(model=MODEL, answers=answers,
                                                usage=dict(input_tokens=2300, cost=.0000483))).encode()
            return response

        phone.cmd = adb
        phone.ready()
        client = JevClient("offline")
        self.addCleanup(client.close)
        stop = Event()
        stop.wait = Mock(return_value=False)
        identity = Mock(owns=lambda image: image[65, 80, 0] == 170)
        log = Mock()
        started = monotonic()

        def live_frame(image, captured, phase):
            previews.append((phase, len(commands), captured, image[65, 80].max(), image[1000, 100].max()))

        with (patch("requests.adapters.HTTPAdapter.send", side_effect=send) as http,
              patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline-secondary")):
            done = run_round(phone, client, identity=identity, stop=stop, finish=Event(),
                             deadline=started + 360, report=lambda **data: events.append(data), screen_log=log,
                             live_frame=live_frame)
        self.assertEqual([p[:2] for p in previews], [("battle", 8), ("battle", 9), ("results", 10)])
        for _, _, captured, name, game in previews:
            self.assertTrue(started <= captured <= monotonic())
            self.assertEqual(name, 0)
            self.assertGreater(game, 0)
        self.assertEqual([c.args[0] for c in log.unknown.call_args_list], ["areas", "battle", "results"])
        self.assertTrue(all(c.kwargs["image"][65, 80].max() == 0 for c in log.unknown.call_args_list))
        self.assertEqual([c.kwargs["outcome"] for c in log.decision.call_args_list],
                         ["proposed", "executed", "waiting", "waiting"])
        self.assertEqual(done, 1)
        self.assertEqual(http.call_count, len(steps) + 3)
        self.assertEqual([e["jev"] for e in events if "jev" in e], steps)
        self.assertEqual(sum(e.get("tokens", 0) for e in events), 2300 * len(steps))
        self.assertAlmostEqual(sum(e.get("cost", 0) for e in events), .0000483 * len(steps))
        tap = ("tap", 144, 640)
        card = ("swipe", 432, 1248, 432, 1008, 165)
        self.assertEqual(commands, [tap, tap, ("tap", 540, 520), ("swipe", 396, 1136, 396, 464, 375), tap, tap,
                                    ("tap", 540, 800), card, card, tap, tap])
        self.assertEqual(sum(e.get("victory", 0) for e in events), 1)
        self.assertEqual([e["results"] for e in events if e.get("returned")], [1])
