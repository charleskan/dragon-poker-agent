"""Typed OpenRouter decisions and passive, chronologically ordered observations."""

import base64
from dataclasses import dataclass
import math
import re
from time import monotonic

import cv2 as cv
import numpy as np
import requests

from .provider_errors import response_error


API = "https://openrouter.ai/api/v1/decisions"
MODEL = "typesafe/jev-1.16"


class JevError(RuntimeError):
    """Safe to report without exposing a frame, request credentials or response text."""
    reason = "invalid"
    diagnostics = None


class JevUnavailable(JevError):
    reason = "unavailable"


class JevTimeout(JevError):
    """The request timed out before a classification was available."""
    reason = "model_timeout"


@dataclass(frozen=True)
class Box:
    left: float
    top: float
    right: float
    bottom: float
    confidence: float | None


@dataclass(frozen=True)
class Decision:
    choice: str
    confidence: float | None
    valid: float | None
    box: Box | None
    elapsed_ms: int = 0
    input_tokens: int = 0
    cost: float | None = None
    probability: float | None = 1.0


def _image_url(image):
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.ndim != 3 or image.shape[2] != 3 or not image.size):
        raise JevError("Expected a BGR game frame")
    # Jev accepts 280..1568 pixels per side. No crop or padding, so the box
    # fractions still refer to the entire original screen.
    height, width = image.shape[:2]
    scale = min(1568 / max(width, height), max(1, 280 / min(width, height)))
    if scale != 1:
        size = round(width * scale), round(height * scale)
        if min(size) < 280:
            raise JevError("Unsupported game frame aspect ratio")
        image = cv.resize(image, size, interpolation=cv.INTER_AREA if scale < 1 else cv.INTER_LINEAR)
    ok, data = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 95])
    if not ok:
        raise JevError("Could not encode game frame")
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def _unit(number):
    if type(number) not in (int, float) or not 0 <= number <= 1:
        raise ValueError
    return float(number)


def _parse(payload, criteria, targets, elapsed_ms, *, passive=False):
    # OpenRouter may echo its dated canonical slug for a pinned model.
    if not re.fullmatch(re.escape(MODEL) + r"(?:-[0-9]{8})?", payload["model"]):
        raise JevError("Unexpected Jev model")
    answers = payload["answers"]
    if passive and (set(answers) != {"choice"} or payload.get("error")):
        raise ValueError
    choice = answers["choice"]
    if choice["type"] != "choice":
        raise ValueError
    winner = choice["choice"]
    probs = {key: _unit(value) for key, value in choice["probabilities"].items()}
    # Jev reports rounded probabilities separately from distribution confidence.
    # A tie cannot authorize an action, even if the reported confidence is high.
    if (winner not in criteria or probs.keys() != criteria.keys()
            or any(score >= probs[winner] for key, score in probs.items() if key != winner)
            or abs(sum(probs.values()) - 1) > .005 * len(probs) + 1e-9):
        raise ValueError
    # The parallel questions do not condition on each other's answers. A real
    # "between turns" observation must never validate a hallucinated card box.
    valid, box = 0., None
    if not passive and winner not in ("wait", "stop"):
        gate = answers["valid_" + winner]
        if gate["type"] != "noul":
            raise ValueError
        valid = _unit(gate["noul"])
    if winner in targets:
        target = answers["target_" + winner]
        if target["type"] != "box":
            raise ValueError
        edges = target["box"]
        box = Box(_unit(edges["left"]), _unit(edges["top"]), _unit(edges["right"]),
                  _unit(edges["bottom"]), _unit(target["confidence"]))
        if box.left >= box.right or box.top >= box.bottom:
            raise ValueError
    usage = payload["usage"]
    tokens, cost = usage["input_tokens"], usage.get("cost")
    if type(tokens) is not int or tokens < 0:
        raise ValueError
    # Cost may be omitted. Keep it unknown instead of reporting free usage.
    if "cost" in usage and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
        raise ValueError
    # A box is returned even for absent targets. The engine must gate on valid.
    return Decision(winner, _unit(choice["confidence"]), valid, box, elapsed_ms, tokens, cost, probs[winner])


