"""Web resources and permission-scoped, versioned game-account operations."""

from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils.crypto import salted_hmac

from scripts.dashboard import catalogue, cents
from .accounts import allowed, audit, tenant_for, text, visible
from .game import modes, record, value, strategies
from .http import Problem, api, error
from .jobs import catalogue_for, job_info, validate_choice
from .models import Job, Tenant

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {
    "index.html": (STATIC / "index.html", "text/html"),
    "style.css": (STATIC / "style.css", "text/css"),
    "app.js": (STATIC / "app.js", "text/javascript"),
    "icons.js": (STATIC / "icons.js", "text/javascript"),
    "scenes.js": (settings.BASE_DIR / "desktop/scenes.js", "text/javascript"),
    "mark.svg": (STATIC / "mark.svg", "image/svg+xml"),
}


def asset(request, name="index.html"):
    if request.method not in ("GET", "HEAD") or name not in ASSETS:
        return error("找不到網頁。", 404)
    path, mime = ASSETS[name]
    return HttpResponse(path.read_bytes(), content_type=mime + "; charset=utf-8")


def proof(challenge):
    return salted_hmac("drapo.readiness", challenge, algorithm="sha256").hexdigest()


@api(public=True)
def health(request):
    # The local launcher verifies which instance owns the port before opening
    # a private first-login link. Distinct HMAC domains for all service keys.
    return {"proof": proof(request.GET.get("challenge", "")[:64])}


def check_version(t, revision):
    if type(revision) != int or revision != t.revision:
        raise Problem("資料已更新，請重新核對這個租戶。", 409)
    if t.jobs.filter(active=True).exists():
        raise Problem("此租戶有工作執行中，請等候完成。", 409)


def compact(t, user):
    p = t.profile
    phone = {k: t.phone_state[k] for k in ("state", "time") if k in t.phone_state}
    result = dict(
        id=str(t.pk),
        name=t.name,
        character=t.character,
        enabled=t.enabled,
        linked=bool(t.signature and t.device and t.label and not t.reserved),
        provider=t.provider,
        reserved=t.reserved,
        moving=bool(t.handover.get("previous")),
        canLink=bool(t.reserved and t.enrollee_id == user.pk and allowed(user, t)),
        canOperate=allowed(user, t),
        revision=t.revision,
        limit=t.limit,
        phone=phone,
        **{k: value(p, k) for k in ("level", "stp", "capacity", "stones")},
    )
    if t.cloud_setup and (user.is_superuser or result["canLink"]):
        result["cloudSetup"] = t.cloud_setup
        result["managedPlay"] = t.managed_play
        if user.is_superuser:
            result["setupLabel"] = t.label
    if t.provider == "vmos":
        lease = t.handover.get("vmos", {})
        result["leaseUntil"] = lease.get("expires")
        if user.is_superuser or result["canLink"]:
            result["vmosSetup"] = t.vmos_setup
            result["canTransfer"] = bool(t.vmos_setup and not lease.get("imported") and not lease.get("transfer_sent"))
            result["canDownload"] = bool(t.vmos_setup and not lease.get("imported") and not lease.get("download_sent"))
            result["setupLabel"] = t.label
    if user.is_superuser:
        result["canSwitchVmos"] = settings.CLOUD and t.can_switch_vmos
        result["checkOldPhone"] = settings.CLOUD and t.check_old_phone
        result["deviceLabel"] = t.label
        result["canRelease"] = t.can_release
        result["enrollee"] = t.enrollee_id
        deck = value(p, "deck") or {}
        sp = value(p, "sp") or {}
        cards = deck.get("slots", [])
        # The multi-account view only needs text. Keep card images in detail.
        result["loadout"] = {
            "deck": deck.get("index"),
            "named": sum(bool(card.get("name")) for card in cards),
            "review": sum(bool(card.get("review")) for card in cards),
            "ace": cards[0].get("name") if cards else None,
            "sp": sp.get("index"),
            "skills": [s.get("name") for s in sp.get("slots", [])],
            "stpAt": p.get("stp", {}).get("at"),
            "beforeBattle": p.get("stp", {}).get("beforeBattle", False),
        }
    return result


