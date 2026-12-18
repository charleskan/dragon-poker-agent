"""Cloud administrator inspection of unknown screens. Lists never fetch image bytes."""
from uuid import UUID

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .http import JPEG, Problem, api
from .models import ScreenIncident
from .pool_api import cloud
from .screen_log import IMAGE_PHASES, IMAGE_TTL, MAX_IMAGE_BYTES, normalize_phase, sanitize_decision


IMAGE_URL = "/api/admin/screen-incidents/image"
MAX_DECISIONS = 50


def _query(request, allowed):
    cloud()
    query = request.GET
    if set(query) - allowed or any(len(query.getlist(key)) != 1 for key in query):
        raise Problem("請檢查查詢條件。")
    return query


def _positive(value, maximum=2**63 - 1):
    if not (value and len(value) <= 19 and value.isascii() and value.isdigit() and 0 < int(value) <= maximum):
        raise Problem("請檢查編號或分頁範圍。")
    return int(value)


def _visible():
    return ScreenIncident.objects.exclude(job__tenant__handover__has_key="removed")


def _has_image():
    # Apply the gameplay-only policy to historical incidents too.
    now = timezone.now()
    return Q(phase__in=IMAGE_PHASES, screenshot__isnull=False, created__gt=now - IMAGE_TTL, created__lte=now)


def _item(row):
    decisions = row["decisions"]
    recent = decisions[-MAX_DECISIONS:] if isinstance(decisions, list) else []
    return dict(id=row["id"], job=str(row["job_id"]), tenant=str(row["job__tenant_id"]),
                name=row["job__tenant__alias"] or row["job__tenant__name"],
                phase=normalize_phase(row["phase"]), created=row["created"].isoformat(),
                updated=row["updated"].isoformat(), attempts=row["attempts"],
                decisions=[clean for entry in recent if (clean := sanitize_decision(entry))],
                image=f'{IMAGE_URL}?id={row["id"]}' if row["has_image"] else None)


@api(admin=True)
def screen_incidents(request):
    query = _query(request, {"job", "before", "limit"})
    limit = _positive(query.get("limit", "20"), 50)
    before = _positive(query["before"]) if "before" in query else None
    rows = _visible()
    if "job" in query:
        try:
            job = UUID(query["job"])
        except ValueError:
            raise Problem("無效的工作編號。") from None
        rows = rows.filter(job_id=job)
    # Totals cover the full selection, independent of pagination and decision truncation.
    totals = rows.aggregate(episodes=Count("pk"), calls=Sum("attempts", default=0))
    if before is not None:
        rows = rows.filter(pk__lt=before)
    page = list(rows.order_by("-pk").annotate(has_image=_has_image()).values(
        "id", "job_id", "job__tenant_id", "job__tenant__alias", "job__tenant__name", "phase",
        "created", "updated", "attempts", "decisions", "has_image"
    )[:limit + 1])
    return dict(**totals, next=page[limit - 1]["id"] if len(page) > limit else None,
                incidents=[_item(row) for row in page[:limit]])


@api(admin=True)
def screen_image(request):
    query = _query(request, {"id"})
    pk = _positive(query.get("id"))
    raw = _visible().filter(_has_image(), pk=pk).values_list("screenshot", flat=True).first()
    if not raw or len(raw) > MAX_IMAGE_BYTES or raw[:3] != b"\xff\xd8\xff" or raw[-2:] != b"\xff\xd9":
        raise Problem("找不到這張截圖或截圖已過期。", 404)
    return JPEG(raw)
