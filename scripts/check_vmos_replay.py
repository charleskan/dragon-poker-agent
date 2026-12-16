"""Offline V08 rehearsal with private crops. No provider, ADB, browser or keys.

Use the actual V08 panels and returned menu with the existing recorded
departure and clear samples. This checks controller logic, not live timing.
"""
import argparse
import asyncio
import os
from pathlib import Path
import shutil
import tempfile
from threading import Event
from unittest.mock import patch

import av
import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.quests import read
from drapo.semantic import Router
from drapo.stream import process
from scripts.check_quest_stream import Recording
from scripts.farm import options
from scripts.vmos_after import OneRun, reach_home, reference
from scripts.vmos_profile import Grass


class Screens:
    def __init__(self, folder):
        self.folder = folder
        self.taps = []
        self.seq = 0
        self.keys = iter(())

    def read(self, name):
        path = self.folder / (name + ".png")
        if not path.is_file():
            raise FileNotFoundError(name)
        return cv.imread(str(path))

    def sample(self, name):
        if name == "title":
            return np.roll(read(Path("private/quests/login/title.png")), 17, axis=0)
        # Restore only the inspected bands in a blank viewport. Use the
        # separate private character strip in place of the Android status bar.
        im = np.zeros((1200, 540, 3), np.uint8)
        crop = self.read(name)
        y, x = {560: (260, 20), 1058: (100, 0), 1079: (101, 0)}[len(crop)]
        im[y:y+len(crop), x:x+crop.shape[1]] = crop
        if name != "check-panel":
            im[36:68, 12:128] = self.read("character-strip")
            if name in ("video-stage", "inspect-stage"):
                im[:104, 134:423] = self.read("video-stp" if name == "video-stage" else "stage-stp")
        return im

    def show(self, *names):
        self.keys = iter(key for key in names for _ in range(2))

    def observe(self):
        self.seq += 1
        return Frame(self.sample(next(self.keys)), PACKAGE, 1080, 2400, self.seq)

    def check_game(self):
        pass

    def act(self, action, *, frame):
        assert frame.seq == self.seq
        self.taps.append(action)
        self.seq += 1
        return {"seq": self.seq}


def menus(phone, state):
    (state / "submission.lock").touch()
    for name in ("after-bonus", "after-reward", "after-ticket", "after-collab", "stp-row"):
        shutil.copyfile(phone.folder / (name + ".png"), state / (name + ".png"))
    patches = reference(phone.folder / "check-panel.png")
    profile = Grass(state)

    def no_ocr(im):
        raise AssertionError("Unexpected screen")

    def resume():
        return reach_home(phone, state, lambda _: None, no_ocr, profile=profile, patches=patches)

    phone.show("title", "check-panel", "after-panel", "daily-panel", "after-bonus", "after-reward",
               "after-ticket", "after-collab", "after-reminder", "after-milestone")
    with patch("time.sleep"):
        owner = resume()
        assert [(a["x"], a["y"]) for a in phone.taps] == [
            (500, 1244), (700, 1294), (794, 1460), (532, 1600), (530, 1498),
            (988, 746), (546, 1362), (544, 1364)]
        assert owner.owns(phone.sample("after-milestone"))
        phone.show("after-milestone", "return-progress", "inspect-area", "area-scroll",
                   "area-lower", "inspect-stage")
        profile.prepare(phone, lambda _: None, until=float("inf"))
        assert [a["op"] for a in phone.taps[8:]] == ["tap", "tap", "swipe", "swipe", "tap"]
        # Simulate a new controller process while the stage list is visible.
        profile = Grass(state)
        phone.show("inspect-stage", "inspect-stage")
        assert resume().raw == owner.raw
        profile.prepare(phone, lambda _: None, until=float("inf"))
        assert len(phone.taps) == 13 and not (state / "grass.lock").exists()
    return profile


async def results(phone, profile, state):
    frames = {"stage": phone.sample("video-stage"), "result": phone.sample("after-session"),
              "everyone": phone.sample("return-progress")}
    frames["depart"] = np.roll(read(profile.route.samples["depart"]), 17, axis=0)
    frames["depart"][36:68, 12:128] = frames["stage"][36:68, 12:128]
    with np.load("private/quests/tests.npz", allow_pickle=False) as data:
        frames["event_clear"] = np.roll(data["event_clear"], 17, axis=0)
    images = {k: av.VideoFrame.from_ndarray(v, format="bgr24") for k, v in frames.items()}
    replay = Recording(images, ["stage", "depart", "event_clear", "result", "everyone"])
    first = Frame(frames["stage"], PACKAGE, 1080, 2400, replay.seq)
    gate = OneRun(state)
    args = options(1, "off")
    args.launch = False
    args.router = Router()
    args.calibrated = profile
    args.identity = profile.identity
    args.snapshot = gate.before
    args.report = lambda **data: gate.event(data)
    with patch("drapo.stream.time", replay):
        completed = await process(replay, replay, first, args, Event())
    assert completed == 1 and gate.path.exists()
    assert replay.clicks == ["stage", "depart", "result"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reference", type=Path, default=Path("../dragon-poker-agent"))
    parser.add_argument("--captures", type=Path, default=Path("private/vmos-e2e"))
    args = parser.parse_args()
    if not __debug__ or os.getenv("DRAPO_COMPONENT"):
        raise SystemExit("Local offline validation requires Python assertions")
    phone = Screens(args.captures.resolve())
    os.chdir(args.reference)
    with tempfile.TemporaryDirectory() as folder:
        state = Path(folder)
        profile = menus(phone, state)
        asyncio.run(results(phone, profile, state))
    print("PASS offline V08 login, area scrolling, restart, STP, single departure and results")


if __name__ == "__main__":
    main()
