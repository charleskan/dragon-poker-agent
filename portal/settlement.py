from hashlib import sha256
import re
from struct import pack

import cv2 as cv
from django.utils import timezone

from drapo.vision_agent import RecoveryDecision
from .targets import bounds, common_taps, contains, describe, locate, match_target
from .visual_memory import similar

RETURN_GOAL = "results:return-v2"
RETURN_MENU = "loss_return:menu-v1"
NEUTRAL_NEXT = "loss_return:neutral-next-v1"


def _same_view(left, right):
    return similar(left, right, whole=True)


def return_menu_match(memory, session):
    prior = session.pending
    if (not prior or prior.action != "tap" or not session.before or not memory.version or not memory.signature
            or not any(session.vector) or _same_view(prior.vector, session.vector)):
        return
    _, _, keys = memory._context(RETURN_MENU, session.vector, page=True)
    return next((key for key in keys if key[2:] == ("finish", "menu") and key not in memory.borrowed), None)


def confirm_return_menu(memory, session):
    if not memory.version or not memory.signature or not any(session.vector):
        return
    scope = memory._scopes(RETURN_MENU)[0]
    outcome = "win" if session.phase == "results" else "loss"
    if session.review_source == "local" and session.replay:
        key = session.replay
        if key[0] != scope or key[2:] != ("finish", "menu") or key in memory.borrowed:
            return
        kind = "replay_verified"
        memory.count(outcome + "_menu_replayed")
    elif session.review_source == "model":
        key = (scope, sha256(session.vector).hexdigest()[:24], "finish", "menu")
        memory._record(key, session.vector, None)
        kind = "model_verified"
        memory.count(outcome + "_menu_learned")
    else:
        return
    if session.log is not None:
        session.log.record_reuse(memory, key, kind, "finish")


def result_tap_matches(session, gray, points):
    memory = session.memory
    key = session.replay
    if not key or len(key) != 4 or key[2] != "tap" or key not in memory.edges:
        return False
    button = memory.edges[key]
    if not button.get("template") or locate(gray, button) != points:
        return False
    if session.win_confirmed:
        return True
    if key[3] != "menu":
        return False
    scope = memory._scopes(RETURN_GOAL)[0]
    now = timezone.now()
    for proof, edge in memory.edges.items():
        if proof[0] != scope or not memory._active_edge(RETURN_GOAL, proof, now):
            continue
        match = locate(gray, edge)
        if not match or contains(bounds(edge, match), points):
            continue
        terminal = (key[0], proof[1], "tap", "menu")
        other = memory.edges.get(terminal)
        if (other and other.get("template") and memory._active_edge(session.key, terminal, now)
                and locate(gray, other) == points):
            return True
    return False


def result_buttons(image, candidates):
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    matches = []
    for edge, destination in candidates:
        if not edge.get("template"):
            continue
        point, reason = match_target(gray, edge)
        if reason == "ambiguous":
            return None, set()
        if point:
            matches.append((edge, point, destination))
    return matches, common_taps([(edge, p) for edge, p, _ in matches])


def _button_cue(edge):
    return sha256(edge["template"] + pack(">dd", *edge["offset"])).hexdigest()[:24]


def _result_matches(memory, image):
    from .game_memory import hints_enabled
    from .menu_session import RESULTS_GOAL

    if not hints_enabled() or not memory.version or not memory.signature:
        return [], set()
    now = timezone.now()
    candidates = ((edge, key[3]) for key, edge in memory.edges.items()
                  if key[2] == "tap" and key not in memory.borrowed
                  and memory._active_edge(RESULTS_GOAL, key, now) and not memory.history[key].streak)
    return result_buttons(image, candidates)


def alternate_next(memory, image, *, central=False):
    matches, shared = _result_matches(memory, image)
    if central and matches:
        matches.sort(key=lambda item: _button_cue(item[0]))
    match, _ = next_consensus(matches, shared)
    return match


def central_next(memory, image):
    from .vmos_panels import seen

    if not seen(image, "results"):
        return
    match = alternate_next(memory, image, central=True)
    if not match or not central_next_point(match[1]):
        return
    edge, point = match
    key = (memory._scopes(NEUTRAL_NEXT)[1], _button_cue(edge), "tap", "advanced")
    return key, RecoveryDecision("tap", None, None, None, points=point, target="次へ",
                                 target_box=tuple(map(round, bounds(edge, point))))


def split_next(memory, image):
    return split_candidate(memory, image)[0]


