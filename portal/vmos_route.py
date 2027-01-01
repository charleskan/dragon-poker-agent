import re

import cv2 as cv

from drapo.linux_ocr import single_line
from drapo.registration import Unrecognized, clean, recognize
from drapo.trial import REFILL_PANEL_ERRORS
from drapo.vision_agent import REFILL_GOAL, REFILL_HEADER_GOAL, REFILL_HEADINGS, SPLIT_RESULTS_GOAL, RecoveryDecision
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import SESSION_CONFLICT, UNSAFE, normalize, protected_game
from .menu_session import MENU_MAX_AGE, RESULTS_GOAL, MenuSession, NavigationIncomplete
from .scan_context import DUNGEON_HINT
from .settlement import (NEUTRAL_NEXT, RETURN_GOAL, RETURN_MENU, alternate_next, alternate_teacher, central_next,
                         next_page_point, result_tap_matches, return_menu_match, split_next, taught_alternate, taught_next,
                         terminal_tap, verified_return)
from .sync import Snapshot
from .transfer_screen import _control_edges, check_refill_panel, completion_panels, inside, rectangles
from .vmos_hud import read_stats
from .vmos_observer import same_menu
from .vmos_panels import fraction, header_image, name_strip, reward_panel, seen


_CREATE = (222, 615, 324, 659)
_SELECT = (310, 661, 410, 705)
_DEPART = (41, 1093, 282, 1135)
_STOP = re.compile(
    r"不足|足り|足ら|回復|補充|復活|再挑戦|再戦|リトライ|消費|有償|[竜龍]石|使用|交換|購入|同意|許可|承認|確認|"
    r"よろし|ますか|ですか|決定|実行|はい|いいえ|入力|ログイン|エラー|refill|revive|retry|buy|pay|agree|confirm|"
    r"insufficient|ok|yes|no|[¥￥$]", re.I)


def _inside(box, x, y):
    left, top, right, bottom = box
    return left <= x < right and top <= y < bottom


def _heading(text):
    return re.sub(r"[【】「」〔〕()\[\]]", "", clean(text))


def _refill_panel(screen, anchor=None, *, allow_empty=False):
    panel, reason = check_refill_panel(screen, anchor)
    if reason and not (allow_empty and reason == "empty"):
        raise NavigationIncomplete(REFILL_PANEL_ERRORS[reason])
    return panel


def _refill_patch(screen, box):
    x, y, w, h = box
    return screen[max(0, y-6):y+h+6, max(0, x-6):x+w+6]


def _refill_red_role(panel):
    (_, y, _, h), _, controls = panel
    if len(controls) == 1:
        _, top, _, bottom = _control_edges(controls[0])
        if bottom <= y+h/2:
            return "header"
        if top >= y+h/2:
            return "button"


def _refill_box(values):
    if (type(values) is tuple and len(values) == 4
            and all(type(n) is int and 0 <= n <= 1000 for n in values)):
        l, t, r, b = (round(n*s) for n, s in zip(values, (.54, 1.2, .54, 1.2)))
        if l < r and t < b:
            return l, t, r, b


def _refill_header_matches(decision, panels, target, px, py):
    def center(box):
        l, t, r, b = box
        return (l+r)/2, (t+b)/2

    heading = _refill_box(decision.heading_box)
    restored = _refill_box(decision.restored_box)
    if not heading or not restored or decision.heading not in REFILL_HEADINGS:
        return False
    for panel in panels:
        if _refill_red_role(panel) != "header":
            return False
        red = _control_edges(panel[2][0])
        if (not _inside(red, *center(heading)) or max(red[3], heading[3]) > min(restored[1], target[1])
                or any(not inside(panel[1], l, t, r-l, b-t) for l, t, r, b in (heading, restored))):
            return False
    if decision.intent == "tap_anywhere":
        return (_inside(restored, px, py) and _inside(restored, *center(target))
                and _inside(target, *center(restored)))
    return target[1] >= restored[3]


def _same_refill_region(before, current):
    a, b = (cv.cvtColor(image, cv.COLOR_BGR2GRAY) for image in (before, current))
    return a.std() >= 4 and b.std() >= 4 and cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] >= .97