@api()
def games(request):
    if settings.CLOUD:
        from .dispatch import check_heartbeat
        check_heartbeat()
    user = request.user
    rows = list(visible(user))
    work = {j.tenant_id: j for j in Job.objects.filter(tenant_id__in=[t.pk for t in rows], active=True)}
    games = []
    for t in rows:
        job = work.get(t.pk)
        row = dict(compact(t, user), busy=job.action if job else None)
        if job:
            row["work"] = {
                "phase": job.detail.get("phase", "check"),
                "stopping": job.stop,
                "done": job.detail.get("done", 0),
                "count": job.detail.get("count"),
            }
            if user.is_superuser and job.action == "link" and job.detail.get("playStep"):
                row["work"]["playStep"] = job.detail["playStep"]
        games.append(row)
    result = {"games": games}
    if user.is_superuser:
        latest = max(
            (t.phone_state for t in rows if cents(t.phone_state.get("balance")) is not None),
            key=lambda state: state.get("time", ""),
            default={},
        )
        result["billing"] = {"balance": latest.get("balance"), "time": latest.get("time")}
    return result


def preferences(t):
    prefs = t.preferences
    choices = modes(t.profile)
    return dict(
        id=prefs.get("id", "grass"),
        count=max(1, min(t.limit, prefs.get("count", 1))),
        sp=prefs.get("sp") if prefs.get("sp") in choices else "off",
    )


@api()
def detail(request, tid):
    from . import recovery

    t = tenant_for(request, tid)
    admin = request.user.is_superuser
    can_diagnose = admin and settings.LOCAL and recovery.executable() is not None
    recent = list(t.jobs.all()[:41])
    active = next((j for j in recent if j.active), None)
    history = [job_info(j, admin) for j in recent if not j.active][:40]
    quests = catalogue_for(t)
    prefs = preferences(t)
    saved = quests.get(prefs["id"])
    if not saved or saved.expired() or saved.unlock:
        # A different event must never inherit a saved route, budget or SP strategy.
        # Preserve the stored preference in case a later scan can resolve it.
        prefs = dict(id=None, count=1, sp="off")
    return dict(
        compact(t, request.user),
        profile=t.profile,
        modes=modes(t.profile),
        strategies=strategies(t.profile),
        prefs=prefs,
        catalogue=catalogue(quests),
        activities=t.activities,
        router=({"engine": "worker", "codex": False, "defaultCodex": False,
                 "verified": t.transitions.count()} if settings.CLOUD else
                {"engine": "local", "codex": can_diagnose, "defaultCodex": can_diagnose and t.original}),
        active=job_info(active, admin),
        history=history,
    )


@api()
def progress(request, tid):
    if settings.CLOUD:
        from .dispatch import check_heartbeat
        check_heartbeat()
    t = tenant_for(request, tid)
    latest = t.jobs.first()
    return dict(
        revision=t.revision,
        **({"leaseUntil": t.handover.get("vmos", {}).get("expires"),
            "vmosSetup": t.vmos_setup} if t.provider == "vmos" and request.user.is_superuser else {}),
        canOperate=allowed(request.user, t),
        phone={k: t.phone_state[k] for k in ("state", "time") if k in t.phone_state},
        last=str(latest.pk) if latest else None,
        active=job_info(latest, request.user.is_superuser) if latest and latest.active else None,
    )


@api(admin=True)
def recoveries(request, tid):
    from itertools import islice
    from drapo.agent_trace import NAME, records

    t = tenant_for(request, tid)
    before = request.GET.get("before")
    job = request.GET.get("job")
    if before is not None and not NAME.fullmatch(before):
        raise Problem("無效的分頁位置。")
    if job is not None:
        try:
            job = UUID(job)
        except ValueError:
            raise Problem("無效的工作編號。") from None
        if not t.jobs.filter(pk=job).exists():
            raise Problem("找不到這項工作。", 404)
    items = list(islice(records(t.folder / "recovery", job=job, before=before), 21))
    # Job ownership is checked even if the directory contains a misplaced log.
    owned = {
        str(pk)
        for pk in t.jobs.filter(pk__in=[data["job"] for _, data in items]).values_list("pk", flat=True)
    }
    return {
        "cases": [data for _, data in items[:20] if data["job"] in owned],
        "cursor": items[19][0] if len(items) > 20 else None,
    }