def split_candidate(memory, image):
    from .jev_menu import menu_image
    from .vmos_panels import reward_panel, seen

    if not memory or getattr(image, "shape", None) != (1200, 540, 3):
        return None, "unavailable"
    screen = menu_image(image)
    if reward_panel(screen) or seen(screen, "results"):
        return None, "ordinary"
    matches, shared = _result_matches(memory, screen)
    match, _ = next_consensus(matches, shared)
    if not match:
        return None, "missing" if matches == [] else "ambiguous"
    if central_next_point(match[1]):
        return None, "central"
    left, _, right, _ = bounds(*match)
    if left >= 500 or right <= 500:
        return match, "matched"
    for edge, point, dest in matches:
        if point == match[1] and dest == "menu":
            left, _, right, _ = bounds(edge, point)
            if left >= 500 or right <= 500:
                return None, "crossing_with_same_point_alternative"
    return None, "crossing_only"


def _split_control(box):
    from .vmos_panels import BOXES

    if not isinstance(box, tuple) or len(box) != 4 or not all(type(v) is int for v in box):
        return False
    left, top, right, bottom = box
    _, y, _, height = BOXES["results"][1]
    return (0 <= left < right <= 1000 and 0 <= top < bottom <= 980
            and y - height <= top*1.2 and bottom*1.2 <= y + 2*height
            and y <= (top+bottom)*.6 < y + height)


