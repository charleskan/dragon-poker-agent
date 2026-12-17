"""Authority for a single sponsored setup. No browser-supplied spending flags are trusted."""
from datetime import timedelta
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .accounts import allowed
from .http import Problem
from .models import Membership

PRICE = 100  # USD cents, one day. Renewal is never authorized.


def _operator_id(user, tenant):
    # Only the user-specific, read-only console projections annotate this field.
    # Dispatch, lease changes and credential handoff always load fresh Tenant rows.
    if hasattr(tenant, "_operator_membership_id"):
        return tenant._operator_membership_id
    return (Membership.objects.filter(tenant=tenant, user=user, operate=True)
            .values_list("pk", flat=True).first())


def sponsor(admin, user, tenant, lease):
    """Called only in the administrator's locked reservation transaction."""
    member = _operator_id(user, tenant)
    if (not admin.is_active or not admin.is_superuser or not user.is_active or user.is_superuser
            or not member or not tenant.enabled or tenant.original
            or set(lease) != {"order", "template"}):
        raise Problem("請指定已獲授此角色操作權限的成員。", 403)
    return dict(admin=admin.pk, member=user.pk, membership=member, tenant=str(tenant.pk),
                order=lease["order"], template=lease["template"], price=PRICE,
                until=(timezone.now() + timedelta(days=1)).isoformat())


def _deadline(value):
    try:
        deadline = parse_datetime(value)
        return deadline if deadline and timezone.is_aware(deadline) else None
    except (TypeError, ValueError, OverflowError):
        return None


def lease_current(tenant):
    lease = tenant.handover.get("vmos", {})
    if not tenant.device and "expires" not in lease:
        return True  # Not yet assigned. Spend still requires a live approval.
    deadline = _deadline(lease.get("expires"))
    return bool(deadline and deadline > timezone.now())


def lease_ended(tenant):
    deadline = _deadline(tenant.handover.get("vmos", {}).get("expires"))
    return bool(tenant.device and deadline and deadline <= timezone.now())


def can_link(user, tenant, *, current_job=None):
    """The enrollee may only resume the exact reservation for which authority still exists."""
    if tenant.pool:
        from .pool import operator
        return bool(not tenant.pool["bound"] and not tenant.pool["paused"]
                    and user and tenant.enrollee_id == user.pk and operator(tenant, user))
    if (not user or not user.is_active or not tenant.enabled or user.pk != tenant.enrollee_id
            or not tenant.vmos_setup or not lease_current(tenant)):
        return False
    lease = tenant.handover["vmos"]
    if tenant.vmos_setup == "uncertain":
        # The clone intent commits before the batch ID arrives. During that
        # interval only the read projection of the same running job may keep
        # the player's encrypted form alive. Writes never pass current_job.
        if (not current_job or current_job.tenant_id != tenant.pk or current_job.actor_id != user.pk
                or current_job.action != "link" or not current_job.active or not current_job.execution
                or current_job.result != "running" or current_job.stop or current_job.command
                or not lease.get("submitted") or not tenant.device or lease.get("assigned") != tenant.device):
            return False
    if "grant" not in lease:
        return user.is_superuser
    grant = lease["grant"]
    if (not isinstance(grant, dict) or user.is_superuser or lease.get("imported")
            or grant.get("tenant") != str(tenant.pk) or grant.get("member") != user.pk
            or not lease.get("order") or grant.get("order") != lease["order"]
            or not lease.get("template") or grant.get("template") != lease["template"]
            or grant.get("price") != PRICE or not grant.get("membership")
            or grant["membership"] != _operator_id(user, tenant)):
        return False
    # A lost order response can only be looked up. A committed purchase never
    # needs permission to spend again and remains recoverable for its exact lease.
    if lease.get("submitted"):
        return True
    deadline = _deadline(grant.get("until"))
    if not deadline or deadline <= timezone.now():
        return False
    admin = grant.get("admin")
    if hasattr(tenant, "_active_admin_ids"):
        return admin in tenant._active_admin_ids
    return User.objects.filter(pk=admin, is_active=True, is_superuser=True).exists()


def authorized(job, tenant):
    """Bind worker authorization to the tenant, enrollee, job and assigned order."""
    if (tenant.provider != "vmos" or job.tenant_id != tenant.pk or not job.actor or not job.actor.is_active):
        return False
    if tenant.pool:
        from .pool import active_slot
        return active_slot(tenant, job)
    if job.action != "link":
        return (job.action == "preview" or lease_current(tenant)) and allowed(job.actor, tenant)
    if not can_link(job.actor, tenant):
        return False
    lease = tenant.handover["vmos"]
    return "grant" not in lease or job.options.get("allocation") == lease["order"]
