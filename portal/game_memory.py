"""Shared VMOS knowledge. Read once per build, merge verified observations at job end."""
from datetime import timedelta
from hashlib import sha256
import os

from django.db import connection
from django.db.models import Q
from django.utils import timezone

from .models import Knowledge, StageKnowledge, VisualTransition


_migrated = False


def hints_enabled():
    return os.getenv("DRAPO_MENU_MEMORY") != "off"


def ready():
    # The worker revision may start before the web revision migrates the database.
    global _migrated
    if not _migrated:
        table = Knowledge._meta.db_table
        if table in connection.introspection.table_names():
            with connection.cursor() as cursor:
                _migrated = any(c.name == "variation" for c in connection.introspection.get_table_description(cursor, table))
    return _migrated


def game_version(tenant):
    """A pinned rental may still be on the preceding release."""
    lease = tenant.handover.get("vmos", {})
    code = lease.get("installed_code", lease.get("version_code"))
    return str(code) if type(code) is int and code > 0 else ""


def stage_key(quest):
    # Scan keys include price and row, both of which can change for the same stage.
    end = int(quest.until.timestamp()) if quest.until else ""
    return sha256(f"{quest.jp}\0{quest.difficulty}\0{end}".encode()).hexdigest()


def menu_hints(version):
    from .visual_memory import PAGES, _MENU_ACTIONS

    pages = (PAGES.keys() | {"areas"}) - {"unknown"}
    rows = VisualTransition.active(None, version=version)
    destinations = {}
    for cue, action, target in rows.values_list("cue", "action", "successor").distinct():
        if action in _MENU_ACTIONS and cue in pages and target in pages:
            destinations.setdefault((cue, action), set()).add(target)
    hints = {}
    for (cue, action), choices in sorted(destinations.items()):
        if len(choices) == 1:
            hints.setdefault(action, []).append(f"{cue} -> {next(iter(choices))}")
    return {action: ", ".join(paths) for action, paths in hints.items()}


class GameMemory:
    """No database access from the screen or action loop."""

    def __init__(self, memory):
        self.version = memory.version
        self.hints = menu_hints(self.version)
        self.observation = None
        self.flushed = False
        self.prior = None
        if self.version and memory.quest and not memory.quest.expired():
            self.prior = StageKnowledge.objects.filter(
                game_version=self.version, stage=stage_key(memory.quest)).first()

    def hint(self, action):
        return self.hints.get(action, "") if hints_enabled() else ""

    def dispute(self, quest, observed):
        # One unexpected OCR reading can flag a conflict but cannot set a price.
        self.observation = (quest, observed, False)

    def confirm(self, quest):
        """Both local frames already match the requested price. Never substitute another."""
        if quest.expired():
            return False
        self.observation = (quest, quest.stp, True)
        return not self.prior or not self.prior.stp or quest.stp in (self.prior.stp, self.prior.pending_stp)

    def flush(self, activities):
        from .cloud_vision import event_quests

        if not self.version or self.flushed:
            return
        # Count each stage at most once per job, even after repeated runs or scrolling.
        stages = {}
        for quest in event_quests(activities, vmos=bool(activities and activities.get("build"))):
            key = stage_key(quest)
            if key in stages and stages[key][1] != quest.stp:
                stages[key] = (quest, None, False)
            else:
                stages[key] = (quest, quest.stp, True)
        if self.observation:
            stages[stage_key(self.observation[0])] = self.observation
        for key, (quest, cost, verified) in stages.items():
            if not cost or quest.expired():
                continue
            # The dispatch lock serializes job completions, including shared phones.
            row, created = StageKnowledge.objects.get_or_create(
                game_version=self.version, stage=key,
                defaults=dict(expires_at=quest.until, stp=cost if verified else None,
                              pending_stp=None if verified else cost))
            if created:
                continue
            if verified and (not row.stp or cost in (row.stp, row.pending_stp)):
                row.stp, row.pending_stp = cost, None
            elif cost != row.stp:
                row.pending_stp = cost
            else:
                continue
            row.save()
        self.flushed = True


def finish_memory(runner, result):
    memory = getattr(runner, "memory", None)
    if not memory or result not in ("success", "incomplete") or runner.stop.is_set():
        return
    memory.flush()
    if game := getattr(memory, "game", None):
        game.flush(runner.activities if result == "success" else None)


def purge_expired(now):
    from . import visual_memory

    visual_memory.purge_expired(now)
    StageKnowledge.objects.filter(
        Q(expires_at__lte=now) | Q(updated__lte=now - timedelta(days=90))
    ).delete()
