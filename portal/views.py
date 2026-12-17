"""Web resources and permission-scoped, versioned game-account operations."""

from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from django.http import HttpResponse
from django.utils.crypto import salted_hmac

from scripts.dashboard import catalogue, cents
from .accounts import allowed, audit, auth_state, can_remove_tenant, tenant_for, text, visible
from .audience import PHASES
from .game import modes, record, value, strategies
from .http import Problem, api, error
from .jobs import catalogue_for, job_info, validate_choice
from .models import Job, MasterImage, Membership, Tenant

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {
    "index.html": (STATIC / "index.html", "text/html"),
    "style.css": (STATIC / "style.css", "text/css"),
    "app.js": (STATIC / "app.js", "text/javascript"),
    "icons.js": (STATIC / "icons.js", "text/javascript"),
    "admin.js": (STATIC / "admin.js", "text/javascript"),
    "views.js": (STATIC / "views.js", "text/javascript"),
    "hero.webp": (STATIC / "hero.webp", "image/webp"),
    "hero-hd.webp": (STATIC / "hero-hd.webp", "image/webp"),
    "hero-playing.webp": (STATIC / "hero-playing.webp", "image/webp"),
    "scenes.js": (settings.BASE_DIR / "desktop/scenes.js", "text/javascript"),
    "mark.svg": (STATIC / "mark.svg", "image/svg+xml"),
}


def asset(request, name="index.html"):
    if request.method not in ("GET", "HEAD") or name not in ASSETS:
        return error("找不到網頁。", 404)
    path, mime = ASSETS[name]
    if mime.startswith("text/"):
        mime += "; charset=utf-8"
    return HttpResponse(path.read_bytes(), content_type=mime)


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
    if t.removing or t.jobs.filter(active=True).exists():
        raise Problem("此租戶有工作執行中，請等候完成。", 409)


STATS = ("level", "stp", "capacity", "stones")


def _projection(user, *, latest=False):
    """One permissions-aware query for all cards, independent of tenant count."""
    rows = visible(user)
    if not user.is_superuser:
        access = Membership.objects.filter(tenant_id=OuterRef("pk"), user=user, operate=True)
        rows = rows.annotate(_operator_membership_id=Subquery(access.values("pk")[:1]))
    if settings.CLOUD:
        links = Job.objects.filter(tenant_id=OuterRef("pk"), action="link", result="success")
        rows = rows.annotate(_last_binder=Subquery(links.values("actor_id")[:1]))
    if latest:
        jobs = Job.objects.filter(tenant_id=OuterRef("pk"))
        rows = rows.annotate(_last=Subquery(jobs.values("pk")[:1])).defer("activities", "preferences")
        # Don't read and decode every card thumbnail on each battle update.
        if not user.is_superuser:
            rows = rows.defer("profile").annotate(**{
                "_stat_" + key: F("profile__" + key + "__value") for key in STATS
            })
    return rows


def _can_operate(t, user):
    if user.is_superuser:
        return t.enabled
    if t.owner_id:
        return t.enabled and t.owner_id == user.pk
    if hasattr(t, "_operator_membership_id"):
        return bool(t.enabled and t._operator_membership_id)
    return allowed(user, t)


def _binding(t, user, current_job=None):
    removing = t.removing
    can = not removing and _can_operate(t, user)
    if settings.CLOUD and t.provider == "vmos":
        from .vmos_access import can_link
        can_link_now = can and can_link(user, t, current_job=current_job)
    else:
        can_link_now = bool(can and t.reserved and t.enrollee_id == user.pk
                            and (user.is_superuser or not settings.CLOUD))
    result = {"canOperate": can, "canLink": can_link_now}
    if can_remove_tenant(user, t):
        result.update(canRemoveTenant=True, removing=removing)
    elif removing and not t.owner_id:
        result["removing"] = True
    if settings.CLOUD and t.provider == "vmos" and t.signature and t.device and not t.pool and not t.reserved:
        result["canAutomate"] = bool(can and not t.original and getattr(t, "_last_binder", None) == user.pk)
    if t.pool:
        from .pool import operator
        owner = operator(t, user)
        result.update(personal=bool(t.owner_id), saved=bool(t.pool.get("saved")),
                      selfService=bool(t.pool.get("automatic")))
        if owner:
            result["removing"] = removing
            if not removing:
                result["poolConsent"] = t.pool["grant"]
        result.update(pooled=True, paused=t.pool["paused"], poolOwner=owner,
                      canOperate=can and owner and not t.pool["paused"])
    if t.provider == "vmos":
        lease = t.handover.get("vmos", {})
        result["canTransfer"] = bool(can_link_now and not lease.get("imported") and not lease.get("transfer_sent"))
        if user.is_superuser:
            result.update(leaseUntil=lease.get("expires"), vmosSetup=t.vmos_setup,
                          canDownload=bool(t.vmos_setup and not lease.get("imported") and not lease.get("download_sent")))
    return result


