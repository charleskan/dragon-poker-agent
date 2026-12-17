"""Cloud admin controls for the shared VMOS restoration image."""
from django.contrib.auth.models import User
from django.db import transaction

from . import dispatch
from .accounts import audit
from .http import Problem, api
from .models import MasterImage
from .pool_api import cloud


STATES = {
    "idle": "尚未透過控制台更新備份。",
    "queued": "已排隊，等候現有工作完成。",
    "running": "正在更新母機備份。",
    "ready": "新備份已啟用。",
    "failed": "更新未完成，請核對後再試。",
    "review": "上次提交結果待核對。請先查核該次備份。",
    "cleanup_pending": "新備份已啟用，舊備份仍待清理。",
}
STEPS = {
    "drain": "正在等候現有工作完成。",
    "verify": "正在核對母機及備份。",
    "calculate": "正在核對備份容量。",
    "submitting": "正在提交備份。",
    "backup": "正在等候備份完成。",
    "publish": "正在核對及啟用新備份。",
    "cleanup": "正在清理舊備份。",
    "done": "備份更新完成。",
    "missing_batch": "沒有收到備份批次編號。",
    "abandoned": "已放棄更新，現有備份維持不變。",
}
FAILURES = {
    "source": "未能確認母機，請核對母機狀態。",
    "verify": "未能核對母機或備份。",
    "calculate": "未能確認備份容量。",
    "backup": "未能完成備份。",
    "publish": "未能啟用新備份。",
    "cleanup": "未能清理舊備份。",
    "interrupted": "更新工作中斷，請核對後再試。",
    "blocked": "暫時無法更新，請核對現有工作。",
}


def summary(image=None):
    """Expose only known progress labels, never provider responses or identifiers."""
    if image is None:
        image = MasterImage.objects.filter(pk=1).first() or MasterImage()
    state = image.state if image.state in STATES else "review"
    step = image.step if image.step in STEPS or image.step in FAILURES else ""
    message = STATES[state]
    if state == "running":
        message = STEPS.get(step, message)
    elif state == "failed":
        message = FAILURES.get(step, message)
    elif state == "review" and step == "missing_batch":
        message = "未收到 VMOS 批次編號。請先在 VMOSCloud 核對備份，系統不會重新提交或刪除備份。"
    if step == "abandoned":
        message = STEPS[step]
    generation = image.current.get("generation", 0) if isinstance(image.current, dict) else 0
    return dict(generation=generation if type(generation) is int and generation >= 0 else 0,
                state=state, step=step, revision=image.revision, message=message,
                updated=image.updated.isoformat() if image.updated else None)


@api("POST", admin=True)
def schedule(request):
    cloud()
    data = request.data
    if (set(data) != {"action", "revision", "confirmed"} or data["confirmed"] is not True
            or data["action"] not in ("update", "resume", "abandon") or type(data["revision"]) is not int):
        raise Problem("請核對母機備份操作並確認。")
    with transaction.atomic():
        dispatch.lock()
        admin = User.objects.select_for_update().filter(pk=request.user.pk, is_superuser=True, is_active=True).first()
        if not admin:
            raise Problem("管理員權限已更改，請重新登入。", 403)
        image, _ = MasterImage.objects.select_for_update().get_or_create(pk=1)
        if image.revision != data["revision"]:
            raise Problem("備份狀態已更新，請重新整理。", 409)
        if data["action"] == "abandon":
            if (image.state != "review" or image.step != "missing_batch" or not image.pending
                    or image.pending.get("batch") or image.previous or image.execution):
                raise Problem("目前沒有需要手動核對的備份。", 409)
            image.step, image.state, image.actor = "abandoned", "ready" if image.current else "idle", admin
            image.pending = {}
            image.revision += 1
            image.save()
            audit(admin, "人手核對後放棄母機備份更新")
            return {"master": summary(image)}
        if data["action"] == "resume":
            if image.state not in ("review", "cleanup_pending") or not (image.pending or image.previous) or image.step == "missing_batch":
                raise Problem("目前沒有可繼續核對或清理的備份。", 409)
            event = "繼續處理母機備份"
        else:
            if image.state not in ("idle", "ready", "failed"):
                raise Problem("上次備份尚未處理完畢，請先核對進度。", 409)
            image.pending = {}
            event = "排程更新母機備份"
        image.actor = admin
        image.state, image.step, image.execution = "queued", "drain", ""
        image.revision += 1
        image.save()
        audit(admin, event)
    dispatch.wake()
    return {"master": summary(image)}
