import asyncio

from portal.menu_session import device_action
from portal.vmos_observer import same_menu
from .window import black_playfield, menu_pixels


class MenuStep:
    def __init__(self, seq, request):
        self.seq = seq
        self.check_menu = False
        self.task = asyncio.create_task(asyncio.to_thread(request))

    def discard(self):
        self.task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return self.task

    def action(self, decision):
        return device_action(decision.gesture())

    def matches(self, prior, image):
        import cv2 as cv
        from portal.jev_menu import menu_image
        from portal.targets import describe, locate

        decision = self.task.result()
        if decision.choice not in ("tap", "swipe", "back"):
            return True
        current = menu_image(image)
        if same_menu(prior.image, current):
            return True
        if decision.choice != "tap" or not getattr(decision, "target_box", None):
            return False
        info = describe(decision, prior.image)
        return bool(info.get("template") and all(
            locate(cv.cvtColor(frame, cv.COLOR_BGR2GRAY), info) == decision.points
            for frame in (prior.image, current)))


class ScreenObserver:

    SETTLE = .75
    REVIEW = 30.
    NAV_REVIEW = 3.
    PROBE_INTERVAL = .25

    @classmethod
    def menu_check(cls, window, image, identity, hud, prior, *, returning=False):
        from portal.menu_session import MENU_MAX_AGE
        from portal.vmos_hud import battle_hud, menu_header, read_stats

        if identity is None or image.shape != (1200, 540, 3):
            return "reject"
        if not window.items:
            return "wait_window"
        last = window.items[-1]
        if prior is not None:
            if last.at - prior.at > MENU_MAX_AGE:
                return "reject_expired"
            if not same_menu(menu_pixels(prior.image), last.pixels):
                if not returning:
                    return "reject_changed"
                from portal.jev_menu import menu_image
                from portal.visual_memory import menu_vector, similar
                if not similar(menu_vector(prior.image), menu_vector(menu_image(image)), whole=True):
                    return "reject_changed"
        indicators = hud(image)
        if black_playfield(last.pixels) or battle_hud(indicators):
            return "reject"
        if last.at - window.items[0].at < cls.SETTLE:
            return "wait_window"
        if not all(f.sequence == last.sequence and f.cue == "unknown" and same_menu(f.pixels, last.pixels)
                   for f in window.items):
            return "wait_motion"
        if not identity.owns(image):
            return "wait_identity"
        if not menu_header(read_stats(image), indicators):
            return "wait_header"
        return "confirmed"

    def __init__(self, previous=None, *, hud_until=None):
        self.anchor = None
        self.reviewed = previous
        self.motion = False
        self.expected = 0
        self.next_probe = 0
        self.transition_until = 0
        self.first_review = previous is not None
        self.defer_until = 0.
        self.hud_until = hud_until

    def end_hud(self, memory, reason, *, battle):
        if self.hud_until:
            memory.count(("hud_" if battle else "entry_") + reason)
            self.hud_until = 0.

    async def review(self, frame, image, session, memory, *, battle, hud=None):
        entry = not battle and session.phase == "event_run" and session.pending and session.pending.action == "tap"
        if entry and black_playfield(frame.pixels):
            self.end_hud(memory, "resumed", battle=False)
            if session.black_until is None:
                session.black_until = frame.at + self.NAV_REVIEW
                memory.count("black_waits")
            if frame.at < session.black_until:
                if self.anchor is None:
                    self.ready(frame, session, memory, battle=False)
                return False
            if session.black_until:
                session.black_until = 0.
                memory.count("black_expiries")
            return self.ready(frame, session, memory, battle=False)
        if not battle and session.black_until:
            session.black_until = 0.
            if self.anchor is not None:
                self.anchor = frame
                self.review_at = max(self.review_at, frame.at + self.NAV_REVIEW)
        holding = not battle and self.hud_until
        if holding or self.ready(frame, session, memory, battle=battle, hud=hud, image=image):
            expired = holding and frame.at >= self.hud_until
            if entry and not expired and self.hud_until != 0. and self.strong_hud(hud, image):
                if self.hud_until is None:
                    self.hud_until = frame.at + 2 * self.NAV_REVIEW
                    memory.count("entry_waits")
                return False
            if holding:
                self.end_hud(memory, "expiries" if expired else "resumed", battle=False)
                self.anchor, self.reviewed = frame, frame.pixels
                self.review_at = frame.at + self.NAV_REVIEW
            return True
        if not session.predictions or frame.at < self.next_probe:
            return False
        self.next_probe = frame.at + self.PROBE_INTERVAL
        if not await asyncio.to_thread(session.predict, image):
            return False
        self.first_review = False
        self.defer_until = 0.
        self.end_hud(memory, "resumed", battle=battle)
        if self.motion:
            session.finish_wait("results")
            self.motion = False
        session.wait_until = None
        self.reviewed = frame.pixels
        return True

    @staticmethod
    def strong_hud(hud, image):
        labels = hud(image) if hud else None
        return bool(labels and labels.get("sp_label", 0) >= .90 and labels.get("cpu_seats", 0) >= 2)

    def ready(self, frame, session, memory, *, battle=True, hud=None, image=None):
        at = frame.at
        interval = self.REVIEW if battle else self.NAV_REVIEW
        if self.anchor is None:
            self.anchor = frame
            self.review_at = at + interval
            if not battle and session.pending:
                replay = session.pending.replay
                edge = memory.edges.get(replay, {}) if replay is not None else {}
                duration = edge.get("duration_ms") or min(
                    (ms for _, _, ms in session.predictions.values() if ms), default=0)
                self.expected = duration / 1000
                end = session.pending.sent_at + self.expected
                self.review_at = max(self.review_at, end)
                if session.predictions or edge.get("object") == "battle":
                    self.transition_until = end
            return False

        if not same_menu(self.anchor.pixels, frame.pixels):
            if battle and not self.motion:
                duration = session.begin_battle_wait(memory, self.anchor.at)
                self.expected = (duration or 0) / 1000
                self.motion = True
            self.anchor = frame
        if not battle and at < self.transition_until:
            return False
        stable = at - self.anchor.at >= self.SETTLE
        waiting = ((session.wait_until is not None or self.expected and not battle)
                   and self.reviewed is not None and same_menu(self.reviewed, frame.pixels))
        review = self.review_at + self.expected if battle else self.review_at
        if (not battle and waiting and session.phase == "event_run" and session.wait_until is not None
                and session.review_source == "model" and session.waiting and session.waiting.replay is None
                and session.duplicates):
            review += min(self.REVIEW, interval * 2 ** min(session.duplicates, 4)) - interval
        if self.hud_until:
            review = min(review, self.hud_until)
            if at >= self.hud_until:
                self.end_hud(memory, "expiries", battle=battle)
        if battle and stable and not waiting and self.hud_until != 0. and at < review and self.strong_hud(hud, image):
            if self.hud_until is None:
                self.hud_until = review
                memory.count("hud_waits")
            return False
        if stable and self.motion:
            session.finish_wait('results')
            self.motion = False

        if not stable or waiting:
            if at < max(review, session.wait_until or 0):
                return False
            if (not battle and not stable and not waiting and (self.first_review or self.defer_until)
                    and session.phase == "event_run" and session.pending and session.pending.action == "tap"
                    and session.wait_until is None and not session.waiting and session.black_until is None
                    and self.hud_until is None and not same_menu(self.reviewed, frame.pixels)
                    and not self.strong_hud(hud, image)):
                if self.first_review and (session.until is None or at + self.SETTLE < session.until):
                    self.first_review = False
                    self.defer_until = at + self.SETTLE
                    memory.count("transition_deferred")
                if at < self.defer_until:
                    return False
            if not battle:
                memory.nav_miss("wait_expired")

        self.first_review = False
        if self.defer_until:
            memory.count("transition_settled" if stable and not waiting else "transition_expired")
            self.defer_until = 0.
        self.end_hud(memory, "resumed", battle=battle)
        session.wait_until = None
        self.anchor = frame
        if not self.motion:
            self.expected = 0
        self.reviewed = frame.pixels
        self.review_at = at + interval
        return True


BattleObserver = ScreenObserver