def _phone(t):
    return {k: t.phone_state[k] for k in ("state", "time") if k in t.phone_state}


def compact(t, user, current_job=None):
    summary = hasattr(t, "_stat_level")
    stats = {k: getattr(t, "_stat_" + k) if summary else value(t.profile, k) for k in STATS}
    result = dict(
        id=str(t.pk), name=t.alias or (t.name if user.is_superuser or not settings.CLOUD else t.character),
        character=t.display_character, enabled=t.enabled,
        linked=bool(t.signature and (t.pool.get("bound") or t.device and t.label) and not t.reserved),
        reserved=t.reserved, moving=bool(t.handover.get("previous")),
        revision=t.revision, limit=t.limit,
        **_binding(t, user, current_job),
        **stats,
    )
    if user.is_superuser or not settings.CLOUD:
        result.update(phone=_phone(t), provider=t.provider)
        if t.cloud_setup and (user.is_superuser or result["canLink"]):
            result.update(cloudSetup=t.cloud_setup, managedPlay=t.managed_play)
        if user.is_superuser and (t.cloud_setup or t.provider == "vmos"):
            result["setupLabel"] = t.label
    if user.is_superuser:
        result["canSwitchVmos"] = settings.CLOUD and not t.removing and t.can_switch_vmos
        result["checkOldPhone"] = settings.CLOUD and t.check_old_phone
        result["deviceLabel"] = t.label
        result["canRelease"] = not t.removing and t.can_release
        result["enrollee"] = t.enrollee_id
        lease = t.handover.get("vmos", {})
        result["grantUntil"] = (lease.get("grant", {}).get("until")
                                if not lease.get("submitted") else None)
        p = t.profile
        deck = value(p, "deck") or {}
        sp = value(p, "sp") or {}
        cards = deck.get("slots", [])
        result["loadout"] = {
            "deck": deck.get("index"), "named": sum(bool(card.get("name")) for card in cards),
            "review": sum(bool(card.get("review")) for card in cards),
            "ace": cards[0].get("name") if cards else None,
            "sp": sp.get("index"), "skills": [s.get("name") for s in sp.get("slots", [])],
            "stpAt": p.get("stp", {}).get("at"), "beforeBattle": p.get("stp", {}).get("beforeBattle", False),
        }
    return result


def _cards(user, *, latest=False):
    rows = list(_projection(user, latest=latest))
    if not user.is_superuser and any("grant" in t.handover.get("vmos", {}) for t in rows):
        admins = set(User.objects.filter(is_active=True, is_superuser=True).values_list("pk", flat=True))
        for tenant in rows:
            tenant._active_admin_ids = admins
    # Never read encrypted handoff data (Job.options) for cards, streams or history.
    work = {j.tenant_id: j for j in Job.objects.filter(
        tenant_id__in=[t.pk for t in rows], active=True).defer("options")}
    cards = []
    for t in rows:
        job = work.get(t.pk)
        row = dict(compact(t, user, job), busy=job.action if job else None)
        if job:
            phase = job.detail.get("phase", "check")
            if settings.CLOUD and not user.is_superuser:
                phase = PHASES.get(phase, phase)
            row["work"] = {
                "phase": phase, "stopping": job.stop, "done": job.detail.get("done", 0),
                "count": job.detail.get("count"),
            }
            if user.is_superuser and job.action == "link" and job.detail.get("playStep"):
                row["work"]["playStep"] = job.detail["playStep"]
        cards.append(row)
    result = {"games": cards}
    if user.is_superuser:
        recent = max(
            (t.phone_state for t in rows if cents(t.phone_state.get("balance")) is not None),
            key=lambda state: state.get("time", ""), default={},
        )
        result["billing"] = {"balance": recent.get("balance"), "time": recent.get("time")}
    return result, rows, work


def _check_worker():
    if settings.CLOUD:
        from .dispatch import check_heartbeat
        check_heartbeat()


