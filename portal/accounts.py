"""Local first launch, single-use invitations and explicit tenant memberships."""

from datetime import timedelta
import hashlib
import re
import secrets

from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .http import Problem, api
from .models import Audit, Job, Membership, Tenant, Ticket, Throttle


def text(value, max_length=48):
    if (
        type(value) != str
        or not value.strip()
        or len(value.strip()) > max_length
        or not value.strip().isprintable()
    ):
        raise Problem("請檢查名稱及長度。")
    return value.strip()


def audit(user, event, tenant=None, note=""):
    Audit.objects.create(who=user.username, event=event, tenant=tenant, note=note[:140])


def visible(user):
    rows = Tenant.objects.exclude(handover__has_key="removed")
    if user.is_superuser:
        return rows
    grants = Membership.objects.filter(user=user).values("tenant_id")
    return rows.filter(Q(owner=user) | Q(owner=None, pk__in=grants), enabled=True)


def can_remove_tenant(user, t):
    """Admin authority applies only to legacy cloud roles, including disabled ones."""
    return bool(settings.CLOUD and user.is_active and user.is_superuser and not t.owner_id
                and not t.original and t.provider in ("clousd", "vmos") and not t.handover.get("removed"))


def allowed(user, t):
    return bool(
        t.enabled
        and (user.is_superuser or t.owner_id == user.pk or (
            not t.owner_id and Membership.objects.filter(user=user, tenant=t, operate=True).exists()))
    )


def tenant_for(request, tid, *, operate=False):
    qs = visible(request.user)
    if connection.in_atomic_block:
        qs = qs.select_for_update(of=("self",))
    t = qs.filter(pk=tid).first()
    if not t:
        raise Problem("找不到此遊戲帳號。", 404)
    if operate and not allowed(request.user, t):
        raise Problem("此帳號只供檢視，或已停用。", 403)
    return t


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def issue(user, *, bootstrap=False):
    key = secrets.token_urlsafe(32)
    Ticket.objects.filter(user=user).delete()
    Ticket.objects.create(
        user=user,
        digest=digest(key),
        bootstrap=bootstrap,
        expires=timezone.now() + timedelta(minutes=10 if bootstrap else 1440),
    )
    return key


def public_user(u):
    return dict(
        id=u.pk,
        username=u.username,
        role="admin" if u.is_superuser else "user",
        active=u.is_active,
        needsPassword=not u.has_usable_password(),
    )


def auth_state(request):
    user = request.user
    data = {"csrf": get_token(request), "user": public_user(user) if user.is_authenticated else None}
    if settings.CLOUD:
        data["cloud"] = True
    return data


@api(public=True)
def state(request):
    return auth_state(request)


def throttle(request, key):
    # Keep one short, durable counter per account and a separate address ceiling.
    now = timezone.now()
    ip = request.META.get("REMOTE_ADDR", "local")
    with transaction.atomic():
        Throttle.objects.filter(since__lt=now - timedelta(minutes=10)).delete()
        for label, limit in (("addr:" + ip, 80), ("account:" + key.lower(), 10)):
            identifier = salted_hmac("drapo.login", label, algorithm="sha256").hexdigest()
            counter, _ = Throttle.objects.select_for_update().get_or_create(digest=identifier)
            if counter.attempts >= limit:
                raise Problem("嘗試次數過多，請稍後再試。", 429)
            counter.attempts += 1
            counter.save(update_fields=["attempts"])
    return identifier


def password_for(value, user):
    if type(value) != str or len(value) > 128 or not value.strip():
        raise Problem("密碼需為 12 至 128 個字元。")
    try:
        validate_password(value, user)
    except ValidationError:
        raise Problem("請用 12 至 128 個字元，避免常見密碼、純數字或與帳號相似的密碼。") from None
    return value


