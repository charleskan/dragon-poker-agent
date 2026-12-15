"""Recognize pre-verified JP resource prompts, never a generic OK button."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import cv2 as cv
import numpy as np

from drapo.device import PACKAGE

# Independently check instructions, OK, file-size row, Cancel, digits and
# heading at their original locations. Do not search the rest of the screen.
BOXES = (
    (134, 467, 270, 77),
    (299, 605, 103, 49),
    (184, 558, 178, 33),
    (127, 607, 111, 48),
    (298, 563, 26, 20),
    (208, 421, 133, 23),
)
SAMPLE = Path("private/web-reference/update-20mb.npz")
DIGEST = "cd42cf806759a5057ed70a5c87d723da75c20f8e46c4604472c5bebe83e22a16"
PACKS = {
    "asset20": (SAMPLE, DIGEST),
    "asset21": (
        Path("private/web-reference/update-21mb.npz"),
        "e9c3e1f28f36a6d94b018887ff6fc9de774b3a06b24c0389497ddc410107d132",
    ),
}
ERROR_SAMPLE = Path("private/web-reference/data-error.npz")
ERROR_DIGEST = "40de3e1cf7089560fa277b895f070a89dd1ca1e479c0aeb43d62ce8f78963b6f"
ERROR_BOXES = ((135, 419, 259, 28), (99, 479, 270, 25), (99, 504, 177, 27), (81, 606, 79, 22))
PROGRESS_SAMPLE = Path("private/web-reference/asset-progress.npz")
PROGRESS_DIGEST = "63cbb8ce7392c1eefdab62a7232edde6454439f80bbaa8e19bc43075c7e23e3f"
PROGRESS_BOXES = ((147, 880, 251, 41), (114, 955, 303, 47), (112, 310, 314, 65))


@lru_cache(maxsize=4)
def reference(sample, digest, boxes):
    if not sample.is_file() or sha256(sample.read_bytes()).hexdigest() != digest:
        return ()
    with np.load(sample, allow_pickle=False) as rows:
        return tuple(rows[str(i)] for i in range(len(boxes)))


def resource_prompt(frame):
    if (
        frame.package != PACKAGE
        or (frame.width, frame.height) != (1080, 2400)
        or frame.image.shape != (1200, 540, 3)
    ):
        return None
    im = frame.image
    ok = im[630:650, 303:398].astype("int16")
    cancel = im[630:650, 131:231].astype("int16")
    if ((ok[:, :, 2] - ok[:, :, 0]) > 60).mean() < 0.2 or (
        (cancel[:, :, 0] - cancel[:, :, 2]) > 60
    ).mean() < 0.2:
        return None
    seen = False
    for name, (sample, digest) in PACKS.items():
        patches = reference(sample, digest, BOXES)
        if not patches:
            continue
        offset = match(im, BOXES, patches)
        if offset:
            dx, dy = offset
            return (name, {"op": "tap", "x": 700 + 2 * dx, "y": 1259 + 2 * dy})
        # A new or illegible file size is useful as a reason to stop. It must
        # never produce a tap even with the download option selected.
        keep = (0, 1, 3, 5)
        if match(im, [BOXES[i] for i in keep], [patches[i] for i in keep]):
            seen = True
    if seen:
        return ("unknown_size", None)


def download_error(frame):
    if (
        frame.package != PACKAGE
        or (frame.width, frame.height) != (1080, 2400)
        or frame.image.shape != (1200, 540, 3)
    ):
        return False
    return bool(match(frame.image, ERROR_BOXES, reference(ERROR_SAMPLE, ERROR_DIGEST, ERROR_BOXES)))


def download_progress(frame):
    """An approximate percentage for the timeout policy. Never an input cue."""
    if (
        frame.package != PACKAGE
        or (frame.width, frame.height) != (1080, 2400)
        or frame.image.shape != (1200, 540, 3)
    ):
        return None
    im = frame.image
    patches = reference(PROGRESS_SAMPLE, PROGRESS_DIGEST, PROGRESS_BOXES)
    if not patches:
        return None
    gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
    hits = sum(
        cv.minMaxLoc(
            cv.matchTemplate(gray[y - 3 : y + h + 3, x - 3 : x + w + 3], patch, cv.TM_CCOEFF_NORMED)
        )[1]
        > 0.85
        for (x, y, w, h), patch in zip(PROGRESS_BOXES, patches)
    )
    if hits < 2:
        return None
    b, g, r = im[1074:1082, 96:445].mean(axis=0).T
    pink = (r > 95) & (b > 75) & (g < r * 0.64)
    if pink.sum() < 8:
        return None
    bright = (b > 211) & (r > 210) & (g > 205)
    end = np.flatnonzero(pink)[-1] + 1
    if pink[:end].mean() < 0.84:
        return None
    sparkle = np.flatnonzero(bright & (np.arange(len(b)) >= end - 2))
    if len(sparkle) and sparkle[0] < end + 10:
        end += min(17, len(sparkle) // 2)
    return min(99, round(100 * end / len(b)))


def match(im, boxes, templates):
    gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
    offset = None
    for (x, y, w, h), target in zip(boxes, templates):
        if offset is None:
            roi = gray[y - 2 : y + h + 2, x - 2 : x + w + 2]
            _, peak, _, (u, v) = cv.minMaxLoc(cv.matchTemplate(roi, target, cv.TM_CCOEFF_NORMED))
            offset = (u - 2, v - 2)
        dx, dy = offset
        patch = gray[y + dy : y + h + dy, x + dx : x + w + dx]
        if (
            cv.absdiff(patch, target).mean() > 16
            or cv.matchTemplate(patch, target, cv.TM_CCOEFF_NORMED)[0, 0] < 0.94
        ):
            return None
    return offset
