"""Initialize the private web database from the original test account once."""

from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
import json

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.contrib.sessions.models import Session
from django.utils import timezone as clock

from scripts.dashboard import Panel
from scripts.play_session import LABEL
from .accounts import issue, audit
from .game import SAMPLES, sample, observe, record, modes
from .identity import Identity
from .models import Tenant, Job, Ticket


def seed_original():
    path = Path("private/probe.json")
    if not path.is_file() or Tenant.objects.filter(original=True).exists():
        return
    device = json.loads(path.read_text())["name"]
    if not isinstance(device, str) or not device or Tenant.objects.filter(device=device).exists():
        return
    identity = Identity.sora()
    profile = {}
    if (SAMPLES / "home.png").exists():
        # No network or live lease at first launch.
        at = datetime.fromtimestamp((SAMPLES / "home.png").stat().st_mtime, timezone.utc).isoformat(
            timespec="seconds"
        )
        try:
            readings = observe(
                [sample(n) for n in ("home", "main", "deck2", "deck3", "spLatest")], identity
            )
        except (OSError, ValueError):
            print("沒有讀到完整的實機紀錄，可在網頁同步角色。", flush=True)
        else:
            profile = record({}, readings, "record", at)
    legacy = Panel(lambda _: None)
    with transaction.atomic():
        t = Tenant.objects.create(
            name="PvE 01",
            character="Sora",
            original=True,
            device=device,
            label=LABEL,
            signature=identity.raw,
            profile=profile,
            preferences=dict(
                id="green", sp="absolute" if "absolute" in modes(profile) else "off", count=1
            ),
            phone_state=legacy.device,
        )
        for summary in legacy.history:
            mode = summary.get("mode")
            if mode not in ("preview", "run") or summary.get("result") not in (
                "success",
                "error",
                "stopped",
                "incomplete",
            ):
                continue
            try:
                at = datetime.fromisoformat(summary["started"])
            except (TypeError, ValueError, KeyError):
                continue
            if at.tzinfo is None:
                continue
            key = uuid5(NAMESPACE_URL, "drapo/legacy/" + at.isoformat())
            Job.objects.get_or_create(
                tenant=t,
                request_key=key,
                defaults=dict(
                    active=False,
                    action=mode,
                    result=summary["result"],
                    created=at,
                    detail={**summary, "legacy": True},
                ),
            )


def load_recorded_menu():
    """Bootstrap this one test role only. The timestamp is the capture's, never today's."""
    from drapo.discovery import listing, compile_menu, candidate, snapshot
    from drapo.quests import ROOT, read
    from drapo.registration import recognize
    from drapo.route import known_route
    from .identity import NAME

    t = Tenant.objects.filter(original=True).first()
    if not t or t.activities or not t.signature or t.jobs.filter(active=True).exists():
        return
    try:
        paths = [ROOT / ("event/" + name + ".png") for name in ("list", "info", "levels")]
        at = datetime.fromtimestamp(paths[0].stat().st_mtime, timezone.utc)
        identity = Identity(t.signature)
        images = [read(path) for path in paths]
        if not all(identity.owns(im) for im in images):
            return
        rows = [recognize(im) for im in images]
        items = listing(rows[0], at)
        base = known_route("private/pve", "local")
        for i, item in enumerate(items):
            if candidate(items, item) and any(item["title"] in r["text"] for r in rows[1]):
                items[i] = compile_menu(
                    item,
                    images,
                    rows,
                    identity=identity,
                    base=base,
                    folder=t.folder / "scans",
                    now=at,
                    role_box=NAME,
                )
        if not items:
            return
        t.activities = snapshot(items, source="record", at=at.isoformat(timespec="seconds"))
        t.revision += 1
        t.save(update_fields=["activities", "revision"])
    except (OSError, ValueError):
        print("未能讀取先前的活動紀錄，可在網頁同步角色。", flush=True)


def initialize():
    Session.objects.filter(expire_date__lt=clock.now()).delete()
    Ticket.objects.filter(expires__lt=clock.now()).delete()
    if not User.objects.exists() and settings.LOCAL:
        owner = User.objects.create_superuser(username="admin", password=None)
        audit(owner, "建立本機管理員")
    if not User.objects.filter(is_active=True, is_superuser=True).exists():
        raise RuntimeError("請在本機先用 manage.py createsuperuser 建立管理員。")
    seed_original()
    load_recorded_menu()


def local_start():
    """Only the Mac launcher may bootstrap its first local owner, never HTTP."""
    if not settings.LOCAL:
        return settings.ORIGIN + "/"
    with transaction.atomic():
        owner = (
            User.objects.filter(is_superuser=True, is_active=True, username="admin")
            .order_by("pk")
            .first()
        )
        if (
            owner
            and owner.pk == 1
            and not owner.has_usable_password()
            and not User.objects.exclude(pk=owner.pk).filter(is_superuser=True, is_active=True).exists()
        ):
            return settings.ORIGIN + "/#setup=" + issue(owner, bootstrap=True)
    return settings.ORIGIN + "/"
