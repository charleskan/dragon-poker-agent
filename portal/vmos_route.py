"""V08-specific recognition with the existing guarded stream and skill policy."""

import cv2 as cv

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import normalize
from .menu_session import MENU_MAX_AGE, MenuSession, NavigationIncomplete
from .sync import Snapshot
from .vmos_hud import read_stats
from .vmos_panels import fraction, grass_rewards, header_image, name_strip, seen


class V08Identity(Identity):
    def owns(self, image):
        return self.matches(cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY))

    @classmethod
    def capture(cls, image):
        tag = cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY)
        if (tag > 160).sum() < 45:
            raise Unrecognized("沒有看清楚 VMOS 上的角色名稱。")
        try:
            return cls(cv.imencode(".png", tag)[1].tobytes())
        except ValueError:
            raise Unrecognized("角色標籤不清楚，沒有綁定。") from None


def readings(image):
    # Keep the V08 digits independent of OCR for the other optional fields.
    result = read_stats(image)
    if "stp" not in result:
        balance = fraction(image)
        if balance:
            result.update(stp=balance[0], capacity=balance[1])
    try:
        return header(header_image(image), True, hud=result)
    except Unrecognized:
        return result


class V08Snapshot(Snapshot):
    def merge(self, profile):
        if self.home:
            # Snapshot only stores an owned lobby on a confirmed dungeon or Special step.
            image, at = self.home
            profile = record(profile, readings(image), "device", at)
        if self.latest and (not self.home or self.latest[0] is not self.home[0]):
            image, at, name = self.latest
            value = fraction(image)
            if value:
                profile = record(profile, dict(stp=value[0], capacity=value[1]), "device", at)
            if name == "depart" and "stp" in profile:
                profile["stp"]["beforeBattle"] = True
        return profile


class V08Route(CloudRoute):
    """Agent navigation shares the same video stream as combat."""

    screen_log = None
    loadout = None

    def reset(self):
        super().reset()
        self.menu_session = MenuSession()

    agent_navigation = True

    def request(self, frame, returning, deadline):
        """One goal covers both normal and event dungeons, including the departure popup."""
        quest = self.quest
        groups = self.loadout or {}
        if returning:
            goal = ("Leave the completed battle results and return to a dungeon menu or the lobby. "
                    "Do not start another battle. Call finish once back in a menu.")
            phase, key = "results", "results"
        else:
            deck, sp = groups.get("deckGroup"), groups.get("spGroup")
            goal = (f"Enter one battle in {quest.jp!r}, difficulty {quest.difficulty!r}. "
                    f"Budget at most {quest.stp} STP. Main deck group {deck or 'unchanged'}, "
                    f"SP equipment group {sp or 'unchanged'}. Set requested groups on departure. "
                    "Navigate from the current screen. Use tap for the level and for departure. "
                    "Wait during loading. Stop if unavailable or over budget. "
                    "Finish only when the battle is visible. Combat is automatic.")
            phase = "event_run"
            key = f"loadout:{deck}:{sp}" if deck or sp else "event_run"
        # Exclude legacy gestures rewarded solely for a pixel change.
        key += ":goal-v2"
        session = self.menu_session
        step = session.read(normalize(frame.image), goal=goal, phase=phase, memory_key=key, options={},
                            seq=frame.number, at=frame.captured, rows=[], reader=None,
                            memory=self.memory, screen_log=self.screen_log, deadline=deadline)
        if step.choice != "wait":
            return session.recovery()

    def read_outcome(self, frame):
        # A rewards screen can outlast the transient CLEAR banner.
        if self.reward_clear(frame):
            return "rewards"
        return super().read_outcome(frame)

    def outcome(self, frame):
        if frame.package == PACKAGE and seen(normalize(frame.image), "clear"):
            return "clear"
        return super().outcome(frame)

    def reward_clear(self, frame):
        return bool(self.quest.key == "grass" and frame.package == PACKAGE
                    and grass_rewards(normalize(frame.image)))
