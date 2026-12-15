"""Offline comparison benchmark, unused by the game runtime.

The model cannot request an action or supply any coordinates. An observation is
collected by vision; a handler still must check identity, context and fresh pixels.
"""

from dataclasses import dataclass
from math import isfinite
from time import monotonic
from threading import Lock
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
import json

MODEL = "d1-omni:600m"
CATEGORIES = {
    "login": "Sign-in, network retry or daily login notice",
    "lobby": "Player home with account stats and game modes",
    "events": "Choose a dungeon, activity, level or departure",
    "inventory": "Equipment deck, character loadout or SP setup",
    "battle": "Combat turn with playable poker hand and timer",
    "results": "Battle complete, rewards, teammates or defeat",
    "loading": "Transfer of game assets or loading indicator",
    "recovery": "Blocked, unrecognized or unexpected dialog",
}

# Phrases describe what was observed. Never include raw OCR, screenshots,
# names, filesystem paths, device information, credentials or game codes.
OBSERVATIONS = {
    "login": {
        "start": "Game title. Tap Screen to sign in.",
        "startup_retry": "Login failed. Retry the network connection.",
        "startup_timeout": "Login connection timed out. Retry dialog.",
        "daily_bonus": "Daily login reward calendar, tap screen.",
        "collab_bonus": "Daily login bonus popup after sign in.",
        "clear_notice": "Dismissible sign-in notice before playing.",
    },
    "lobby": {
        "home": "Player homepage. Health, stamina, gold and game mode buttons.",
        "special": "Player homepage. Health, stamina, gold and game mode buttons.",
        "dungeon": "Player homepage. Health, stamina, gold and game mode buttons.",
    },
    "events": {
        "event_list": "Special dungeon event list with time-limited banners.",
        "collab": "Event details and Enter Dungeon button.",
        "difficulty": "Event dungeon menu with difficulty tiers, stamina cost and level list.",
        "depart": "Selected event dungeon. Level selection confirmed with stamina fee and OK to enter.",
        "grassland": "Selected event dungeon. Level selection confirmed with stamina fee and OK to enter.",
        "everyone": "Event dungeon menu. Dungeon party selection.",
        "area": "Choose dungeon region on map.",
        "stage": "Event dungeon menu. Stage selection, stamina fee.",
    },
    "inventory": {
        "cards": "Character equipment menu, edit deck and skills.",
        "deck": "Equipped main deck, card slots and equipment stats.",
        "sp": "Equipped SP skill slots in character loadout.",
    },
    "battle": {"hand": "Combat turn. Playable poker hand, drag cue and turn countdown."},
    "results": {
        "results": "Battle complete. Victory rewards panel.",
        "teammates": "Battle complete. Teammate results and Next button.",
        "level_energy": "Battle complete. Level-up reward screen.",
        "defeat": "Battle lost. Defeat and revival notice.",
        "clear": "Battle victory results screen.",
    },
    "loading": {
        "asset20": "Game asset download confirmation.",
        "asset21": "Game asset download confirmation.",
        "progress": "Game files downloading. Loading progress bar.",
    },
    "recovery": {
        "download_error": "Blocked. Failed to download game data. Error dialog.",
        "unknown_size": "Blocked. Unexpected file size in an update dialog.",
        "unknown": "Unknown dialog, no verified controls.",
    },
}
SIGNALS = {
    code: (group, description)
    for group, items in OBSERVATIONS.items()
    for code, description in items.items()
}
RECOVERY = {
    "rescan": "Transient overlay or changing screen. Observe again.",
    "wait": "Loading animation, downloading files or progress bar.",
    "stop": "Unrecognized, persistent, payment, account or blocked.",
}
RECOVERY_FACTS = {
    "moving": "Transient changing screen, overlay is fading away.",
    "idle": "Unrecognized dialog is unchanged. No verified controls are visible.",
    "loading": "Loading animation, downloading files with a moving progress bar.",
    "protected": "Unexpected login or purchase confirmation. No verified controls.",
}