@api("POST", public=True)
def sign_in(request):
    name = text(request.data.get("username"), 64).lower()
    check = throttle(request, name)
    secret = request.data.get("password")
    if type(secret) != str or not 1 <= len(secret) <= 128:
        raise Problem("請核對帳號和密碼。", 401)
    user = authenticate(request, username=name, password=secret)
    if not user:
        raise Problem("請核對帳號和密碼。", 401)
    login(request, user)
    Throttle.objects.filter(pk=check).delete()
    audit(user, "登入")
    return auth_state(request)


@api("POST", public=True)
def redeem(request):
    key = text(request.data.get("token"), 80)
    check = throttle(request, "ticket-" + digest(key))
    with transaction.atomic():
        invitation = (
            Ticket.objects.select_related("user").select_for_update()
            .filter(digest=digest(key), expires__gt=timezone.now(), user__is_active=True)
            .first()
        )
        if not invitation or invitation.user.has_usable_password():
            raise Problem("邀請已使用、過期或無效。", 410)
        user = invitation.user
        if invitation.bootstrap:
            if not settings.LOCAL or not user.is_superuser:
                raise Problem("請使用有效的管理員邀請。", 403)
        else:
            user.set_password(password_for(request.data.get("password"), user))
            user.save(update_fields=["password"])
        invitation.delete()
        Throttle.objects.filter(pk=check).delete()
        audit(user, "啟用登入")
    login(request, user)
    return auth_state(request)


@api("POST")
def change_password(request):
    user = request.user
    if user.has_usable_password():
        entered = request.data.get("oldPassword")
        throttle(request, "password-" + str(user.pk))
        if type(entered) != str or len(entered) > 128 or not user.check_password(entered):
            raise Problem("目前密碼不正確。", 400)
    user.set_password(password_for(request.data.get("password"), user))
    with transaction.atomic():
        user.save(update_fields=["password"])
        Ticket.objects.filter(user=user).delete()
        audit(user, "設定登入密碼")
    update_session_auth_hash(request, user)
    return auth_state(request)


@api("POST")
def sign_out(request):
    logout(request)
    return auth_state(request)


def member_info(u):
    return dict(
        public_user(u),
        tenants=[{"id": str(m.tenant_id), "operate": m.operate} for m in u.memberships.all()],
    )


@api(admin=True)
def admin_data(request):
    return dict(
        users=[member_info(u) for u in User.objects.prefetch_related("memberships").order_by("id")],
        audit=[
            dict(
                actor=a.who,
                event=a.event,
                note=a.note,
                tenant=a.tenant.name if a.tenant else "",
                at=a.at.isoformat(),
            )
            for a in Audit.objects.select_related("tenant")[:70]
        ],
    )


def grants(items):
    if not isinstance(items, list) or len(items) > 200:
        raise Problem("請確認租戶清單。")
    targets = {}
    for item in items:
        if type(item) != dict or type(item.get("id")) != str or type(item.get("operate")) != bool:
            raise Problem("請指定租戶權限。")
        targets[item["id"]] = item["operate"]
    eligible = Tenant.objects.filter(pk__in=targets, owner=None).exclude(handover__has_key="removed")
    if settings.CLOUD:
        from .pool import pending_removals
        eligible = eligible.exclude(pk__in=pending_removals().values("pk"))
    if len(targets) != len(items) or eligible.count() != len(items):
        raise Problem("租戶重複或已不存在。")
    return targets


