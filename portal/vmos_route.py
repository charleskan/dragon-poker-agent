"""V08-specific recognition with the existing guarded stream and skill policy."""

import cv2 as cv

from drapo.registration import Unrecognized
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import normalize
from .menu_session import MENU_MAX_AGE, RESULTS_GOAL, MenuSession, NavigationIncomplete
from .settlement import RETURN_GOAL, terminal_tap, verified_return
from .sync import Snapshot
from .vmos_hud import read_stats
from .vmos_panels import fraction, header_image, name_strip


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
        self.battle_seen = False

    agent_navigation = True

    shared_key = "event_run:shared-v1"
    results_key = RESULTS_GOAL

    @staticmethod
    def loadout_key(groups):
        return f"loadout:{groups.get('deckGroup')}:{groups.get('spGroup')}:goal-v2"

    @classmethod
    def goals(cls, groups):
        return ("login", cls.loadout_key(groups), cls.shared_key, cls.results_key, RETURN_GOAL)

    def checkpoint(self, stop):
        if self.screen_log is None:
            return True
        from django.db import close_old_connections
        try:
            return self.memory.checkpoint(self.screen_log.job_id, self.screen_log.execution, stop)
        finally:
            close_old_connections()

    def request(self, frame, in_battle, deadline):
        """One goal covers both normal and event dungeons, including the departure popup."""
        quest = self.quest
        groups = self.loadout or {}
        if in_battle:
            goal = ("Determine whether this battle is still playing, won or lost from the screenshots. "
                    "Wait during combat, animations, loading or uncertainty. The combat engine plays cards. "
                    "On defeat or a conflicting login, stop. Never revive, spend, replay or start another battle. "
                    "On victory, including earned rewards even without a CLEAR banner, advance through results. "
                    "Call victory only after this battle is won and you are back at the lobby or dungeon menu.")
            phase, key = "results", self.results_key
        else:
            deck, sp = groups.get("deckGroup"), groups.get("spGroup")
            cost = ("Check STP in the game." if quest.stp is None else f"Budget at most {quest.stp} STP.")
            goal = (f"Enter one battle in {quest.jp!r}, difficulty {quest.difficulty!r}. "
                    f"{cost} Main deck group {deck or 'unchanged'}, "
                    f"SP equipment group {sp or 'unchanged'}. Set requested groups on departure. "
                    "Mark gestures shared when they apply to all players regardless of deck and SP. "
                    "Wait during loading. Stop if locked, closed, over budget or short of STP. "
                    "Never refill STP, spend stones or substitute another stage. "
                    "Finish only when the battle is visible. Combat is automatic.")
            phase = "event_run"
            key = self.loadout_key(groups)
        session = self.menu_session
        step = session.read(normalize(frame.image), goal=goal, phase=phase, memory_key=key, options={},
                            shared_key=None if in_battle else self.shared_key,
                            seq=frame.number, at=frame.captured, rows=[], reader=None,
                            memory=self.memory, screen_log=self.screen_log, deadline=deadline)
        if step.choice != "wait":
            if in_battle and self.battle_seen and verified_return(session):
                from drapo.vision_agent import RecoveryDecision
                session.learned = RecoveryDecision("victory", None, None, None)
            elif in_battle and self.battle_seen:
                terminal_tap(session)
            return session.recovery()