@dataclass(frozen=True)
class Decision:
    handler: str
    confidence: float
    origin: str
    elapsed_ms: float = 0.0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def parse(payload, labels):
    item = payload["answers"]["route"]
    winner = item["choice"]
    conf = item["confidence"]
    probs = item["probabilities"]
    if (
        item.get("type") != "choice"
        or winner not in labels
        or set(probs) != set(labels)
        or any(
            type(v) not in (int, float) or not isfinite(v) or not 0 <= v <= 1
            for v in [conf, *probs.values()]
        )
        or abs(sum(probs.values()) - 1) > 0.015
        or probs[winner] != max(probs.values())
    ):
        raise ValueError("Invalid decision")
    other = max(p for k, p in probs.items() if k != winner)
    if conf < 0.60 or probs[winner] < 0.75 or probs[winner] - other < 0.33:
        return "uncertain", conf
    return winner, conf


class Engine:
    """One isolated local endpoint, explicitly owned by the web process."""

    def __init__(self, port):
        self.endpoint = f"http://127.0.0.1:{int(port)}/v1/systemone"
        self.client = build_opener(ProxyHandler({}), NoRedirect())
        self.cache = {}
        self.lock = Lock()
        self.backoff = 0
        self.calls = 0
        self.misses = 0

    def ask(self, text, *, recovery=False, timeout=1.6):
        labels = RECOVERY if recovery else CATEGORIES
        task = (
            "Classify this blocked mobile screen for recovery."
            if recovery
            else "Select the handler for the current mobile game screen. Classify the visible UI only."
        )
        body = {
            "model": MODEL,
            "state": text,
            "questions": {"route": {"type": "choice", "instructions": task, "criteria": labels}},
        }
        req = Request(
            self.endpoint, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
        )
        start = monotonic()
        with self.client.open(req, timeout=timeout) as response:
            choice, confidence = parse(json.loads(response.read(16384)), labels)
        return Decision(choice, confidence, "systemone", round((monotonic() - start) * 1000, 2))

    def observe(self, cue, facts):
        """Reclassify a stable menu transition with actual timing. Never cache per-user input."""
        if monotonic() < self.backoff or not self.lock.acquire(timeout=0.4):
            return None
        try:
            count = int(facts["frames"])
            span = int(facts["span"])
            movement = "moving" if facts["motion"] == "moving" else "stable"
            text = (
                SIGNALS[cue][1]
                + f" Multiple frames agree. {count} observations, {span} ms apart. Image {movement}."
            )
            self.calls += 1
            return self.ask(text, timeout=2.5)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            self.backoff = monotonic() + 12
            self.misses += 1
            return None
        finally:
            self.lock.release()

    def decide(self, cue, *, quick=False, warm=False, pattern=None):
        text = SIGNALS[cue][1]
        if pattern:
            text += {"repeat": " Multiple frames agree.", "change": " Visible during a transition."}[
                pattern
            ]
        if text in self.cache:
            d = self.cache[text]
            return Decision(d.handler, d.confidence, "systemone-cache")
        if quick or monotonic() < self.backoff or not self.lock.acquire(timeout=8 if warm else 0.5):
            return None
        try:
            if text not in self.cache:
                d = self.ask(text, timeout=12 if warm else 1.4)
                self.calls += 1
                self.cache[text] = d
            return self.cache[text]
        except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            self.backoff = monotonic() + 12
            self.misses += 1
            return None
        finally:
            self.lock.release()

    def warm(self):
        # Charge cold loading to local startup, before any paid phone lease.
        for cue in ("hand", *SIGNALS):
            for pattern in ("change", "repeat"):
                if self.decide(cue, pattern=pattern, warm=True) is None:
                    return False
        return True

    def recover(self, signal):
        if signal not in RECOVERY_FACTS or monotonic() < self.backoff:
            return "stop"
        try:
            d = self.ask(RECOVERY_FACTS[signal], recovery=True, timeout=1.2)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            return "stop"
        return d.handler if d.handler in RECOVERY else "stop"


engine = None