def _departure_level(text, level):
    name = clean(level)
    if "★" in name:
        return bool(text == name and re.fullmatch(r"[^★]+?(?:[金銀]★[1-9][0-9]?)+", name))
    parts = re.fullmatch(r"([^【】]+)【([^【】]+級)】", name)
    if not parts:
        return False
    main, grade = parts.groups()
    return bool(re.fullmatch(re.escape(main) + r"[【「〔(\[〈《『]?" + re.escape(grade) + r"[】」〕)\]〉》』]?", text))


def departure_identity(tenant, quest, header):
    from django.utils import timezone
    from .cloud_vision import event_quests
    from .game_memory import game_version

    data = tenant.activities
    if (tenant.provider != "vmos" or type(data) is not dict or data.get("complete") is not True
            or not data.get("build") or data["build"] != game_version(tenant)
            or type(data.get("keys")) is not list or type(data.get("events")) is not dict):
        return "unreadable"
    tiers = list(event_quests(data, vmos=True))
    now = timezone.now()
    if (len(tiers) != len(data["keys"]) or len(tiers) != len(data["events"])
            or quest not in tiers or quest.until and quest.until <= now
            or not _departure_level(clean(quest.difficulty), quest.difficulty)):
        return "unreadable"
    line = single_line(cv.resize(header, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
    if not line or type(line[1]) not in (int, float) or not .5 <= line[1] <= 1:
        return "unreadable"
    text = line[0]
    matches = [q for q in tiers if text == clean(q.difficulty) or _departure_level(text, q.difficulty)]
    if not matches or ("★" in quest.difficulty and "★" not in text):
        return "unreadable"
    if len(matches) != 1:
        return "ambiguous"
    match, = matches
    if not _departure_level(text, match.difficulty) or match.until and match.until <= now:
        return "unreadable"
    return "matched" if match == quest else "mismatch"


def _shortage_tap(screen, action, difficulty, pending):
    x, y = action["x"] // 2, action["y"] // 2
    if _inside(_CREATE, x, y):
        box, label, heading = _CREATE, "部屋作成", (150, 190, difficulty)
    elif _inside(_SELECT, x, y):
        box, label, heading = _SELECT, "選択", (164, 202, "募集条件")
    elif _inside(_DEPART, x, y):
        box, label, heading = _DEPART, "出発する", (108, 142, difficulty)
    else:
        return False
    previous = None
    if pending and pending.action == "tap":
        if len(pending.points) != 2:
            return False
        previous = round(pending.points[0] * .54), round(pending.points[1] * 1.2)
        if _inside(box, *previous) or _inside(_DEPART, *previous):
            return False
    if box == _SELECT and not (previous and _inside(_CREATE, *previous)):
        return False
    if rectangles(screen):
        return False
    view = screen.copy()
    view[:106] = view[1176:] = 0
    if box == _DEPART:
        view[202:285] = 0
    rows = recognize(view)
    full = "".join(clean(row["text"]) for row in rows)
    if not full or protected_game(rows) or SESSION_CONFLICT.search(full) or UNSAFE.search(full) or _STOP.search(full):
        return False
    left, top, right, bottom = box
    button = view[top:bottom, left:right]
    color = ((0, 0, 170), (155, 155, 255)) if box == _DEPART else ((0, 170, 0), (155, 255, 155))
    if cv.countNonZero(cv.inRange(button, *color)) < 40:
        return False
    if box == _SELECT and ("2人以上で冒険" not in full
                           or cv.countNonZero(cv.inRange(view[258:279, 115:137], *color)) < 40):
        return False
    if box == _DEPART and "メンバー募集中" not in full:
        return False
    controls = [row for row in rows if _inside(box, row["x"] + row["w"]/2, row["y"] + row["h"]/2)]
    if len(controls) != 1 or clean(controls[0]["text"]) != label or not .5 <= controls[0]["confidence"] <= 1:
        return False
    start, end, expected = heading
    title = cv.cvtColor(view[start:end, 88:445], cv.COLOR_BGR2GRAY)
    result = single_line(cv.resize(title, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
    return bool(result and .5 <= result[1] <= 1 and _heading(result[0]) == _heading(expected))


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
        self.departure = None
        self.battle_seen = False
        self.loss_return = False
        self.recheck_return = False

    agent_navigation = True

    shared_key = "event_run:shared-v1"
    results_key = RESULTS_GOAL

    @property
    def seek_shortage(self):
        return getattr(self.screen_log, "seek_shortage", None) is True

    def shortage_input_allowed(self, image, action):
        if (not self.seek_shortage or type(action) is not dict or set(action) != {"op", "x", "y"}
                or action["op"] != "tap" or any(type(action[k]) is not int for k in ("x", "y"))):
            return False
        try:
            return _shortage_tap(normalize(image), action, self.quest.difficulty, self.menu_session.pending)
        except (AttributeError, KeyError, TypeError, ValueError, OSError, cv.error):
            return False

    def departure_header(self, image, action, step, seq):
        if (not self.quest.vmos_event or self.seek_shortage or not step or step.action != "tap" or step.detour
                or not step.tap_ack or step.tap_ack[0] != seq or action.get("op") != "tap"
                or type(action.get("x")) is not int or type(action.get("y")) is not int
                or not _inside(_DEPART, action["x"] // 2, action["y"] // 2)):
            return
        edge = step.tap_ack[1]
        target = clean(edge.get("target", ""))
        if target != "出発する" and (target or edge.get("object") != "battle"):
            return
        screen = normalize(image)
        left, top, right, bottom = _DEPART
        button = screen[top:bottom, left:right]
        if cv.countNonZero(cv.inRange(button, (0, 0, 170), (155, 155, 255))) < 40 or self.identity.owns(screen) is not True:
            return
        return cv.cvtColor(screen[108:142, 88:445], cv.COLOR_BGR2GRAY)

    def refill_request(self, initial, frame, deadline):
        session = self.menu_session
        before, screen = normalize(initial), normalize(frame.image)
        if (self.seek_shortage or not self.quest.vmos_event or session.phase is not None or session.frames
                or session.pending or session.completed or self.identity.owns(before) is not True
                or self.identity.owns(screen) is not True):
            raise NavigationIncomplete("未能確認原角色的首次回體完成提示。")
        anchor = _refill_panel(before, allow_empty=True)
        observed = _refill_panel(screen, anchor)
        if anchor is None:
            anchor = observed
            observed = _refill_panel(before, anchor)
        box = anchor[0]
        x, y, w, h = box
        title = screen[108:190, 88:445]
        patch = _refill_patch(screen, box)
        if (not _same_refill_region(before[108:190, 88:445], title)
                or not _same_refill_region(_refill_patch(before, box), patch)
                or not _same_refill_region(before[y:y+h, x:x+w], screen[y:y+h, x:x+w])):
            raise NavigationIncomplete("關卡或回體提示已改變。")
        masked = screen.copy()
        masked.fill(0)
        masked[y:y+h, x:x+w] = screen[y:y+h, x:x+w]
        goal = REFILL_HEADER_GOAL if all(_refill_red_role(p) == "header" for p in (anchor, observed)) else REFILL_GOAL
        session.read(masked, phase="event_run", goal=goal, options={}, seq=frame.number, at=frame.captured,
                     memory=None, rows=(), reader=None, screen_log=self.screen_log, deadline=deadline)
        return session.recovery(), (anchor, title.copy(), patch.copy())

    def refill_tap_rejection(self, image, reference, decision):
        session = self.menu_session
        if (session.phase != "event_run" or session.review_source != "model" or session.memory is not None
                or session.replay is not None or session.learned is not None or len(session.frames) != 1):
            return "dismiss_session"
        if (not isinstance(decision, RecoveryDecision) or decision.choice != "tap"
                or decision.state != "refill_done" or decision.shared is not False):
            return "dismiss_semantics"
        message = decision.intent == "tap_anywhere" and decision.target == "message"
        if not message and (decision.intent != "dismiss_only"
                            or decision.target not in ("OK", "閉じる", "とじる", "クローズ", "CLOSE")):
            return "dismiss_semantics"
        target = _refill_box(decision.target_box)
        if (not target or len(decision.points) != 2
                or any(type(n) is not int or not 0 <= n <= 1000 for n in decision.points)):
            return "dismiss_bounds"
        screen = normalize(image)
        anchor, title, patch = reference
        current, reason = check_refill_panel(screen, anchor)
        if reason:
            return "dismiss_control_changed" if reason == "controls" else "dismiss_panel"
        box, hole, controls = anchor
        if self.identity.owns(screen) is not True:
            return "dismiss_identity"
        if not same_menu(title, screen[108:190, 88:445]):
            return "dismiss_title"
        if not same_menu(patch, _refill_patch(screen, box)):
            return "dismiss_region"
        _, _, w, h = box
        before = session.frames[-1].image
        l, t, r, b = target
        tap = decision.gesture()
        px, py = tap["x"], tap["y"]
        if (not (l < px < r and t < py < b and 8 <= r-l < w and 8 <= b-t < h/2)
                or abs(2*px-l-r) > (r-l)/2 or abs(2*py-t-b) > (b-t)/2
                or message and not 490 < py < 711
                or any(not inside(contour, l, t, r-l, b-t) or not inside(contour, px, py, 1, 1)
                       for contour in (hole, current[1]))):
            return "dismiss_bounds"
        if session.goal == REFILL_HEADER_GOAL:
            if not _refill_header_matches(decision, (anchor, current), target, px, py):
                return "dismiss_header"
        elif controls:
            if any(_refill_red_role(p) != "button" for p in (anchor, current)):
                return "dismiss_header"
            if message:
                return "dismiss_control_message"
            if any(abs(a-px) >= width/2 or abs(c-py) >= height/2
                   for a, c, width, height in (controls[0], current[2][0])):
                return "dismiss_control_point"
        if not _same_refill_region(before[t:b, l:r], screen[t:b, l:r]):
            return "dismiss_target"
        return None

    def refill_closed(self, image, reference):
        screen = normalize(image)
        anchor, title, patch = reference
        current = _refill_patch(screen, anchor[0])
        return (self.identity.owns(screen) is True and not completion_panels(screen, (270, 600, 1, 1))
                and not rectangles(screen) and _same_refill_region(title, screen[108:190, 88:445])
                and not _same_refill_region(patch, current)
                and not _same_refill_region(patch[9:-9, 9:-9], current[9:-9, 9:-9]))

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
            if self.seek_shortage:
                goal = (f"Check the STP shortage prompt only for {quest.jp!r}, difficulty {quest.difficulty!r}. "
                        f"{cost} Low STP is expected. Continue ordinary entry even when the balance is low. "
                        "Only tap the upper 部屋作成 on the exact named preview, 選択 with 2人以上で冒険 already "
                        "selected in 募集条件, or 出発する in the matching party lobby. Wait through loading. "
                        "Call stop immediately without input on a shortage or refill message, any confirmation, "
                        "revival, payment, account conflict, changed target or uncertainty. "
                        "Never refill, spend other resources, agree, invite anyone or switch stage or difficulty.")
            else:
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
                        session.alternate_teacher = alternate_teacher(session, screen)
                        if session.alternate_teacher:
                            if taught_alternate(self.memory, session.alternate_teacher, screen, session.vector):
                                session.alternate_attempted = True
                                session.learned = session.alternate_teacher[1]
                            else:
                                session.goal += " Set state=results_with_retry only if the opposite button clearly says retry."
                    return session.recovery()
                if (session.single_battle and session.split_eligible and self.battle_seen and not self.recheck_return
                        and not session.win_confirmed and not session.pending and not session.stale_result
                        and (split := split_next(self.memory, screen))):
                    from .result_return import safe_split_result
                    if (not self.identity or not self.identity.owns(frame.image)
                            or not safe_split_result(normalize(frame.image), split[1])):
                        raise NavigationIncomplete("未能核對角色和免費返回選項，沒有操作。")
                    if session.learned:
                        session._handoff(frame.image)
                    session.learned = session.replay = None
                    session.alternate_next = split
                    session.goal = SPLIT_RESULTS_GOAL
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
