"""Positive win evidence and the observed destination of a confirmed results tap."""
import cv2 as cv
from django.utils import timezone

from drapo.vision_agent import RecoveryDecision
from .targets import describe, locate
from .visual_memory import similar

# Separate scope keeps proof crops out of the pool of tappable targets.
RETURN_GOAL = "results:return-v1"


def _same_view(left, right):
    # A featureless band has undefined cosine even on identical menus.
    return (left == right and any(left)) or similar(left, right)


def terminal_tap(session):
    """Consecutive results can reuse one button. Look for newly visible win evidence."""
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
    """Require an acknowledged replay, independent reward evidence and its learned return."""
    prior = session.pending
    if not prior or not prior.replay or prior.replay[2:] != ("tap", "menu"):
        return False
    memory = session.memory
    key = (memory._scopes(RETURN_GOAL)[0], prior.replay[1], "victory", "menu")
    if not memory._active_edge(RETURN_GOAL, key, timezone.now()):
        return False
    if not _same_view(memory.confirmed[key], session.vector) or _same_view(prior.vector, session.vector):
        return False
    return bool(locate(cv.cvtColor(session.before.image, cv.COLOR_BGR2GRAY), memory.edges[key]))