@api()
def games(request):
    _check_worker()
    return _cards(request.user)[0]


def preferences(t):
    prefs = t.preferences
    choices = modes(t.profile)
    return dict(
        id=prefs.get("id", "grass"),
        count=max(1, min(t.limit, prefs.get("count", 1))),
        sp=prefs.get("sp") if prefs.get("sp") in choices else "off",
    )


def _detail(t, user):
    from . import recovery

    admin = user.is_superuser
    can_diagnose = admin and settings.LOCAL and recovery.executable() is not None
    recent = list(t.jobs.defer("options")[:41])
    active = next((j for j in recent if j.active), None)
    history = [job_info(j, admin) for j in recent if not j.active][:40]
    quests = catalogue_for(t)
    prefs = preferences(t)
    saved = quests.get(prefs["id"])
    if not saved or saved.expired() or saved.unlock:
        prefs = dict(id=None, count=1, sp="off")
    result = dict(
        compact(t, user, active), profile=t.profile,
        modes=modes(t.profile), strategies=strategies(t.profile), prefs=prefs,
        catalogue=catalogue(quests), activities=t.activities,
        active=job_info(active, admin), history=history,
    )
    # Offer a shortcut only to the saver, while they still own both accounts.
    # Job history shared with viewers never includes the internal duplicate reference.
    if settings.CLOUD and not active and result.get("poolOwner") and t.owner_id == user.pk and recent:
        last = recent[0]
        target = last.detail.get("duplicateTenant")
        if (last.action == "credentials" and last.actor_id == user.pk and last.result == "incomplete"
                and target and Tenant.objects.filter(pk=target, enabled=True, owner=user, provider="vmos",
                                                      handover__pool__owner=user.pk,
                                                      handover__pool__saved=True).exists()):
            history[0]["duplicateAccount"] = target
    if settings.CLOUD and t.pool.get("paused") and not active and result.get("poolOwner"):
        from .pool import retry_slot
        result["recoverable"] = bool(retry_slot(t, user))
    if not settings.CLOUD:
        result["router"] = {"engine": "local", "codex": can_diagnose,
                            "defaultCodex": can_diagnose and t.original}
    elif admin:
        result["router"] = {"engine": "worker", "codex": False, "defaultCodex": False,
                            "verified": t.transitions.count()}
    return result


def _selected(rows, game):
    return next((t for t in rows if str(t.pk) == str(game)), None)


def _one(user, tid):
    t = _projection(user).filter(pk=tid).first()
    if t is None:
        raise Problem("找不到此遊戲帳號。", 404)
    return t


@api()
def detail(request, tid):
    return _detail(_one(request.user, tid), request.user)


@api(public=True)
def console(request):
    """Hydrate an authorized console in one request, even on a deep link."""
    data = dict(auth_state(request), cloud=settings.CLOUD)
    if not request.user.is_authenticated:
        return data
    _check_worker()
    if request.user.is_superuser:
        data["mcpEndpoint"] = settings.ORIGIN + "/mcp"
    listing, rows, _ = _cards(request.user)
    t = (_selected(rows, request.GET.get("game")) or next((t for t in rows if t.enabled), None)
         or next(iter(rows), None))
    data.update(listing, updateRequired=settings.CLOUD and MasterImage.blocked(),
                detail=_detail(t, request.user) if t else None)
    return data


def _progress(t, user, job, last):
    data = dict(revision=t.revision, **_binding(t, user, job),
                last=str(last) if last else None, active=job_info(job, user.is_superuser))
    if not settings.CLOUD or user.is_superuser:
        data["phone"] = _phone(t)
    return data


@api()
def progress(request, tid):
    _check_worker()
    t = _one(request.user, tid)
    latest = t.jobs.defer("options").first()
    return _progress(t, request.user, latest if latest and latest.active else None,
                     latest.pk if latest else None)


def snapshot(user, game):
    """Fresh authorization projection. No stored raw job event is ever an SSE message."""
    listing, rows, work = _cards(user, latest=True)
    t = _selected(rows, game)
    job = work.get(t.pk) if t else None
    data = dict(updateRequired=settings.CLOUD and MasterImage.blocked(),
                games=listing["games"], selected=str(t.pk) if t else None,
                progress=_progress(t, user, job, job.pk if job else t._last) if t else None)
    return data, [row.pk for row in rows]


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
            if t.owner_id:
                raise Problem("個人遊戲帳號由持有人編輯。", 403)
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
