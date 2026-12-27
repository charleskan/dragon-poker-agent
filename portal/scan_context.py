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
    "Include identifying badges printed beside the name, such as weekday restrictions. Never guess from today's date. "
    "Only for repeated labels without distinct written ranks, append visible star counts and colors. "
    "For star icons write each color followed by ★ and its count in screen order without spaces. "
    "If otherwise identical tiers are distinguished by their banner colors, include each visible banner color in its tier name. "
    "Never infer a tier from STP. "
    "Keep the full banner title including category across pages of the same event. "
    "Reuse a known title only when the banner matches, never from matching tiers or costs alone. "
    "Read exact game names, end time (Japan), STP and this account's access. Never copy player text. "
    "Save partial rows with null for unread times or costs and unknown for unclear access. "
    "Leave promotions, rankings, rewards and exchanges without a dungeon entrance and skip revisiting them. "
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
        progress.setdefault(group, []).append(entry)
    parts = [_GOAL, "Now " + datetime.now(_JST).isoformat(timespec="minutes")]
    if listed:
        missing = {title for (title, _), names in seen.items() if title in listed and not names}
        remaining = missing or set(listed).difference(checked)
        if remaining:
            parts.append("On the list choose an entrance still to check this visit: " + json.dumps(sorted(remaining), ensure_ascii=False))
        else:
            parts.append("All listed entrances checked this visit. Look for new entries further down the list or return home if at the end.")
        parts.append("Already listed this visit: " + json.dumps(sorted(listed), ensure_ascii=False))
    else:
        parts.append("No titles listed this visit. On the dungeon list, report all visible dungeon banners and "
                     "in the same response open one clearly accessible entrance to inspect its tiers. "
                     "Never select a difficulty or depart. If no entrance is clear, keep exploring safely.")
    if checked:
        parts.append("Tiers read this visit: " + json.dumps(sorted(checked), ensure_ascii=False))
    if observed:
        parts.append("Resume saved exploration, possibly cached. Scroll for unread pages before leaving a difficulty list. "
                     "After leaving, do not reopen a checked entrance unless you see evidence of missed rows. "
                     "Old rows may be gone. "
                     "Once the special dungeon list is exhausted with no remaining "
                     "entrances or pages to check, return home and call finish on the visible home screen "
                     "instead of restarting. Wait through loading. Resume unfinished exploration after accidental returns.")
    elif progress:
        parts.append("All records so far are from earlier scans. Check current tiers even for familiar banners.")
    if prior:
        parts.append("For " + json.dumps(previous_title, ensure_ascii=False) +
                     " reuse these names only for visibly identical tiers. Report only visible rows and read "
                     "current STP and access from the screen. " + json.dumps(prior, ensure_ascii=False))
    if feedback:
        parts.append(feedback)
    if progress:
        parts.append(json.dumps(progress, ensure_ascii=False, separators=(",", ":")))
    return " ".join(parts)
