from collections import Counter
from datetime import datetime, timedelta, timezone
import json


_JST = timezone(timedelta(hours=9))
DUNGEON_HINT = (
    "Prefer Dungeon and adventure menus to find selectable difficulties or STP. "
    "Home's Special banners can lead to promotions, rankings or rewards. "
)
_GOAL = (
    "Find special dungeons. " + DUNGEON_HINT +
    "Scroll through all dungeon events and difficulty lists. Never select a level or depart. "
    "Before scrolling or leaving a difficulty page, report every readable visible tier from top to bottom, "
    "including overlaps and rows known from earlier scans. The catalogue merges duplicates. "
    "Use the complete written tier name alone when it identifies the row. "
    "Only for repeated labels without distinct written ranks, append visible star counts and colors. "
    "Never infer a tier from STP. "
    "Keep the full banner title including category across pages of the same event. "
    "Reuse a known title only when the banner matches, never from matching tiers or costs alone. "
    "Read exact game names, end time (Japan), STP and this account's access. Never copy player text. "
    "Save partial rows with null for unread times or costs and unknown for unclear access. "
    "Leave promotions, rankings, rewards and exchanges without a dungeon entrance and skip revisiting them. "
    "Do not revisit for missing metadata. If stuck, change approach. Return home and finish after exploring."
)


def scan_goal(catalogue, seen, feedback, previous_title, listed=()):
    counts = Counter(title for title, _ in catalogue)
    observed = bool(seen)
    if not previous_title and len(counts) == 1:
        previous_title = next(iter(counts))
    progress = {}
    prior = []
    for key, levels in catalogue.items():
        title, until = key
        unread = len(levels.keys() - seen.get(key, set()))
        if key not in seen:
            group = "recheck"
        elif not seen[key]:
            group = "incomplete"
        elif unread:
            group = "partial"
        else:
            group = "reported"
        entry = title
        if title == previous_title or counts[title] > 1 or group == "partial":
            entry = dict(title=title, until=until)
            if group == "partial":
                entry["unreviewed"] = unread
            if title == previous_title:
                entry["levels"] = [name for name in levels if name in seen.get(key, ())]
                if counts[title] == 1:
                    prior = [name for name in levels if name not in seen.get(key, ())]
        progress.setdefault(group, []).append(entry)
    parts = [_GOAL, "Now " + datetime.now(_JST).isoformat(timespec="minutes")]
    if listed:
        unread = {title for (title, _), names in seen.items() if title in listed and not names}
        if unread:
            parts.append("Prioritize listed entrances with no tiers yet: " + json.dumps(sorted(unread), ensure_ascii=False))
        parts.append("Already listed this visit: " + json.dumps(sorted(listed), ensure_ascii=False))
    else:
        parts.append("No titles listed this visit. Batch all visible dungeon titles with your next gesture from the list.")
    if observed:
        parts.append("Resume saved exploration, possibly cached. Reported titles may have unread tiers. "
                     "Prioritize new entries and unread pages. Old rows may be gone. "
                     "Do not revisit a checked page to find old names or satisfy partial counts. "
                     "Once the special dungeon list is exhausted with no remaining "
                     "entrances or pages to check, return home and call finish on the visible home screen "
                     "instead of restarting. Wait through loading. Resume unfinished exploration after accidental returns.")
    elif progress:
        parts.append("All records so far are from earlier scans. Inspect the special dungeon list for new entries before finishing.")
    if prior:
        parts.append("For " + json.dumps(previous_title, ensure_ascii=False) +
                     " reuse these names only for visibly identical tiers. Report only visible rows and read "
                     "current STP and access from the screen. " + json.dumps(prior, ensure_ascii=False))
    if feedback:
        parts.append(feedback)
    if progress:
        parts.append(json.dumps(progress, ensure_ascii=False, separators=(",", ":")))
    return " ".join(parts)
