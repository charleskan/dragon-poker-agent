"""Inspect the current navigation policy on a retained test image, without acting."""
from collections import Counter

import cv2 as cv
import numpy as np
from django.utils import timezone

from .jev_menu import menu_image
from .menus import normalize
from .targets import match_target
from .visual_memory import Memory, menu_vector
from .vmos_route import V08Route


def replay_frame(job, quest, raw):
    image = menu_image(normalize(cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)))
    vector = menu_vector(image)
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    goals = V08Route.goals(job.detail)
    memory = Memory(job.tenant, {}, quest, goals=goals)
    result = {}
    for goal, name in ((V08Route.loadout_key(job.detail), "private"), (V08Route.shared_key, "shared")):
        step = memory.recommend(goal, vector, screen=image)
        now = timezone.now()
        context = set(memory._context(goal, vector, page=True)[2])
        route = memory._route(goal, context, now)
        candidates = Counter()
        for key, edge in memory.edges.items():
            if not edge.get("template") or not memory._active_edge(goal, key, now):
                continue
            point, reason = match_target(gray, edge)
            if not point and key not in route:
                continue
            label = edge.get("target")
            if label not in ("$event", "$difficulty", "$deck", "$sp"):
                label = "named" if label else "unnamed"
            box = None
            if point:
                h, w = cv.imdecode(np.frombuffer(edge["template"], np.uint8), cv.IMREAD_GRAYSCALE).shape
                x, y = point
                dx, dy = edge["offset"]
                box = (round(x - w*dx/.54), round(y - h*dy/1.2),
                       round(x + w*(1-dx)/.54), round(y + h*(1-dy)/1.2))
            candidates[(label, point, box, reason, key in context, key in route)] += 1
        result[name] = dict(action=step[0] if step else None, point=step[3] if step else None,
                            miss=memory.last_miss, source_count=len(context), route_count=len(route),
                            candidates=[dict(target=t, point=p, box=b, reason=r, source=s, route=g, count=n)
                                        for (t, p, b, r, s, g), n in candidates.most_common(32)])
    return result