@api("POST", admin=True)
def save_user(request):
    d = request.data
    ident = d.get("id")
    remove = []
    link = None
    with transaction.atomic():
        if settings.CLOUD:
            from .dispatch import lock
            lock()
        if ident is None:
            name = text(d.get("username"), 48).lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,47}", name):
                raise Problem("帳號限 2 至 48 個英文字母、數字、點、底線或連字號。")
            if User.objects.filter(username__iexact=name).exists():
                raise Problem("這個帳號已存在。", 409)
            u = User(username=name)
            u.set_unusable_password()
        else:
            if type(ident) != int or ident == request.user.pk:
                raise Problem("請在個人設定管理自己的帳號。")
            u = User.objects.select_for_update().filter(pk=ident).first()
            if not u:
                raise Problem("找不到成員。", 404)
        if d.get("role") not in ("admin", "user") or type(d.get("active")) != bool:
            raise Problem("請核對角色與啟用狀態。")
        admin = d["role"] == "admin"
        targets = grants(d.get("tenants", []))
        if admin and targets:
            raise Problem("管理員使用全域權限。")
        changing_role = bool(u.pk and u.is_superuser != admin)
        if changing_role:
            # Role elevation or removal requires a fresh single-use invitation.
            u.set_unusable_password()
        u.is_active = d["active"]
        u.is_superuser = admin
        u.is_staff = admin
        if d.get("reset") is True or not u.is_active:
            u.set_unusable_password()
        u.save()
        # A sponsored reservation belongs to one specific operator membership.
        # Retain unchanged memberships so editing a different role cannot invalidate
        # them. A downgrade, reset or deactivation permanently ends the old grants.
        replace_all = changing_role or not u.is_active or d.get("reset") is True
        existing = Membership.objects.filter(user=u)
        keep = []
        if not replace_all:
            for m in existing:
                key = str(m.tenant_id)
                if targets.get(key) is m.operate:
                    keep.append(m.pk)
                    del targets[key]
        if settings.CLOUD:
            from . import pool
            from .models import PoolCredential, PoolSlot
            # End durable access on grant removal or reset. A new membership
            # never inherits a previously stored transfer secret.
            revoked = existing.exclude(pk__in=keep)
            roles = Tenant.objects.filter(handover__pool__owner=u.pk)
            if not replace_all:
                roles = roles.filter(pk__in=revoked.values("tenant_id"))
            for role in roles.select_for_update():
                pool.clear_pending_lookup(role, save=False)
                role.pool["paused"] = True
                role.pool["grant"] = secrets.token_hex(16)
                role.pool["saved"] = False
                role.pool["bound"] = False
                role.revision += 1
                role.save(update_fields=["handover", "revision"])
                PoolCredential.objects.filter(tenant=role).delete()
                remove.extend(role.jobs.filter(active=True).values_list("pk", flat=True))
            if replace_all:
                PoolSlot.objects.filter(sponsor=u, state="approved").update(state="cancelled")
        existing.exclude(pk__in=keep).delete()
        Membership.objects.bulk_create(
            [Membership(user=u, tenant_id=k, operate=v) for k, v in targets.items()]
        )
        if settings.CLOUD and replace_all:
            # A former sponsor's unused approvals must not come back when their
            # account is re-enabled. Never discard a submitted order or its receipt.
            for t in Tenant.objects.select_for_update().filter(handover__vmos__grant__admin=u.pk):
                lease = t.handover["vmos"]
                if not lease.get("submitted"):
                    lease["grant"]["until"] = timezone.now().isoformat()
                    t.save(update_fields=["handover"])
                    remove.extend(t.jobs.filter(active=True, action="link").values_list("pk", flat=True))
        if not u.is_active:
            Ticket.objects.filter(user=u).delete()
        elif not u.has_usable_password():
            link = settings.ORIGIN + "/#invite=" + issue(u)
        for j in Job.objects.filter(actor=u, active=True).select_related("tenant"):
            if (not u.is_active or not allowed(u, j.tenant)
                    or replace_all and j.action == "link" and j.tenant.provider == "vmos"):
                remove.append(j.pk)
        audit(
            request.user,
            "建立成員" if ident is None else "更新成員權限",
            note=u.username + " · " + ("管理員" if admin else "普通用戶"),
        )
    if remove:
        from .jobs import request_stop

        for jid in remove:
            request_stop(jid, "stop")
    return {"user": member_info(u), "invite": link}