def split_tap_point(memory, anchor, before, current, decision):
    from .jev_menu import menu_image
    from .vmos_observer import same_menu

    if (not anchor or not isinstance(decision, RecoveryDecision) or decision.choice != "tap"
            or decision.state != "results_with_retry" or decision.intent != "return_only"
            or decision.target != "次へ" or decision.shared is not False or decision.level_progress is not True
            or decision.win_box or decision.gain_box or not isinstance(decision.points, tuple) or len(decision.points) != 2
            or not all(type(v) is int for v in decision.points)):
        return
    target, retry = decision.target_box, decision.retry_box
    if (not _split_control(target) or not _split_control(retry)
            or not (target[2] <= 500 <= retry[0] or retry[2] <= 500 <= target[0])
            or max(target[1], retry[1]) >= min(target[3], retry[3])
            or not contains(target, decision.points) or not contains(target, anchor[1])):
        return
    for image in (before, current):
        match = split_next(memory, image)
        if not match or match[0] is not anchor[0] or match[1] != anchor[1]:
            return
    before, current = menu_image(before), menu_image(current)
    if not contains(bounds(*anchor), decision.points) or not same_menu(before[120:1176], current[120:1176]):
        return
    center = ((retry[0]+retry[2])//2, (retry[1]+retry[3])//2)
    other = RecoveryDecision("tap", None, None, None, points=center, target_box=retry)
    if model_button_matches(before, current, decision) and model_button_matches(before, current, other):
        return anchor[1]


def alternate_teacher(session, image):
    from .vmos_panels import BOXES, feature

    edge, point = session.alternate_next
    if (not session.single_battle or session.stale_result or session.pending or session.alternate_attempted
            or not edge.get("template")):
        return
    box = tuple(map(round, bounds(edge, point)))
    left, _, right, _ = box
    if not (0 <= left < right <= 500 or 500 <= left < right <= 1000):
        return
    _, y, _, h = BOXES["results"][1]
    other = image[y:y+h, round((1000-right)*.54):round((1000-left)*.54)]
    if not other.size or not int(feature(other)[4], 16):
        return
    row = describe(RecoveryDecision("tap", None, None, None, points=point, target="次へ",
                                    target_box=(0, round(y/1.2), 1000, round((y+h)/1.2))), image)
    if not row.get("template"):
        return
    cue = sha256(b"split-next-v1" + _button_cue(edge).encode() + pack(">HH", *point)).hexdigest()[:24]
    key = (session.memory._scopes(NEUTRAL_NEXT)[1], cue, "tap", "advanced")
    return key, RecoveryDecision("tap", None, None, None, points=point, target="次へ", target_box=box), row


def taught_alternate(memory, teacher, image, vector):
    key, anchor, _ = teacher
    row = memory.edges.get(key)
    return (row and row.get("template") and key[0] == memory._scopes(NEUTRAL_NEXT)[1]
            and taught_next(memory, key) and similar(memory.confirmed[key], vector)
            and locate(cv.cvtColor(image, cv.COLOR_BGR2GRAY), row) == anchor.points)


def taught_next(memory, key):
    from .models import VisualTransition

    history = memory.history.get(key)
    now = timezone.now()
    return (history and history.successes and not history.streak and key not in memory.borrowed
            and key in memory.confirmed and memory.outcomes.get(key) is not False
            and history.verified > now - VisualTransition.FRESH_FOR
            and (not history.expires_at or history.expires_at > now))


def central_matches(session, decision, current):
    from .vmos_panels import BOXES

    key, anchor = session.central_next
    left, top, right, bottom = decision.target_box
    _, y, _, height = BOXES["results"][1]
    return (right - left <= 500 and top*1.2 >= y - height and bottom*1.2 <= y + 2*height
            and contains(decision.target_box, anchor.points) and contains(anchor.target_box, decision.points)
            and central_next(session.memory, current) == session.central_next
            and (session.review_source == "model" or taught_next(session.memory, key)))


def confirm_neutral_next(memory, log, key, source, vector, *, row=None):
    if not memory.signature or not memory.version or key[0] != memory._scopes(NEUTRAL_NEXT)[1]:
        return
    if source == "model" and any(vector):
        if row:
            memory._store_edge(key, row)
        memory._record(key, vector, None)
        memory.count("neutral_tap_learned")
        kind = "model_verified"
    elif source == "local" and taught_next(memory, key):
        memory.count("neutral_tap_replayed")
        kind = "replay_verified"
    else:
        return
    log.record_reuse(memory, key, kind, "tap")


def next_consensus(matches, shared):
    from .vmos_panels import BOXES

    if not shared:
        return None, "ambiguous"
    labels = {edge["target"] for edge, _, _ in matches}
    if labels - {"次へ", ""}:
        return None, "other_label"
    if "" in labels:
        return None, "blank_label"
    if any(dest != "menu" and not re.fullmatch(r"#[0-9a-f]{23}", dest) for _, _, dest in matches):
        return None, "other_destination"
    _, top, _, height = BOXES["results"][1]
    for edge, point, dest in matches:
        if dest == "menu" and point in shared and top <= point[1]*1.2 < top + height:
            left, _, right, _ = bounds(edge, point)
            if right - left <= 500:
                return (edge, point), None
    return None, "geometry"


def alternate_tap_matches(session, before, current, decision):
    from .visual_memory import menu_vector
    from .vmos_observer import same_menu
    from .vmos_panels import BOXES, reward_panel, seen

    edge, point = session.alternate_next
    left, top, right, bottom = decision.target_box
    _, y, _, height = BOXES["results"][1]
    if (not contains(decision.target_box, point) or not contains(bounds(edge, point), decision.points)
            or right - left > 500 or top*1.2 < y - height or bottom*1.2 > y + 2*height
            or not y <= decision.points[1]*1.2 < y + height
            or not same_menu(before[120:1176], current[120:1176])
            or not reward_panel(current) or seen(current, "results")):
        return False
    match = alternate_next(session.memory, current)
    if not (match and match[0] is edge and match[1] == point and model_button_matches(before, current, decision)):
        return False
    teacher = session.alternate_teacher
    if teacher:
        local = session.review_source == "local"
        if (session.pending or session.stale_result or session.replay is not None or not session.single_battle
                or not (left >= 500 if point[0] >= 500 else right <= 500)
                or locate(cv.cvtColor(current, cv.COLOR_BGR2GRAY), teacher[2]) != point
                or (local and (decision is not session.learned or decision is not teacher[1]
                              or not taught_alternate(session.memory, teacher, current, menu_vector(current))))
                or (not local and decision.state != "results_with_retry")):
            session.alternate_teacher = None
    return session.review_source == "model" or session.alternate_teacher is not None


def central_next_point(point):
    from .vmos_panels import BOXES

    x, y = point
    left, top, width, height = BOXES["results"][1]
    return left <= x*.54 < left+width and top <= y*1.2 < top+height


def neutral_tap_matches(before, current, decision):
    from .vmos_panels import seen

    if not central_next_point(decision.points):
        return False
    if not seen(before, "results") or not seen(current, "results"):
        return False
    return model_button_matches(before, current, decision)


def model_button_matches(before, current, decision):
    button = describe(decision, before)
    return bool(button.get("template") and all(
        locate(cv.cvtColor(image, cv.COLOR_BGR2GRAY), button) == decision.points for image in (before, current)))


def next_page_point(session, image, memory):
    from .menu_session import RESULTS_GOAL, _same_tap
    from .vmos_observer import same_menu
    from .vmos_panels import BOXES, crop, feature, patterns, same, seen

    step = session.pending
    if (image.shape != (1200, 540, 3) or not session.neutral_return or not step or step.source != RESULTS_GOAL or not session.before
            or step.action != "tap" or not step.edge or step.edge.get("target") != "次へ" or step.replay is not None):
        return
    boxes, refs = BOXES["results"], patterns()["results"]
    before = session.before.image
    if same_menu(before, image):
        return
    matched = [same(feature(crop(image, box)), ref) for box, ref in zip(boxes, refs)]
    if matched == [False, True, False] and same_menu(before[800:1176], image[800:1176]) and _same_tap(step, image):
        return step.points
    if (matched != [False, False, False] or not step.edge.get("template") or not central_next_point(step.points)
            or not seen(before, "results") or not same_menu(before[800:1080], image[800:1080])):
        return
    point = locate(cv.cvtColor(image, cv.COLOR_BGR2GRAY), step.edge)
    _, top, _, height = boxes[1]
    if not point or central_next_point(point) or not top <= point[1]*1.2 < top + height:
        return
    anchor = alternate_next(memory, image)
    if (anchor and not central_next_point(anchor[1]) and contains(bounds(*anchor), point)
            and contains(bounds(step.edge, point), anchor[1])):
        return point


def model_tap_matches(before, current, decision, confirmed):
    gray = cv.cvtColor(current, cv.COLOR_BGR2GRAY)
    button = describe(decision, before)
    if not button.get("template") or locate(gray, button) != decision.points:
        return False
    if confirmed:
        return True
    box = decision.win_box
    if not box:
        return False
    center = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    proof = describe(RecoveryDecision("tap", None, None, None, target_box=box, points=center), before)
    return bool(proof.get("template") and locate(gray, proof) == center)


def terminal_tap(session):
    prior = session.pending
    if not prior or not prior.replay or session.learned or session.review_source != "model":
        return
    memory = session.memory
    scope = memory._scopes(RETURN_GOAL)[0]
    now = timezone.now()
    screen = session.frames[-1].image
    gray = cv.cvtColor(screen, cv.COLOR_BGR2GRAY)
    before = cv.cvtColor(session.before.image, cv.COLOR_BGR2GRAY)
    keys = set()
    for key, edge in memory.edges.items():
        if key[0] != scope or not memory._active_edge(RETURN_GOAL, key, now):
            continue
        if locate(gray, edge) and not locate(before, edge):
            keys.add((prior.replay[0], key[1], "tap", "menu"))
    if keys:
        step, _ = memory._match_targets(session.key, screen, (keys,), now)
        if step:
            session.replay = step[-1]
            session.learned = RecoveryDecision("tap", None, None, None, points=step[3])


def remember_return(session, learned, prior):
    left, top, right, bottom = prior.win_box
    x, y = prior.points
    if left <= x <= right and top <= y <= bottom or _same_view(prior.vector, session.vector):
        return
    proof = RecoveryDecision("tap", None, None, None, target_box=prior.win_box,
                             points=((left+right)//2, (top+bottom)//2))
    edge = describe(proof, session.before.image)
    if not edge.get("template"):
        return
    memory = session.memory
    key = (memory._scopes(RETURN_GOAL)[0], learned[1], "victory", "menu")
    memory._store_edge(key, dict(edge, relation="victory", object="menu"))
    memory._record(key, session.vector, None)


def verified_return(session):
    prior = session.pending
    if (not session.win_confirmed or not prior or prior.action != "tap" or not any(session.vector)
            or _same_view(prior.vector, session.vector) or not session.memory.edges):
        return False
    memory = session.memory
    proof_scope = memory._scopes(RETURN_GOAL)[0]
    tap_scope = memory._scopes(prior.source)[0]
    now = timezone.now()
    gray = cv.cvtColor(session.before.image, cv.COLOR_BGR2GRAY)
    for key, proof in memory.edges.items():
        if key[0] != proof_scope or not memory._active_edge(RETURN_GOAL, key, now):
            continue
        if not _same_view(memory.confirmed[key], session.vector):
            continue
        reward = locate(gray, proof)
        if not reward or contains(bounds(proof, reward), prior.points):
            continue
        terminal = (tap_scope, key[1], "tap", "menu")
        if prior.replay == terminal:
            return True
        button = memory.edges.get(terminal)
        if button and button.get("template") and memory._active_edge(prior.source, terminal, now):
            match = locate(gray, button)
            if match and contains(bounds(button, match), prior.points):
                return True
    return False
