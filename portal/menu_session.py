from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
import os
import time

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.jev_screen import _gesture
from drapo.registration import Unrecognized, clean, recognize
from drapo.vision_agent import SPLIT_RESULTS_GOAL, RecoveryDecision
from .jev_menu import frame_evidence, menu_image, read_menu
from .vmos_observer import same_menu

MENU_MAX_AGE = 20
RESULTS_GOAL = "results:goal-v2"
WAIT = Decision("wait", 1, 0, None)
_VIEW = Frame(None, PACKAGE, 540, 1200)


def navigation_enabled():
    return os.getenv("DRAPO_MENU_NAVIGATION") != "off"


class NavigationIncomplete(Unrecognized):
    pass


@dataclass(frozen=True)
class Observation:
    image: np.ndarray
    seq: int
    at: float
    first_at: float
    duplicates: int = 0


@dataclass
class PassiveWait:
    goal: str
    vector: bytes
    at: float
    replay: tuple | None = None
    elapsed_ms: int = 0


@dataclass(frozen=True)
class Step:
    source: str
    action: str
    vector: bytes | None = None
    expires_at: datetime | None = None
    landmark: str | None = None
    points: tuple = ()
    replay: tuple | None = None
    screen: bytes | None = None
    edge: dict | None = None
    seen_at: float = 0.
    sent_at: float = 0.
    wait: PassiveWait | None = None
    catalogue_screen: str | None = None
    win_box: tuple = ()
    detour: bool = False
    origin: str | None = None
    selection: tuple | None = field(default=None, compare=False, repr=False)
    tap_ack: tuple | None = field(default=None, compare=False, repr=False)


def _same_tap(step, image):
    from .targets import locate
    import cv2 as cv

    if step.action != "tap" or not step.edge or not step.edge.get("template"):
        return False
    match = locate(cv.cvtColor(image, cv.COLOR_BGR2GRAY), step.edge)
    if not match:
        return False
    return (round(match[0]*.54), round(match[1]*1.2)) == (round(step.points[0]*.54), round(step.points[1]*1.2))


def _landmarks(rows):
    labels = {}
    for row in rows:
        label = clean(row["text"])
        if (not label or any(c.isdigit() for c in label) or row.get("y", 0) < 96
                or row["y"] + row["h"] > 1176):
            continue
        key = "@" + sha256(b"tap\0" + label.encode()).hexdigest()[:23]
        labels[key] = None if key in labels else (row["x"], row["y"], row["w"], row["h"])
    return {key: box for key, box in labels.items() if box}


class FrameWindow(deque):

    def __init__(self):
        super().__init__(maxlen=1 if os.getenv("DRAPO_MENU_FRAMES") == "off" else 2)

    def observe(self, safe, seq, at):
        record = Observation(safe, seq, at, at)
        if self and same_menu(self[-1].image, safe):
            prior = self.pop()
            record = Observation(safe, seq, at, prior.first_at, prior.duplicates + 1)
        self.append(record)


def menu_rows(image):
    try:
        return recognize(image)
    except Unrecognized:
        return ()


def _under(box, x, y):
    left, top, w, h = box
    return left <= x < left + w and top <= y < top + h


def device_action(action):
    return {k: v * 2 if k in ("x", "y", "x2", "y2") else v for k, v in action.items()}


