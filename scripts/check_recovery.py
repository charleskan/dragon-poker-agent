"""Test a synthetic maintenance notice locally. --codex uses one real CLI call."""

import argparse
from time import monotonic
from unittest.mock import patch

import cv2 as cv
import numpy as np

from drapo.semantic import Router
from portal import recovery


def sample():
    image = np.zeros((1200, 540, 3), dtype=np.uint8)
    for top, line in (
        (80, "Top strip"),
        (460, "Scheduled maintenance"),
        (510, "Please try again later"),
        (1100, "Bottom strip"),
    ):
        cv.putText(image, line, (65, top), cv.FONT_HERSHEY_SIMPLEX, 0.95, (255, 255, 255), 2, cv.LINE_AA)
    return image


def check(live):
    start = monotonic()
    screen = sample()
    reports = []

    def advise(image):
        return recovery.diagnose(image, lambda: False, reports.append)

    router = Router(advisor=advise)
    for _ in range(2):
        assert router.recover(screen, verify=lambda: True) == "rescan"
    assert not reports
    if live:
        result = router.recover(screen, verify=lambda: True)
    else:
        with (
            patch.object(recovery, "executable", return_value="mock"),
            patch.object(recovery, "_ask", return_value="maintenance") as ask,
        ):
            result = router.recover(screen, verify=lambda: True)
            pixels = cv.imdecode(np.frombuffer(ask.call_args.args[1], np.uint8), cv.IMREAD_GRAYSCALE)
            assert pixels.shape == (780, 480)
            assert not pixels[:210].any() and not pixels[340:].any() and pixels[210:340].any()
    assert result == "stop" and router.advisor is None
    print("Codex CLI" if live else "Mock", reports, round(monotonic() - start, 2), "s")
    assert reports == ["checking", "maintenance"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true", help="Send the synthetic notice via Codex CLI")
    check(parser.parse_args().codex)
