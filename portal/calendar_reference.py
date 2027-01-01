import cv2 as cv
import numpy as np
from django.conf import settings
from django.db.models import F
from django.utils import timezone

from .models import Job, ScreenIncident
from .screen_api import _has_image
from .screen_log import MAX_IMAGE_BYTES
from .selection import selections


def _history(runner, identity):
    from .jobs import valid_calendar_receipt, verified_plays
    from .pool import _transfer_grant
    from .vmos_access import authorized
    from .vmos_runtime import _confirmed_transfer

    if (not settings.CLOUD or not runner.execution or runner.stop.is_set()
            or runner.resume_login is not True or runner.recheck_home is not True
            or not valid_calendar_receipt(runner.calendar_receipt)):
        return ()
    job = Job.objects.select_related("tenant", "actor").get(
        pk=runner.job_id, execution=runner.execution, action="sync", active=True, result="running",
        stop="", command="", tenant=runner.tenant, tenant__enabled=True, tenant__provider="vmos")
    tenant = job.tenant
    lease = tenant.handover.get("vmos", {})
    previous = runner.recheck_transfer
    receipt = runner.calendar_receipt
    if (not tenant.pool or tenant.removing or not tenant.device or tenant.device != runner.tenant.device
            or tenant.revision != runner.tenant.revision or not tenant.signature
            or not tenant.signature == identity.raw == runner.tenant.signature
            or not _confirmed_transfer(lease) or lease.get("verified", False) is not False or lease.get("imported")
            or not runner.same_slot or not job.options.get("slot") == job.options.get("sameSlot") == runner.same_slot
            or not previous or previous != job.options.get("recheckTransfer")
            or job.options.get("calendarReceipt") != receipt or job.options.get("resumeLogin") is not True
            or not 0 <= job.created.timestamp() - receipt["at"] <= 120
            or not 0 <= timezone.now().timestamp() - receipt["at"] <= 240 or not authorized(job, tenant)):
        return ()
    scope = _transfer_grant(tenant, job.actor, previous, job.pk)
    if not scope:
        return ()
    grant, tail = scope
    jobs = Job.objects.filter(tenant=tenant, actor=job.actor, active=False)
    origin = jobs.get(pk=previous, action__in=("run", "events"), result="incomplete", updated__lt=job.created)
    history = jobs.filter(pk__in=grant.job_ids[:-len(tail)], action="run", stop="", result="success",
                          updated__lt=origin.created).order_by("-updated", "-pk")
    result = []
    for pk, detail in history.values_list("pk", "detail")[:12]:
        if (type(detail) is dict and all(type(detail.get(k)) is int and detail[k] == 1 for k in ("count", "done"))
                and type(detail.get("id")) is str and detail["id"] and (grant.all_stages or detail["id"] in grant.stage_ids)
                and "operatorReceipt" not in detail and not detail.get("routes", {}).get("agentInputs")
                and verified_plays(detail)):
            result.append(pk)
    return result


def _references(history):
    rows = ScreenIncident.objects.filter(job_id__in=history, phase__in=("selection", "event_run"))
    selected, events = {}, {}
    for row in rows.annotate(retained=_has_image()).defer("screenshot").order_by("-created", "-pk"):
        if row.phase == "selection":
            selected.setdefault(row.job_id, []).append(row)
        elif (row.retained and row.attempts > 0 and type(row.decisions) is list
              and any(type(d) is dict and d.get("called") is True and d.get("outcome") == "proposed"
                      and d.get("action") in ("tap", "finish") for d in row.decisions)):
            events.setdefault(row.job_id, row.pk)
    choices = []
    for pk in history:
        if pk not in selected:
            continue
        picks = selected[pk]
        if len(picks) != 1 or not picks[0].retained:
            continue
        taps = selections(picks[0].decisions)
        if (len(taps) == len(picks[0].decisions) == 1 and taps[0]["target"] == "$difficulty"
                and taps[0]["count"] == 1 and taps[0]["frame"] > 0):
            choices.append(picks[0].pk)
    choices.extend(events[pk] for pk in history if pk not in selected and pk in events)
    return rows.filter(_has_image(), pk__in=choices[:3], created__gte=F("job__created"),
                       created__lte=F("job__updated")).order_by("-job__updated", "-pk")


def reference_huds(runner, identity):
    result = []
    try:
        history = _history(runner, identity)
        if not history:
            return ()
        for data in _references(history).values_list("screenshot", flat=True):
            if not data or len(data) > MAX_IMAGE_BYTES:
                continue
            raw = bytes(data)
            if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
                continue
            frame = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
            if frame is not None and frame.shape == (1200, 540, 3) and identity.owns(frame) is True:
                result.append(frame[:100].copy())
        return () if runner.stop.is_set() else tuple(result)
    except Exception:
        return ()