class MenuSession:

    def __init__(self, clock=None):
        self.clock = clock or (lambda: time.monotonic())
        self.frames = FrameWindow()
        self.log = None
        self.tier_attempted = False
        self.single_battle = self.central_attempted = self.alternate_attempted = False
        self.split_eligible = False
        self.strokes_deferred = False
        self.progress()

    @property
    def duplicates(self):
        return self.frames[-1].duplicates if self.frames else 0

    @property
    def split_results(self):
        return self.phase == "results" and self.goal == SPLIT_RESULTS_GOAL

    def progress(self):
        self.discard_frames()
        self.until = None
        self.review_source = None
        self.goal = ""
        self.phase = None
        self.win_confirmed = False
        self.neutral_return = False
        self.neutral_waits = 0
        self.result_tap = False
        self.stale_result = False
        self.catalogue_moves = {}
        self.opening = True
        self.catalogue_screen = None
        self.stale_screen = None
        self.pending = None
        self.black_until = None
        self.predictions = {}
        self.before = None
        self.selection_incomplete = False
        self.tier_rejected = False
        self.completed = []
        self.last_input = None
        self.retry = False
        self.landmark = None
        self.landmarks = {}
        self.replay = None
        self.lookup_miss = None
        self.target_gate = None
        self.teach_row = ()

    reset = progress

    def discard_frames(self, *, preserve_wait=False):
        self.frames.clear()
        self.neutral_epoch = None
        self.central_next = None
        self.alternate_next = None
        self.alternate_teacher = None
        self.tier_rule = None
        self.predicted = None
        self.replay_variation = None
        self.wait_until = self.battle_wait = None
        self.motion = None
        if not preserve_wait:
            self.waiting = self.wait_origin = None
        self.misses = 0

    def predict(self, image):
        from .menus import normalize
        from .visual_memory import menu_vector

        safe = menu_image(normalize(image))
        for scope, prepared in self.predictions.items():
            step = self.memory.match_prediction(prepared, safe)
            if not step or step[-1] == self.pending.replay:
                continue
            if self.phase == "event_run" and step[0] == "tap":
                if self._tried(step[-1]):
                    continue
                if self._persistent_target(step[-1], step[3], menu_vector(safe)):
                    continue
            self.predicted = scope, step
            return True
        return False

    def _begin_wait(self, replay=None):
        frame = self.frames[-1]
        self.waiting = PassiveWait(self.key, self.vector, frame.at, replay)
        self.wait_origin = frame.image

    def begin_battle_wait(self, memory, at):
        self.memory = memory
        match = memory.wait_for(RESULTS_GOAL, b"")
        key, ms = match if isinstance(match, tuple) else (None, None)
        self.battle_wait = PassiveWait(RESULTS_GOAL, b"", at, key)
        if key is not None:
            memory.wait_started()
        return ms

    def finish_wait(self, cue):
        if self.battle_wait and cue in ("battle", "menu", "results"):
            motion, self.battle_wait = self.battle_wait, None
            ms = round(1000 * (self.clock() - motion.at))
            self.memory.wait_result(motion.goal, motion.vector, ms, cue, None, motion.replay)
        wait = self.waiting
        if not wait or cue not in ("battle", "menu"):
            return
        self.waiting = self.wait_origin = None
        if cue == "battle" or wait.elapsed_ms:
            ms = wait.elapsed_ms or round(1000 * (self.clock() - wait.at))
            self.memory.wait_result(wait.goal, wait.vector, ms, cue, None, wait.replay)

    def _local(self, action, outcome, reason="", *, template_source=None, writer=None):
        if self.log is not None:
            record = writer or self.log.decision
            record(model="local", action=action, outcome=outcome, reason=reason,
                   called=False, template_source=template_source, **frame_evidence(tuple(self.frames)[-1:]))

    def _nav_miss(self, reason):
        if self.phase == "event_run":
            self.memory.nav_miss(reason)

    def _remaining(self):
        remaining = self.until - self.clock()
        if remaining <= 0:
            self._local("stop", "failed", "no_progress")
            raise NavigationIncomplete("選單沒有新進度，已結束今次操作。")
        return remaining

    def read(self, image, *, goal, options, seq, at, memory, phase="menu", last_action=None,
             screen_log=None, deadline=None, reader=read_menu, rows=None, event=None, memory_key=None, shared_key=None,
             catalogue_screen=None, catalogue_known=False):
        from .visual_memory import menu_vector, similar

        self.log = screen_log
        if phase != "login" and self.phase == "login":
            self.discard_frames()
            self.review_source = None
        self.until = deadline if deadline is not None else float("inf")
        self._remaining()
        if at is None:
            at = self.clock()
        if seq is None:
            seq = self.frames[-1].seq + 1 if self.frames else 1
        if self.frames and (seq <= self.frames[-1].seq or at < self.frames[-1].at):
            self._local("rescan", "rejected", "duplicate")
            return WAIT
        safe = menu_image(image)
        predicted, self.predicted = self.predicted, None
        self.replay_variation = None
        active = not predicted and self.frames and self.wait_until and self.clock() < self.wait_until
        if active and same_menu(self.frames[-1].image, safe):
            self.motion = None
            return WAIT
        self.vector = menu_vector(safe)
        if active and self.waiting and self.waiting.replay is not None and similar(self.waiting.vector, self.vector):
            if self.motion is None or not same_menu(self.motion, safe):
                self.motion = safe
                return WAIT
        self.wait_until = self.motion = None
        if self.waiting:
            if same_menu(self.wait_origin, safe):
                self.waiting.elapsed_ms = 0
            elif not self.waiting.elapsed_ms:
                self.waiting.elapsed_ms = max(1, round(1000 * (at - self.waiting.at)))
        revisit = ""
        scroll_only = False
        previous_action = self.pending.action if self.pending else last_action

        if self.pending and self.before and self._unchanged(safe, catalogue_screen):
            if not self.frames:
                self.frames.observe(safe, seq, at)
                return WAIT
            revisit = "unchanged"
        elif self.pending and self.completed and any(self.vector):
            scroll_only = (phase == "event_run" and self.opening and self.before is not None
                           and self.pending.action == "swipe")
            screen = sha256(safe).digest()
            suspect = None
            for i, (step, _) in enumerate(self.completed):
                if step.screen == screen:
                    if self.memory is not None:
                        if self.pending.replay is not None or any(s.replay is not None for s, _ in self.completed[i:]):
                            self._nav_miss("no_progress")
                        for detour, _ in self.completed[i:]:
                            self.memory.failed_step(detour, "loop")
                        self.memory.failed_step(self.pending, "loop")
                    del self.completed[i:]
                    self.pending = None
                    self.predictions.clear()
                    revisit = "loop"
                    break
                if similar(step.vector, self.vector):
                    revisit = "similar_page"
                    scroll_only &= step.action == "swipe"
                    if phase == "event_run" and not step.detour and _same_tap(step, safe):
                        suspect = i
            else:
                if suspect is not None:
                    for i in range(suspect, len(self.completed)):
                        prior, after = self.completed[i]
                        self.completed[i] = (replace(prior, detour=True), after)
                    self.pending = replace(self.pending, detour=True)
                    self.predictions.clear()
        if revisit:
            self.review_source = "model"
        self.frames.observe(safe, seq, at)
        self.goal, self.phase = goal, phase
        self.central_next = None
        self.alternate_next = None
        self.alternate_teacher = None
        self.last_action = previous_action
        self.memory = memory
        self.shared_key = shared_key
        self.key = memory_key or (phase if phase in ("login", "events") else f"{phase}:{goal}")
        self.expires_at = None
        if event:
            self.key += f":{event['title']}:{event['until']}"
            self.expires_at = datetime.fromisoformat(event["until"])
        self.landmark = None
        self.landmarks = {}
        self.lookup_miss = (revisit or None) if phase == "event_run" else None
        self.target_gate = None
        self.teach_row = ()
        self.learned = None
        self.replay = None
        self.hint = ""
        self.catalogue_screen = catalogue_screen
        if phase == "events":
            reader = None
            rows = ()
            moves = self.catalogue_moves.get(catalogue_screen, set())
            visit = f"{catalogue_screen}:{len(moves)}"
            self.key = f"events:catalogue:{visit}"
            self.shared_key = shared_key = f"events:public:{visit}"
            if not catalogue_known or not catalogue_screen or catalogue_screen == self.stale_screen:
                revisit = "catalogue"
            if self.before and self._unchanged(safe, catalogue_screen):
                self.goal += " The view is unchanged since the previous gesture. Check for unread data or move on."
        if memory is not None:
            self.scopes = tuple(k for k in (self.key, shared_key) if k)
            if phase == "event_run" and self.tier_rejected:
                self.tier_rejected = False
                return self._handoff(image)
            self.landmarks = _landmarks(menu_rows(image) if rows is None else rows)
            replay_key = self.key
            view = safe if phase in ("events", "event_run", "results") else None
            step = None
            conflict = False
            gates = set() if phase == "event_run" else None
            if predicted and not revisit:
                replay_key, step = predicted
            elif not revisit or (revisit == "similar_page" and scroll_only):
                previous = self.pending.edge if phase in ("event_run", "results") and self.pending else None
                misses = []
                for scope in self.scopes:
                    step = memory.recommend(scope, self.vector, self.landmarks, screen=view, previous=previous,
                                            prepared=self.predictions.get(scope), target_gates=gates,
                                            opening=self.opening and "ambiguous" not in misses)
                    miss = memory.last_miss
                    if not step and phase == "event_run" and miss == "ambiguous":
                        step = self._replay_preview(scope, image, safe)
                    if (phase == "event_run" and self.pending and isinstance(step, tuple)
                            and step[0] == "tap" and step[-1] != self.pending.replay
                            and not self._tried(step[-1])
                            and self._persistent_target(step[-1], step[3], self.vector)):
                        misses.append("visual_mismatch")
                        conflict = True
                        step = None
                        continue
                    if step:
                        replay_key = scope
                        break
                    if phase in ("event_run", "results"):
                        misses.append(miss)
                if revisit and not self._revealed_entry(step):
                    step = None
                elif misses and not step:
                    reasons = ("ambiguous", "target_missing", "visual_mismatch", "no_memory")
                    self.lookup_miss = next((r for r in reasons if r in misses), None)
                    if self.lookup_miss == "target_missing" and gates:
                        self.target_gate = next(iter(gates)) if len(gates) == 1 else "mixed"
            if phase == "events" and isinstance(step, tuple):
                if step[1] == "home" or (step[0], step[3]) in moves:
                    step = None
            hint = memory.hint(step, None if phase == "login" else self.last_action)
            self.hint = hint if isinstance(hint, str) else ""
            if not step and view is not None:
                notes = [memory.context_hint(k) for k in self.scopes]
                self.hint = " | ".join([self.hint, *[n for n in notes if isinstance(n, str) and n]]).strip(" |")
            if (isinstance(step, tuple)
                    and os.getenv("DRAPO_MENU_RECOVERY") != "off"):
                action, _, label, points, key = step
                if (phase == "event_run" and action == "tap" and key is not None
                        and self._tried(key)):
                    self.review_source = "model"
                    self.lookup_miss = "no_progress"
                    self.hint = ""
                    self.goal += f" The tap at {points} was already tried on this route. Check for a loop."
                    return self._handoff(image)
                if self.pending and key is not None and key == self.pending.replay:
                    self.lookup_miss = "repeat_pending"
                    self.review_source = "model"
                    return self._handoff(image)
                if action == "download" and "download" in options:
                    action = "tap"
                if action == "tap" and label in self.landmarks:
                    self.landmark = label
                    x, y, w, h = self.landmarks[label]
                    points = (round((x + w / 2) / .54), round((y + h / 2) / 1.2))
                if action == "back" or action in ("tap", "swipe") and points:
                    self.key = replay_key
                    self.replay = key
                    self.learned = RecoveryDecision(action, None, None, None, points=points)
                    return Decision("unknown", 0, 0, None)
            if phase != "events" and view is not None and not step and not revisit and not self.waiting:
                match = memory.wait_for(self.key, self.vector)
                if isinstance(match, tuple):
                    key, ms = match
                    self._begin_wait(key)
                    self.wait_until = min(self.until, at + ms / 1000)
                    memory.wait_started()
                    return WAIT
                if (phase == "event_run" and getattr(self.log, "trace_selection", False) is True
                        and self.log.round == "1" and not self.tier_attempted and not self.selection_incomplete
                        and not conflict and not self.retry and self.lookup_miss in ("no_memory", "visual_mismatch", "target_missing")
                        and not (self.pending and (self.pending.selection or self.pending.detour))
                        and not any(s.selection or s.detour for s, _ in self.completed)):
                    from .tier_rule import propose
                    rule = propose(self, image)
                    if rule:
                        self.tier_attempted = True
                        self.tier_rule = rule
                        self.replay = ("tier_rule", rule["key"], rule["ref"])
                        self.learned = RecoveryDecision("tap", None, None, None, points=rule["points"], target="$difficulty")
                        return Decision("unknown", 0, 0, None)
                if (phase == "event_run" and reader is None and not conflict and not self.retry
                        and not self.strokes_deferred and self.lookup_miss == "target_missing" and "strokes" in gates):
                    self.strokes_deferred = True
                    memory.count("nav_mixed_strokes_deferred" if len(gates) > 1 else "nav_strokes_deferred")
                    return WAIT
        if reader is None or self.review_source == "model" or self.misses and self.duplicates:
            return self._handoff(image)
        decision = reader(image, goal=goal, options=options, last_action=self.last_action,
                          screen_log=screen_log, history=tuple(self.frames), hint=self.hint,
                          timeout=min(4., self._remaining()))
        self._remaining()
        choice = decision.choice
        if choice == "stop":
            return self._handoff(image)
        if choice == "wait":
            if self.duplicates and at - self.frames[-1].first_at >= MENU_MAX_AGE:
                return self._handoff(image)
            self.misses = 0
            if phase == "login" and "download" not in options:
                self.wait_until = at + MENU_MAX_AGE
            return WAIT
        if choice == "unknown":
            self.misses += 1
            if self.misses == 1:
                return WAIT
            return self._handoff(image)
        self.misses = 0
        return decision

    def _replay_preview(self, scope, image, safe):
        import cv2 as cv
        from .screen_log import _jpeg
        from .targets import locate

        raw = _jpeg(image)
        if not raw:
            return None
        preview = menu_image(cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR))
        step = self.memory.recommend(scope, preview, screen=preview, opening=False)
        if not step or step[0] != "tap":
            return None
        edge = self.memory.edges.get(step[-1], {})
        if not edge.get("template") or not edge.get("target") or edge["target"].startswith("$"):
            return None
        gray = cv.cvtColor(safe, cv.COLOR_BGR2GRAY)
        if (locate(gray, edge) == step[3]
                and self.memory.consistent_target(scope, step[-1], gray, step[3])):
            return step

    def _tried(self, key):
        return any(prior.replay == key for prior, _ in self.completed)

    def _revealed_entry(self, step):
        import cv2 as cv
        from .targets import match_target

        if not isinstance(step, tuple) or step[0] != "tap" or not step[-1] or step[-1][0] != "entry":
            return False
        edge = self.memory.entries[step[-1]][1]
        return match_target(cv.cvtColor(self.before.image, cv.COLOR_BGR2GRAY), edge)[1] == "target_missing"

    def _persistent_target(self, key, points, vector):
        from .targets import locate
        from .visual_memory import similar
        import cv2 as cv

        edge = self.memory.edges.get(key)
        if not self.before or not edge or not edge.get("template"):
            return False
        source = self.memory.confirmed.get(key)
        if not isinstance(source, bytes) or source == vector or similar(source, vector):
            return False
        return locate(cv.cvtColor(self.before.image, cv.COLOR_BGR2GRAY), edge) == points

    def _handoff(self, image):
        if self.log is not None and (self.review_source != "model" or self.phase in ("event_run", "results", "loss_return")
                                     or self.phase == "events" and image is not None):
            self.log.unknown(self.phase, image=None if self.phase == "login" else image)
        return Decision("unknown", 0, 0, None)

    def sent(self, source, action):
        self.progress()
        self.pending = Step(source, action)

    def _unchanged(self, safe, catalogue_screen):
        if catalogue_screen and self.pending and self.pending.catalogue_screen:
            return catalogue_screen == self.pending.catalogue_screen
        return same_menu(self.before.image, safe)

    def observed(self, cue):
        if not cue or cue == "unknown":
            return False
        if self.phase == "events" and self.pending and self._unchanged(self.frames[-1].image, self.catalogue_screen):
            return False
        self.finish_wait(cue)
        self.predictions.clear()
        self.predicted = None
        step, self.pending = self.pending, None
        if step and step.vector is None:
            if step.source == cue and step.action != "scroll":
                return False
            self.memory.record(step.source, step.action, cue)
            return True
        if step:
            self.completed.append((step, None))
        if not self.completed:
            return False
        trace_selection = (cue == "battle" and self.phase == "event_run"
                           and getattr(self.log, "trace_selection", False) is True)
        writer = flush = None
        if cue == "battle" and self.phase == "event_run" and hasattr(type(self.log), "verified_batch"):
            writer, flush = self.log.verified_batch()
        for index, (prior, after) in enumerate(self.completed):
            if prior.detour or prior.origin == "rule":
                continue
            if prior.origin == "unresolved" or (prior.edge and prior.edge.get("bound") == "row_context" and cue != "battle"):
                continue
            if self.memory is not None:
                token = None
                if prior.wait:
                    wait = prior.wait
                    self.memory.wait_result(wait.goal, wait.vector, wait.elapsed_ms, cue, prior.vector, wait.replay)
                trace = getattr(self.log, "record_reuse", None) if self.phase == "event_run" else None
                if prior.replay is not None:
                    self.memory.replayed(verified=True)
                    if trace and prior.origin == "local" and not prior.win_box:
                        token = trace(self.memory, prior.replay, "replay_verified", prior.action)
                edge = None
                if prior.edge:
                    following = self.completed[index + 1][0] if index + 1 < len(self.completed) else None
                    dest = cue if after is None else ""
                    if (following and following.edge
                            and (following.source == prior.source
                                 or self.phase == "event_run" and following.source == self.shared_key
                                 or self.phase == "events"
                                 and following.source.rsplit(":", 2)[0] == prior.source.rsplit(":", 2)[0])):
                        dest = following.edge["subject"]
                    end = following.seen_at if following else self.clock()
                    edge = dict(prior.edge, object=dest, duration_ms=max(0, round(1000*(end-prior.sent_at))))
                verified = self.memory.counts.get("verified", 0) if trace and prior.origin == "model" else None
                learned = self.memory.learn(prior.source, prior.vector, prior.action, cue,
                                            expires_at=prior.expires_at, landmark=prior.landmark, points=prior.points,
                                            after=after, edge=edge,
                                            replay=None if prior.win_box else prior.replay)
                if (verified is not None and learned and not prior.win_box
                        and self.memory.counts.get("verified", 0) > verified):
                    token = trace(self.memory, learned, "model_verified", prior.action)
                if trace_selection and prior.action == "tap" and prior.selection and isinstance(token, str):
                    receipt = prior.selection[1]
                    if (prior.origin, receipt.get("source")) in (("model", "model"), ("local", "replay")):
                        receipt["source_key"] = token
                if after is None and prior.win_box and cue == "menu" and learned:
                    from .settlement import remember_return
                    remember_return(self, learned, prior)
            self._local(prior.action, "verified", writer=writer)
        if flush:
            flush()
        if trace_selection and not self.selection_incomplete:
            try:
                self.log.record_selections([s.selection for s, _ in self.completed if s.selection and not s.detour])
            except Exception:
                self.selection_incomplete = True
        if trace_selection and not self.selection_incomplete:
            with suppress(Exception):
                from .tier_prefix import capture_prefix
                self.log.tier_prefix = capture_prefix(self.completed, self.memory, self.shared_key)
        self.completed.clear()
        self.before = None
        self.last_input = None
        self.review_source = None
        self.retry = False
        if self.log is not None:
            self.log.known()
        return True

    def review(self):
        return self.resolve(self.recovery()())

    def resolve(self, proposal):
        decision = self.accept(proposal)
        if decision.choice == "stop":
            raise NavigationIncomplete("Agent 未找到可繼續的操作，未完成目前目標。")
        if decision.choice == "unknown":
            raise NavigationIncomplete("未能辨認目前遊戲選單，沒有操作。")
        return decision

    def accept(self, decision):
        if self.phase == "results":
            self.result_tap = False
            if self.split_results and (self.review_source != "model" or not self.alternate_next
                    or self.alternate_teacher or self.central_next or self.learned or decision.choice != "tap"
                    or not isinstance(decision, RecoveryDecision) or decision.win_box or decision.gain_box):
                return RecoveryDecision("stop", None, None, None)
            teacher = self.alternate_teacher if self.alternate_next is not None else self.central_next
            if self.alternate_next is not None and decision.choice not in ("wait", "stop", "screenshot", "rescan"):
                if (not self.alternate_next or decision.choice != "tap" or decision.win_box or self.pending
                        or self.replay is not None or self.win_confirmed):
                    return RecoveryDecision("stop", None, None, None)
            if decision.choice == "tap":
                win, gain = getattr(decision, "win_box", ()), getattr(decision, "gain_box", ())
                if win or gain:
                    left, top, right, bottom = win or gain
                    x, y = decision.points
                    if (win and gain) or (left <= x <= right and top <= y <= bottom):
                        return RecoveryDecision("stop", None, None, None)
                if self.win_confirmed or win or (self.review_source == "local" and decision is self.learned and self.replay):
                    self.result_tap = "win"
                elif (not self.replay and decision.target == "次へ" and decision.target_box
                      and (self.review_source == "model" or self.review_source == "local" and teacher
                           and decision is self.learned is teacher[1])):
                    self.result_tap = "neutral"
                else:
                    return RecoveryDecision("stop", None, None, None)
            elif decision.choice in ("swipe", "back") or (decision.choice == "victory" and
                    (not self.win_confirmed or not self.before or not self.frames
                     or same_menu(self.before.image, self.frames[-1].image))):
                return RecoveryDecision("stop", None, None, None)
        if decision.choice == "rescan":
            self.retry = True
            return WAIT
        self.retry = False
        self.misses = 0
        if decision.choice in ("finish", "victory"):
            if decision.choice == "victory" and self.review_source == "local":
                self.memory.count("result_replays")
            self.review_source = None
            self.predictions.clear()
            self.discard_frames(preserve_wait=True)
            return decision
        if decision.choice in ("wait", "screenshot"):
            ms = getattr(decision, "ms", 0)
            if (decision.choice == "wait" and ms > 0 and self.phase in ("event_run", "results")
                    and self.memory is not None and not self.waiting):
                self._begin_wait()
            self.wait_until = min(self.until, self.clock() + ms / 1000)
            return WAIT
        return decision

    def recovery(self, deadline=None):
        from .vmos_unknown import recover

        if deadline is not None:
            self.until = min(self.until, deadline)
        frames = tuple(self.frames)
        remaining = self._remaining()
        if os.getenv("DRAPO_MENU_RECOVERY") == "off":
            raise NavigationIncomplete("選單恢復已停用，沒有操作。")
        if self.learned:
            proposal = self.learned
            self.review_source = "local"
            self._local(proposal.choice, "proposed", "memory_hit")
            return lambda: proposal
        self.review_source = "model"
        miss, self.lookup_miss = self.lookup_miss, None
        if miss:
            self._nav_miss(miss)
        frames = frames[-2:] if self.misses >= 2 and not self.split_results else frames[-1:]
        if self.split_results:
            from .result_return import _result_view

            frames = [replace(f, image=_result_view(f.image)) for f in frames]
        goal = self.goal
        if self.phase == "event_run" and miss == "ambiguous" and self.shared_key:
            self.teach_row = self.memory.row_candidates(self.key, self.shared_key, self.vector, frames[-1].image)
        if self.teach_row:
            goal += (" The previous control matched multiple rows. For a repeated control, give target and one tight "
                     "target_box covering both the selected button and the distinguishing public label in its row. "
                     "Exclude adjacent rows and player data. If unclear, omit the box. Do not mark it shared.")
        if self.phase == "events" and self.catalogue_screen:
            moves = sorted((action, points) for action, points in self.catalogue_moves.get(self.catalogue_screen, ())
                           if action in ("tap", "swipe") and points)
            if moves:
                goal += f" Already tried here: {moves[:4]}. Prefer unexplored paths. Backtracking is allowed."
        if self.before and self.pending and self._unchanged(frames[-1].image, self.catalogue_screen):
            goal += " The previous gesture left the screen unchanged."
        if self.retry and not self.split_results:
            goal += " The previous call was malformed. No input was sent."
        return partial(recover, frames, goal=goal, last_action=self.last_input or self.last_action,
                       hint=self.hint, phase=self.phase, screen_log=self.log, timeout=remaining, memory_miss=miss,
                       target_gate=self.target_gate)

    def ground(self, decision, image, *, seq, at, rows=None):
        self._remaining()
        prior = self.frames[-1]
        now = self.clock()
        if seq <= prior.seq or not prior.at <= at <= now or now - at > MENU_MAX_AGE:
            self._local(decision.choice, "rejected", "stale")
            return None
        if self.phase == "events" and self.learned:
            from .scan_cache import fingerprint

            if fingerprint(image) != self.catalogue_screen:
                self.stale_screen = self.catalogue_screen
                self._local(decision.choice, "rejected", "stale")
                return None
            current = self.live_tap(decision, image) if decision.choice == "tap" else decision
            if not current:
                self.stale_screen = self.catalogue_screen
                return None
            return current.gesture()
        if isinstance(decision, RecoveryDecision):
            action = decision.gesture()
        else:
            action = _gesture(_VIEW, decision.box, "scroll" if decision.choice == "scroll" else "tap")
        if action["op"] == "tap":
            x, y = action["x"], action["y"]
            expected = self.landmark
            matches = [key for key, box in self.landmarks.items() if _under(box, x, y)]
            self.landmark = matches[0] if len(matches) == 1 else None
            if self.learned and expected:
                current = _landmarks(menu_rows(image) if rows is None else rows).get(expected)
                if current and not _under(current, x, y):
                    self.review_source = "model"
                    return None
        return action

    def live_tap(self, decision, image):
        current = self._live_tap(decision, image)
        if self.phase == "results":
            if current is None and self.stale_result:
                raise NavigationIncomplete("結算畫面連續變動，未能核實操作。")
            self.stale_result = current is None
        return current

    def _live_tap(self, decision, image):
        from .menus import normalize
        from .targets import locate, variation
        import cv2 as cv

        if self.alternate_next is not None and self.replay is not None:
            return None
        if self.replay and self.replay[0] == "tier_rule":
            from .tier_rule import recheck
            rule, self.tier_rule = self.tier_rule, None
            reason = "precondition"
            if (rule and self.phase == "event_run" and self.frames and decision is self.learned
                    and getattr(self.log, "trace_selection", False) is True and self.log.round == "1"):
                age = self.clock() - self.frames[-1].at
                if age > MENU_MAX_AGE:
                    reason = "deadline"
                elif 0 <= age <= MENU_MAX_AGE:
                    if recheck(rule, normalize(image), self.memory):
                        if rule.get("table_match") is True:
                            self.memory.count("tier_table_match")
                        return decision
                    reason = rule.get("rejection")
                    if reason not in ("deadline", "role", "badges", "focus", "body", "auth", "error"):
                        reason = "error"
            self.tier_rejected = True
            if rule:
                self.memory.count("tier_stale")
                self.memory.count("tier_reject_" + reason)
                if reason == "body":
                    for key in ("stable_list", "stable_preview"):
                        if rule.get(key) is True:
                            self.memory.count("tier_" + key)
            self._nav_miss("stale_frame")
            return None
        if self.phase == "results":
            if not self.result_tap or not self.frames or self.clock() - self.frames[-1].at > MENU_MAX_AGE:
                return None
            if self.replay is None:
                from .settlement import (alternate_tap_matches, central_matches, model_tap_matches, neutral_tap_matches,
                                         split_tap_point)
                before, safe = self.frames[-1].image, menu_image(normalize(image))
                if self.result_tap == "neutral":
                    if self.split_results:
                        from .result_return import safe_split_result
                        point = split_tap_point(self.memory, self.alternate_next, before, safe, decision)
                        if point and safe_split_result(normalize(image), point):
                            return replace(decision, points=point)
                        return None
                    if self.alternate_next:
                        return decision if alternate_tap_matches(self, before, safe, decision) else None
                    if not neutral_tap_matches(before, safe, decision):
                        return None
                    if self.central_next and not central_matches(self, decision, safe):
                        self.central_next = None
                    if self.review_source == "local" and not self.central_next:
                        return None
                    return decision
                if same_menu(before, safe) or model_tap_matches(before, safe, decision, self.win_confirmed):
                    return decision
                return None
        if self.replay and self.replay[0] in ("entry", "related", "sibling"):
            from .entry import entry_tap
            from .visual_memory import menu_vector

            safe = menu_image(normalize(image))
            step = entry_tap(self.memory.entries, menu_vector(safe), safe, preferred=self.replay)
            if step and step[-1] == self.replay:
                return replace(decision, points=step[3])
            self._nav_miss("stale_frame")
            return None
        edge = self.memory.edges.get(self.replay)
        if not edge or not edge.get("template"):
            return None if self.phase == "results" else decision
        safe = menu_image(normalize(image))
        gray = cv.cvtColor(safe, cv.COLOR_BGR2GRAY)
        points = locate(gray, edge)
        if not points or not self.memory.consistent_target(self.key, self.replay, gray, points):
            self._local("tap", "rejected", "stale")
            self._nav_miss("stale_frame")
            return None
        if self.phase == "results":
            from .settlement import result_tap_matches
            if not result_tap_matches(self, gray, points):
                return None
        self.replay_variation = variation(gray, edge, points)
        return replace(decision, points=points)

    def note_selection(self, decision, frame, action, seq):
        try:
            self._note_selection(decision, frame, action, seq)
        except Exception:
            self.selection_incomplete = True

    def _note_selection(self, decision, frame, action, seq):
        step = self.pending
        if self.phase != "event_run" or not step:
            return
        edge = step.edge or {}
        if step.replay and step.replay[0] in ("entry", "related", "sibling"):
            kind, pk = step.replay
            entry = self.memory.entries.get(("entry" if kind == "related" else kind, pk))
            edge = entry[1] if entry else {}
        target = edge.get("target") if step.replay and step.origin != "rule" else getattr(decision, "target", None)
        tags = tuple(k for k, match in (("$difficulty", target), ("row_context", edge.get("bound"))) if k == match)
        if tags:
            receipt = dict(seq=seq, frame=frame.number, x=action["x"] // 2, y=action["y"] // 2,
                           source="replay" if step.replay else "model")
            if step.origin == "rule":
                receipt.update(source="rule", source_key=step.replay[1], reference_id=step.replay[2])
            captured = datetime.now(UTC) - timedelta(seconds=max(0, self.clock() - frame.captured))
            self.pending = replace(step, selection=(tags, receipt, frame.image, captured))
        elif getattr(self.log, "trace_selection", False) is True:
            self.pending = replace(step, tap_ack=(seq, edge))

    def acknowledge(self, decision):
        from .targets import describe, infer_button

        self.neutral_waits = 0
        if self.phase == "results" and decision.choice == "tap" and self.result_tap:
            self.neutral_return = self.result_tap == "neutral"
            self.win_confirmed = self.result_tap == "win"
            self.result_tap = False
        edge = None
        source = None
        if self.phase == "events" or (self.phase in ("event_run", "results") and decision.choice == "tap"):
            if self.replay is not None:
                edge = self.memory.edges.get(self.replay)
                if self.replay_variation:
                    edge = dict(edge, variation=self.replay_variation)
            elif isinstance(decision, RecoveryDecision) and not self.split_results:
                image = self.frames[-1].image
                edge = describe(decision, image)
                if not (self.central_next or self.alternate_teacher) or self.review_source != "local":
                    source = "model" if edge.get("template") else "none"
                if self.teach_row:
                    import cv2 as cv
                    from .targets import row_example
                    if row_example(cv.cvtColor(image, cv.COLOR_BGR2GRAY), edge, decision.points, self.teach_row):
                        edge["bound"] = "row_context"
                    else:
                        edge = None
                        source = "none"
                elif self.phase == "event_run" and not edge.get("template"):
                    decision = infer_button(decision, image)
                    edge = describe(decision, image)
                    if edge.get("template"):
                        source = "inferred"
        if (self.replay is None and not self.teach_row and self.shared_key and getattr(decision, "shared", False)
                and decision.target not in ("$deck", "$sp")
                and (self.phase != "events" or not decision.target.startswith("$"))):
            self.key = self.shared_key
        if self.phase == "event_run" and (self.key != self.shared_key or (edge or {}).get("target", "").startswith("$")
                                           or self.replay and self.replay[0] == "sibling"):
            self.opening = False
        self._local(decision.choice, "acknowledged", template_source=source)
        origin = None
        if self.teach_row and decision.choice == "tap" and (not edge or edge.get("bound") != "row_context"):
            origin = "unresolved"
        elif self.phase == "event_run" and isinstance(decision, RecoveryDecision):
            if self.review_source == "local" and self.replay is not None:
                origin = "rule" if self.replay[0] == "tier_rule" else "local"
            elif self.review_source == "model" and self.replay is None and source in (None, "model"):
                origin = "model"
        self.expect(decision.choice, decision.gesture() if isinstance(decision, RecoveryDecision) else None,
                    edge=edge, win_box=getattr(decision, "win_box", ()) if self.phase == "results" else (),
                    origin=origin)

    def expect(self, action, gesture=None, *, edge=None, win_box=(), origin=None):
        if self.battle_wait and self.battle_wait.replay is not None:
            self.memory.wait_miss(self.battle_wait.replay)
        if origin == "rule":
            self.memory.count("tier_sent")
        elif self.replay is not None:
            self.memory.replayed(navigation=self.phase != 'results')
            if self.replay[0] in ("entry", "related", "sibling"):
                self.memory.count("transfer_replays" if self.replay[0] == "entry" else "same_event_replays")
            if self.phase == "results":
                self.memory.count("result_replays")
            if any(self.replay in keys for _, keys, _ in self.predictions.values()):
                self.memory.count("graph_hits")
        self.last_input = action
        if gesture:
            self.last_input = {k: round(v * 1000 / (540 if k.startswith("x") else 1200))
                               if k in ("x", "y", "x2", "y2") else v for k, v in gesture.items()}
        if self.pending and self.pending.vector is not None:
            if self._unchanged(self.frames[-1].image, self.catalogue_screen):
                self._local(self.pending.action, "rejected", "no_progress")
                if self.memory is not None:
                    if self.pending.replay is not None:
                        self._nav_miss("no_progress")
                    self.memory.failed_step(self.pending, "no_progress")
            else:
                self.completed.append((self.pending, self.vector))
        self.before = self.frames[-1]
        points = tuple(self.last_input[k] for k in ("x", "y", "x2", "y2") if gesture and k in self.last_input)
        if self.phase == "events":
            self.catalogue_moves.setdefault(self.catalogue_screen, set()).add((action, points))
        wait = self.waiting
        if wait and not wait.elapsed_ms:
            if wait.replay is not None:
                self.memory.wait_miss(wait.replay)
            wait = None
        self.black_until = None
        self.pending = Step(self.key, action, self.vector, self.expires_at, self.landmark, points, self.replay,
                            sha256(self.before.image).digest(), edge=edge, seen_at=self.before.at,
                            sent_at=self.clock(), wait=wait, catalogue_screen=self.catalogue_screen, win_box=win_box,
                            origin=origin)
        self.discard_frames()
        self.predictions.clear()
        if edge and not self.neutral_return and self.memory is not None and self.phase in ("event_run", "results"):
            for scope in self.scopes:
                prediction = self.memory.predict(scope, edge)
                if isinstance(prediction, tuple):
                    self.predictions[scope] = prediction
            if self.predictions:
                self.memory.count("graph_predictions")
