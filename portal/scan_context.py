from collections import Counter
from datetime import datetime, timedelta, timezone
import json


_JST = timezone(timedelta(hours=9))
DUNGEON_HINT = (
    "Prefer Dungeon and adventure menus to find selectable difficulties or STP. "
    "Home's Special banners can lead to promotions, rankings or rewards. "
)
_GOAL = (
    "Explore special dungeon events first. " + DUNGEON_HINT +
    "Then check other visible entrances to PvE dungeons whose banner or tab clearly shows a limited-time or named event. "
    "Skip ordinary permanent stages, practice, PvP, shops, exchanges, rankings and reward collection. "
    "Prioritize clearly accessible pending entrances. Then check unread event categories, pages and carousels in screen order. "
    "Scroll through event and difficulty lists. Stop scrolling or cycling when a page repeats. "
    "Skip pages already read this visit unless they lead to accessible pending entrances. "
    "Never select a level or depart. "
    "Before scrolling or leaving a difficulty page, report every readable visible tier from top to bottom, "
    "including overlaps and rows known from earlier scans. The catalogue merges duplicates. "
    "Use the complete written tier name alone when it identifies the row. "
    "Include identifying badges printed beside the name, such as weekday restrictions. Never guess from today's date. "
    "Only for repeated labels without distinct written ranks, append visible star counts and colors. "
    "For star icons write each color followed by ★ and its count in screen order without spaces. "
    "If otherwise identical tiers are distinguished by their banner colors, include each visible banner color in its tier name. "
    "Never infer a tier from STP. "
    "Keep the full banner title including category across pages of the same event. "
    "Reuse a known title only when the banner matches, never from matching tiers or costs alone. "
    "Read exact game names, STP and this account's access. Never copy player text. "
    "Use only an explicit end date and time (Japan). Never compute an end time from a countdown or clock. "
    "Save partial rows with null for unread times or costs and unknown for unclear access. "
    "Leave promotions without a dungeon entrance and skip revisiting them. "
    "Do not revisit for missing metadata. If stuck, change approach. Return home and finish after exploring."
)


def scan_goal(catalogue, seen, feedback, previous_title, listed=(), checked=()):
    counts = Counter(title for title, _ in catalogue)
    observed = bool(seen)
    if not previous_title and len(counts) == 1:
        previous_title = next(iter(counts))
    progress = {}
    prior = []
    for key, levels in catalogue.items():
        title, until = key
        if key not in seen:
            group = "known"
        elif title in listed:
            group = "checked" if title in checked and seen[key] else "pending"
        elif title in checked:
            group = "read_off_list"
        elif not seen[key]:
            group = "incomplete"
        else:
            group = "reported"
        entry = title
        if title == previous_title or counts[title] > 1:
            entry = dict(title=title, until=until)
            if title == previous_title:
                entry["levels"] = [name for name in levels if name in seen.get(key, ())]
                if counts[title] == 1:
                    prior = [name for name in levels if name not in seen.get(key, ())]
                    if prior:
                        entry["prior_names"] = prior
        progress.setdefault(group, []).append(entry)
    parts = [_GOAL, "Japan date " + datetime.now(_JST).date().isoformat()]
    if listed:
        if "pending" in progress:
            parts.append("Open a pending entrance only if clearly accessible. "
                         "If none qualify, skip them and continue exploring or return home to finish.")
        else:
            parts.append("All listed entrances checked this visit. At the end of this list, "
                         "check for unread event categories, pages or carousels.")
    else:
        parts.append("No titles listed this visit. On a dungeon list, report all visible event dungeon banners, familiar or new, "
                     "including those with locked or unclear access, and "
                     "in the same response open one clearly accessible entrance to inspect its tiers. "
                     "Never select a difficulty or depart. If none qualify, continue exploring or return home to finish.")
    if observed:
        parts.append("Resume saved exploration, possibly cached. Scroll for unread pages before leaving a difficulty list. "
                     "After leaving, do not reopen a checked entrance unless you see evidence of missed rows. "
                     "Old rows may be gone. "
                     "When no accessible unread event entrances or pages remain, retrace your route home "
                     "and call finish on the visible home screen "
                     "instead of restarting. Wait through loading. Resume unfinished exploration after accidental returns.")
    elif progress:
        parts.append("All records so far are from earlier scans. Check current tiers even for familiar banners.")
    if prior:
        parts.append("Reuse prior_names only for visibly identical tiers. Read current STP and access from the screen.")
    if feedback:
        parts.append(feedback)
    if progress:
        parts.append(json.dumps(progress, ensure_ascii=False, separators=(",", ":")))
    return " ".join(parts)