def _http_error(response):
    if response.status_code in (408, 504, 524):
        return JevTimeout("Jev request timed out")
    if response.status_code == 403:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, TypeError, KeyError, RecursionError):
            message = None
        if message == "This model is not available in your region.":
            return JevUnavailable("OpenRouter 暫不支援在目前地區使用 Jev（HTTP 403）。")
    return JevUnavailable(f"Jev HTTP {response.status_code}")


class JevClient:
    """Per-run HTTPS session. The caller owns cancellation and action policy."""

    def __init__(self, api_key: str, timeout=4.0):
        if (not isinstance(api_key, str) or not api_key or not api_key.isascii()
                or not api_key.isprintable() or " " in api_key):
            raise JevUnavailable("Missing or invalid OpenRouter API key")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise JevError("Invalid Jev timeout")
        self.timeout = timeout
        self.request_attempted = False
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.headers["Authorization"] = "Bearer " + api_key

    def close(self):
        self._session.close()
        self._session.headers.pop("Authorization", None)

    def decide(self, image: np.ndarray, *, instructions: str, criteria: dict[str, str],
               valid: dict[str, str], target: dict[str, str], previous: np.ndarray | None = None) -> Decision:
        return self._request(image, instructions, criteria, valid, target, previous=previous)

    def observe(self, current: np.ndarray, *, previous: np.ndarray | None = None,
                instructions: str, criteria: dict[str, str]) -> Decision:
        """One choice only. Unlike decide(), this cannot request gesture evidence."""
        return self._request(current, instructions, criteria, {}, {}, passive=True, previous=previous)

    def _request(self, image, instructions, criteria, valid, target, *, passive=False, previous=None):
        self.request_attempted = False
        if "Authorization" not in self._session.headers:
            raise JevError("Jev client is closed")
        if (not isinstance(criteria, dict) or len(criteria) < 2
                or not isinstance(valid, dict) or not isinstance(target, dict)
                or valid.keys() != (set() if passive else criteria.keys() - {"wait", "stop"})
                or not target.keys() <= valid.keys()
                or not all(isinstance(value, str) and value.strip() for value in
                           (instructions, *valid.values(), *target.values(), *criteria, *criteria.values()))):
            raise JevError("Invalid Jev questions")
        start = monotonic()
        try:
            state = []
            if previous is not None:
                state.extend(["Previous Dragon Poker screenshot",
                              {"type": "image_url", "image_url": {"url": _image_url(previous)}}])
            state.extend(["Current Dragon Poker screenshot",
                          {"type": "image_url", "image_url": {"url": _image_url(image)}}])
            body = {
                "model": MODEL,
                "state": state,
                "questions": {
                    "choice": {"type": "choice", "instructions": instructions, "criteria": criteria},
                    **{"valid_" + k: {"type": "noul", "instructions": v} for k, v in valid.items()},
                    **{"target_" + k: {"type": "box", "instructions": v} for k, v in target.items()},
                },
            }
            self.request_attempted = True
            response = self._session.post(API, json=body, timeout=self.timeout, allow_redirects=False)
            if response.status_code != 200:
                failure = _http_error(response)
                failure.diagnostics = response_error(response)
                raise failure
            payload = response.json()
            return _parse(payload, criteria, target, round((monotonic() - start) * 1000), passive=passive)
        except cv.error:
            raise JevError("Could not encode game frame") from None
        except requests.Timeout:
            raise JevTimeout("Jev request timed out") from None
        except requests.exceptions.JSONDecodeError:
            raise JevError("Invalid Jev JSON") from None
        except requests.RequestException:
            raise JevUnavailable("Jev request failed") from None
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
            raise JevError("Invalid Jev decision") from None
