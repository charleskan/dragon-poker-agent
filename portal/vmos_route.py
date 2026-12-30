import cv2 as cv

from drapo.registration import Unrecognized
from drapo.vision_agent import RecoveryDecision
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import normalize
from .menu_session import MENU_MAX_AGE, RESULTS_GOAL, MenuSession, NavigationIncomplete
from .scan_context import DUNGEON_HINT
from .settlement import (NEUTRAL_NEXT, RETURN_GOAL, RETURN_MENU, alternate_next, central_next, next_page_point,
                         result_tap_matches, return_menu_match, taught_next, terminal_tap, verified_return)
from .sync import Snapshot
from .vmos_hud import read_stats
from .vmos_panels import fraction, header_image, name_strip, reward_panel, seen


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

    screen_log = None
    loadout = None

    def reset(self):
        super().reset()
        self.menu_session = MenuSession()
        self.battle_seen = False
        self.loss_return = False
        self.recheck_return = False

    agent_navigation = True

    shared_key = "event_run:shared-v1"
    results_key = RESULTS_GOAL

    @staticmethod
    def loadout_key(groups):
        return f"loadout:{groups.get('deckGroup')}:{groups.get('spGroup')}:goal-v2"

    @classmethod
    def goals(cls, groups):
        return ("login", cls.loadout_key(groups), cls.shared_key, cls.results_key, RETURN_GOAL, RETURN_MENU, NEUTRAL_NEXT)

    def checkpoint(self, stop):
        if self.screen_log is None:
            return True
        from django.db import close_old_connections
        try:
            return self.memory.checkpoint(self.screen_log.job_id, self.screen_log.execution, stop)
        finally:
            close_old_connections()

    def request(self, frame, in_battle, deadline):
        quest = self.quest
        groups = self.loadout or {}
        session = self.menu_session
        if session.neutral_return:
            goal = ("The result is unknown. The free next button was already tapped. Never tap again. "
                    "Wait for transitions, stop on ambiguity and finish only at a usable lobby or dungeon menu.")
            phase, key = "loss_return", "loss_return"
        elif self.loss_return:
            goal = ("Final defeat was confirmed. Wait through GAME OVER and all transitions. "
                    "Only on ordinary results, tap the visible free next or return button. "
                    "Give its exact label as target and its tight target_box. "
                    "Never revive, spend, retry, start a battle, change accounts or resolve a login conflict. "
                    "Stop on any such prompt or ambiguity. Finish only at a usable lobby or dungeon menu.")
            phase, key = "loss_return", "loss_return"
        elif in_battle:
            goal = ("Determine whether this battle is still playing, won or lost from the screenshots. "
                    "Wait during combat, animations, loading or uncertainty. The combat engine plays cards. "
                    "Call defeat without input on explicit final GAME OVER. Stop on revival or a conflicting login. "
                    "Never revive, spend, replay or start another battle. "
                    "Rewards and positive gains never prove victory. Without confirmed victory, only tap the single "
                    "free 次へ on ordinary results, giving its exact target label and tight target_box. "
                    "Stop on retry options, multiple buttons or ambiguity. "
                    "Call victory only after this battle is won and you are back at the lobby or dungeon menu.")
            phase, key = "results", self.results_key
        else:
            deck, sp = groups.get("deckGroup"), groups.get("spGroup")
            cost = ("Check STP in the game." if quest.stp is None else f"Budget at most {quest.stp} STP.")
            hint = DUNGEON_HINT if quest.event and self.menu_session.opening else ""
            goal = (f"Enter one battle in {quest.jp!r}, difficulty {quest.difficulty!r}. "
                    f"{hint}{cost} Main deck group {deck or 'unchanged'}, "
                    f"SP equipment group {sp or 'unchanged'}. Set requested groups on departure. "
                    "Mark gestures shared when they apply to all players regardless of deck and SP. "
                    "Wait during loading. Stop if locked, closed, over budget or short of STP. "
                    "Never refill STP, spend stones or substitute another stage. "
                    "If old results are already open, advance only free results to the menu first. "
                    "Old results never count as entering this battle. Stop on revival or conflicting login. "
                    "Finish only when the battle is visible. Combat is automatic.")
            phase = "event_run"
            key = self.loadout_key(groups)
        returning = phase == "loss_return" or phase == "results" and self.battle_seen and session.win_confirmed
        if returning and session.pending and self.screen_log is not None:
            self.screen_log.known()
        reuse_next = (session.neutral_return and session.neutral_epoch is not None and not self.recheck_return
                      and self.identity and self.identity.owns(frame.image) and next_page_point(session, frame.image, self.memory))
        step = session.read(normalize(frame.image), goal=goal, phase=phase, memory_key=key, options={},
                            shared_key=self.shared_key if phase == "event_run" else None,
                            seq=frame.number, at=frame.captured, rows=[], reader=None,
                            memory=None if phase == "loss_return" else self.memory,
                            screen_log=None if reuse_next else self.screen_log, deadline=deadline)
        if session.neutral_return and session.neutral_epoch is not None:
            session.log = self.screen_log
            if step.choice != "wait" and reuse_next:
                session.learned = RecoveryDecision("tap", None, None, None, points=reuse_next, target="次へ")
                return session.recovery()
            session.neutral_epoch = None
        if step.choice != "wait":
            if phase == "results":
                session.hint = ""
                screen = session.frames[-1].image
                if self.battle_seen and not session.win_confirmed and reward_panel(screen) and not seen(screen, "results"):
                    if session.learned:
                        session._handoff(frame.image)
                    session.learned = session.replay = None
                    session.alternate_next = ()
                    if not session.pending and self.identity and self.identity.owns(frame.image):
                        session.alternate_next = alternate_next(self.memory, screen) or ()
                    if session.alternate_next:
                        session.goal = ("Outcome unknown. Only on a rewards page with a separate retry button, "
                                        "tap the unique free 次へ using its exact target and tight target_box. "
                                        "Never tap retry, revive, spend or select anything else. "
                                        "Do not report a win or defeat. Stop on ambiguity.")
                    return session.recovery()
                if session.win_confirmed:
                    session.goal += " Victory evidence already confirmed this round. Verify return to a usable menu."
            if self.recheck_return:
                if session.learned:
                    session._handoff(frame.image)
                session.learned = session.replay = None
                return session.recovery()
            if returning and (match := return_menu_match(self.memory, session)):
                if session.learned:
                    session._handoff(frame.image)
                session.replay = match
                session.learned = RecoveryDecision("finish" if phase == "loss_return" else "victory", None, None, None)
                return session.recovery()
            if phase == "results":
                if self.battle_seen and verified_return(session):
                    session.replay = None
                    session.learned = RecoveryDecision("victory", None, None, None)
                    return session.recovery()
                if self.battle_seen:
                    terminal_tap(session)
                if session.learned:
                    tap = session.learned
                    if (not self.battle_seen or session.stale_result or tap.choice != "tap" or not result_tap_matches(
                            session, cv.cvtColor(session.frames[-1].image, cv.COLOR_BGR2GRAY), tap.points)):
                        session.learned = session.replay = None
                        session._handoff(frame.image)
                if (session.single_battle and self.battle_seen and not session.win_confirmed and not session.learned
                        and not session.pending and not session.stale_result and not session.central_attempted
                        and self.memory.signature and self.identity and self.identity.owns(frame.image)):
                    session.central_next = central_next(self.memory, screen)
                    if session.central_next and taught_next(self.memory, session.central_next[0]):
                        session.central_attempted = True
                        session.learned = session.central_next[1]
            return session.recovery()
