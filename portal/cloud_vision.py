"""Cloud worker connection to the local recognizer and per-character memory."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from time import monotonic

import cv2 as cv
from drapo.device import PACKAGE
from drapo.quests import Quest, QuestRoute
from drapo.registration import Unrecognized, recognize
from drapo.stamina import reader_available
from .http import Problem
from .identity import Identity
from .menus import SESSION_CONFLICT, Labels, cloud_labels, normalize, patch
from .models import VisualTransition
from .visual_memory import Memory, scope_for


def prepare(tenant):
    from drapo.vision_agent import configured

    if not configured() or not reader_available():
        raise Problem("雲端辨認服務未就緒，沒有啟動手機。")
    if tenant.signature:
        Identity(tenant.signature)


def event_key(data, *, vmos=False):
    if vmos:
        # Dates, prices and ordering can change as exploration fills in missing fields.
        data = [data["jp"], data["level"]]
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "scan-" + sha256(raw.encode()).hexdigest()[:24]


def event_quests(activities, *, vmos=False):
    """Reconstruct only verified, typed event metadata. No file or coordinate input."""
    if not isinstance(activities, dict) or not isinstance(activities.get("events"), dict):
        return
    # PostgreSQL JSONB objects have no insertion order. The keys array follows the scan.
    for key in dict.fromkeys(k for k in activities.get("keys", []) if isinstance(k, str)):
        data = activities["events"].get(key)
        if (not isinstance(data, dict)
                or set(data) != {"jp", "level", "row", "cost", "until"}):
            continue
        # Older VMOS reports hashed the entire row.
        if event_key(data, vmos=vmos) != key and not (vmos and event_key(data) == key):
            continue
        try:
            jp, level, row, cost = (data[k] for k in ("jp", "level", "row", "cost"))
            until = data["until"]
            if until is not None or not vmos:
                until = datetime.fromisoformat(until)
                if until.tzinfo is None:
                    continue
                until = until.astimezone(timezone.utc)
            if (cost is not None or not vmos) and (type(cost) != int or cost < (0 if vmos else 1)):
                continue
            if (type(row) != int or row < 0
                    or not all(isinstance(v, str) and v.strip() for v in (jp, level))):
                continue
        except (TypeError, ValueError):
            continue
        yield Quest(key, jp, jp, row, cost, level, until, scanned=True, vmos_event=vmos)


def _local_events(report):
    """Older snapshots kept locked and incomplete tiers only in private observations."""
    yield from event_quests(report, vmos=True)
    if "complete" in report:
        return
    events = {}
    for event in report.get("observations", ()):
        for i, level in enumerate(event["levels"]):
            data = dict(jp=event["title"], level=level["name"], row=i, cost=level.get("stp"),
                        until=event.get("until"))
            events[event_key(data, vmos=True)] = data
    yield from event_quests(dict(keys=list(events), events=events), vmos=True)


def vmos_quests(tenant):
    """Share only stage facts. Access comes exclusively from the requesting account."""
    from .game_memory import game_version
    from .models import Tenant

    version = game_version(tenant)
    own = tenant.activities
    if version and own.get("build") and own["build"] != version:
        own = {}
    # A date or cost correction does not make another playable difficulty.
    seen = set()
    for q in _local_events(own):
        key = (q.jp, q.difficulty)
        if key not in seen:
            seen.add(key)
            yield q
    if not version:
        return
    reports = Tenant.objects.filter(provider="vmos", enabled=True, activities__build=version).exclude(
        pk=tenant.pk)
    if own.get("complete") and own.get("at"):
        reports = reports.filter(activities__at__gt=own["at"])
    for report in reports.order_by("-activities__at").values_list("activities__public", flat=True):
        for q in event_quests(report, vmos=True):
            key = (q.jp, q.difficulty)
            if key not in seen:
                seen.add(key)
                yield q


def preview(tenant, quest):
    if not tenant.signature:
        return "incomplete", "請先綁定角色。"
    scope = scope_for(Identity(tenant.signature), quest.key)
    from .game_memory import ready

    rows = VisualTransition.active(tenant) if ready() else VisualTransition.objects.none()
    learned = set(rows.filter(scope=scope).values_list("cue", "action", "successor"))
    steps = quest.steps
    path = [("home", steps[0], steps[1]), *((a, b, b) for a, b in zip(steps[1:], steps[2:])),
            ("depart", "confirm", "hand")]
    confirmed = sum(step in learned for step in path)
    if confirmed < len(path):
        return "incomplete", f"已有 {confirmed}/{len(path)} 個已核對步驟。開始刷關後會再核對新選單。"
    return "success", "已確認完整路線。開始刷關後會再核對選單。"


def scene(image):
    """Small session-only reference to catch dialogs appearing between label checks."""
    return cv.resize(image[142:1064], (90, 154), interpolation=cv.INTER_AREA)


def current(image, menu, crops, reference):
    """Recheck the exact evidence patches including local contrast after a model delay."""
    changes = cv.absdiff(scene(image), reference)
    if changes.mean() > 14 or cv.blur(changes, (9, 9)).max() > 90:
        return False
    for box, original in zip(menu.boxes, crops):
        live = patch(image, box)
        delta = cv.absdiff(live, original)
        if delta.mean() > 9 or cv.blur(delta, (9, 9)).max() > 70:
            return False
    return True


def inspect(memory, identity, menu, crops):
    return memory.inspect(identity, menu.context, menu.cue, menu.action, menu.expected, crops)


class CloudRoute:
    """Sparse classification, fresh-frame guard and acknowledged learning for streamed play."""

    balance = QuestRoute.balance
    balance_stable = QuestRoute.balance_stable
    open_for = QuestRoute.open_for

    def __init__(self, memory, identity, quest):
        self.memory = memory
        self.identity = identity
        self.quest = quest
        self.steps = quest.steps
        self.next_check = 0
        self.reset()

    def reset(self):
        self.candidate = None
        self.last_action = None
        self.memory.acknowledge(None)
        self.outcome_label = None

    def ready(self, window, now, runs):
        if not window.items or now < self.next_check:
            return False
        tail = window.tail()
        if (tail[0].cue != "unknown" or len(tail) < 2 or not 0 <= now-tail[0].at <= window.max_age
                or tail[0].at - tail[-1].at < .06 or window.facts()["motion"] != "steady"):
            return False
        self.next_check = now + (.55 if runs.in_battle else .85)
        return True

    @staticmethod
    def read_outcome(frame):
        # Run as a background task. A hand bypasses this entirely.
        im = normalize(frame.image)
        try:
            rows = recognize(im)
            text = "".join(r.get("text", "") for r in rows if r.get("confidence", 0) >= .5)
            if SESSION_CONFLICT.search(text):
                return "session_conflict"
            return Labels(im, rows).outcome()
        except Unrecognized:
            return None

    def outcome(self, frame):
        value, self.outcome_label = self.outcome_label, None
        return value

    def probe(self, frame, runs, victory, verify, cancelled):
        self.candidate = None
        if (frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400)
                or not self.identity or cancelled() or (runs.in_battle and not victory)):
            return
        im = normalize(frame.image)

        def dispute(observed):
            game = getattr(self.memory, "game", None)
            if game is None or not self.identity.owns(im) or self.quest.expired():
                return
            verify()
            if not cancelled():
                game.dispute(self.quest, observed)
                from .vmos_route import NavigationIncomplete
                raise NavigationIncomplete("關卡體力消耗與記錄不符，沒有出發。")

        labels = cloud_labels(im, recognize(im))
        menu = labels.play(self.quest, runs, victory, on_cost_change=dispute)
        if not menu and not runs.in_battle and not runs.permit and self.identity.owns(im):
            regions = labels.fragments(self.quest)
            if regions:
                verify()
                if cancelled():
                    return
                # With only partial labels, ask for a page before a second local read.
                # Even a very confident model cannot create a button or supply its position.
                guess, _ = self.memory.classify_menu(
                    self.identity, self.quest.key, tuple(patch(im, box).copy() for box in regions))
                if guess not in ("home", self.steps[-2]) or cancelled():
                    return
                gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
                contrast = cv.createCLAHE(clipLimit=2).apply(gray)
                reread = cloud_labels(im, recognize(cv.cvtColor(contrast, cv.COLOR_GRAY2BGR)))
                menu = reread.play(self.quest, runs, victory, on_cost_change=dispute)
                if not menu or menu.cue != guess or menu.boxes != regions:
                    return
        if not menu or (menu.owns and not self.identity.owns(im)) or cancelled():
            return
        name = menu.action if menu.cue == "home" else menu.cue
        page = (name, menu.tap(frame))
        if not runs.allowed(page) or not self.open_for(name):
            return
        verify()
        if cancelled():
            return
        crops = menu.crops(im)
        proof = inspect(self.memory, self.identity, menu, crops)
        if not cancelled():
            self.candidate = (menu, crops, page, proof, monotonic(), scene(im))

    def match(self, frame):
        if not self.candidate or frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400):
            return None
        menu, crops, page, _, since, reference = self.candidate
        im = normalize(frame.image)
        if (monotonic() - since > 15 or (menu.owns and not self.identity.owns(im))
                or not current(im, menu, crops, reference)):
            self.candidate = None
            return None
        return page

    def cost_ok(self, page, frame, balance=None):
        # The row title and exact integer cost were checked together by Labels.stage.
        return bool(self.candidate and page[0] == self.steps[-2] and balance and
                    balance[0] >= self.quest.stp > 0 and self.match(frame) == page)

    def observed(self, cue):
        self.last_action = None
        if cue == "hand":
            self.candidate = None
        self.memory.observe("home" if cue == self.steps[0] else cue)

    def acknowledge(self, page):
        self.last_action = None
        if page and self.candidate and self.candidate[2] == page:
            self.memory.acknowledge(self.candidate[3])
            action = self.candidate[0].action
            if action in ("special", "collab", "difficulty"):
                self.last_action = action
        else:
            self.memory.acknowledge(None)
        self.candidate = None

    def flush(self):
        self.memory.flush()


def connect(runner, args, visit):
    route = CloudRoute
    goals = ()
    if runner.tenant.provider == "vmos":
        from .vmos_route import V08Route
        route = V08Route
        loadout = getattr(args, "loadout", {})
        if getattr(runner, "action", None) == "run":
            goals = route.goals(loadout)
    runner.memory = memory = Memory(runner.tenant, runner.router.counts, quest=args.quest_entry, goals=goals)
    args.visual_route = args.calibrated = route(memory, args.identity, args.quest_entry)
    if runner.tenant.provider == "vmos":
        args.visual_route.loadout = loadout
        args.visual_route.screen_log = getattr(args, "screen_log", None)
        if args.visual_route.screen_log:
            args.visual_route.screen_log.game = getattr(memory, "game", None)
    if visit:
        visit.memory = memory
    return visit