@api("POST")
def save_choices(request, tid):
    with transaction.atomic():
        t = tenant_for(request, tid, operate=True)
        check_version(t, request.data.get("revision"))
        t.preferences = validate_choice(t, request.data, live=False)
        t.revision += 1
        t.save(update_fields=["preferences", "revision"])
        audit(request.user, "儲存刷關設定", t, t.preferences["id"])
    return {"revision": t.revision, "prefs": t.preferences}


@api("POST", admin=True)
def save_game(request):
    d = request.data
    if set(d) - {"id", "revision", "name", "character", "enabled", "limit"}:
        raise Problem("租戶設定欄位不正確。")
    name = text(d.get("name"))
    character = text(d.get("character"), 32)
    limit = d.get("limit")
    if type(limit) != int or not 1 <= limit <= 20 or type(d.get("enabled")) != bool:
        raise Problem("請指定啟用狀態及 1 至 20 輪的上限。")
    with transaction.atomic():
        if d.get("id") is not None:
            try:
                tid = UUID(str(d["id"]))
            except ValueError:
                raise Problem("請核對租戶。") from None
            t = tenant_for(request, tid)
            check_version(t, d.get("revision"))
            if t.signature and t.character != character:
                raise Problem("已綁定角色，不能更改名稱。", 409)
            if t.character != character:
                # No history, settings or screenshots carry over to a new character.
                raise Problem("請為不同角色建立新租戶，原有資料會保留。", 409)
            t.revision += 1
            event = "修改租戶"
        else:
            t = Tenant(character=character)
            event = "建立租戶"
        t.name = name
        t.enabled = d["enabled"]
        t.limit = limit
        t.preferences = preferences(t)
        t.save()
        audit(request.user, event, t, "啟用" if t.enabled else "停用")
    return compact(t, request.user)


NUMERIC = (
    "level",
    "stp",
    "capacity",
    "gold",
    "stones",
    "paidStones",
    "power",
    "bag",
    "bagLimit",
    "hp",
    "maxHp",
    "exp",
    "nextExp",
    "materials",
)


def manual_cards(kind, raw):
    count = 13 if kind == "deck" else 5
    if (
        type(raw) != dict
        or type(raw.get("index")) != int
        or not 1 <= raw["index"] <= 5
        or type(raw.get("slots")) != list
        or len(raw["slots"]) != count
    ):
        raise Problem(f"請選第 1 至 5 組，並核對 {count} 個位置。")
    slots = []
    for i, v in enumerate(raw["slots"]):
        label = text(v, 40) if v not in ("", None) else None
        if kind == "deck":
            slots.append(dict(slot=i, name=label))
        else:
            slots.append(dict(slot=i + 1, name=label, id="empty" if label == "未裝備" else "unknown"))
    return dict(index=raw["index"], slots=slots)


@api("POST")
def manual(request, tid):
    with transaction.atomic():
        t = tenant_for(request, tid, operate=True)
        check_version(t, request.data.get("revision"))
        if t.signature or t.device or t.reserved:
            raise Problem("已綁定角色請同步手機或匯入截圖。", 409)
        raw = request.data.get("values")
        if type(raw) != dict or not raw or set(raw) - set(NUMERIC) - {"deck", "sp"}:
            raise Problem("請提供至少一項遊戲數值。")
        updates = {}
        profile = dict(t.profile)
        for k, v in raw.items():
            if v is None:
                profile.pop(k, None)
            elif k in ("deck", "sp"):
                updates[k] = manual_cards(k, v)
            elif type(v) == int and 0 <= v <= 99_999_999:
                updates[k] = v
            else:
                raise Problem("遊戲數值需為零或正整數，最多八位。")
        profile = record(profile, updates, "manual")
        for a, b in (("paidStones", "stones"), ("hp", "maxHp"), ("exp", "nextExp")):
            if (
                value(profile, a) is not None
                and value(profile, b) is not None
                and value(profile, a) > value(profile, b)
            ):
                raise Problem("請檢查有償龍石、HP 或經驗值的上限。")
        t.profile = profile
        t.revision += 1
        t.save(update_fields=["profile", "revision"])
        audit(request.user, "手動更新遊戲資料", t)
    return {"revision": t.revision}
