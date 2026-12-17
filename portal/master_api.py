"""Cloud admin controls for the shared VMOS restoration image."""
from django.contrib.auth.models import User
from django.db import transaction

from . import dispatch
from .accounts import audit
from .http import Problem, api
from .master_provider import valid_version
from .models import MasterImage
from .pool_api import cloud


STATES = {
    "idle": "尚未透過控制台更新備份。",
    "queued": "已排隊，等候現有工作完成。",
    "running": "正在更新母機備份。",
    "ready": "新備份已啟用。",
    "failed": "更新未完成，請核對後再試。",
    "review": "上次提交結果待核對。請先查核該次備份。",
    "cleanup_pending": "新備份已啟用，保留上一版及清理更早備份的工作尚未完成。",
}
STEPS = {
    "drain": "正在等候現有工作完成。",
    "verify": "正在核對母機及備份。",
    "version": "正在核對母機遊戲版本。",
    "calculate": "正在核對備份容量。",
    "submitting": "正在提交備份。",
    "backup": "正在等候備份完成。",
    "publish": "正在核對及啟用新備份。",
    "cleanup": "正在保留上一版及清理更早的備份。",
    "done": "備份更新完成。",
    "missing_batch": "沒有收到備份批次編號。",
    "abandoned": "已放棄更新，現有備份維持不變。",
}
FAILURES = {
    "source": "未能確認母機，請核對母機狀態。",
    "verify": "未能核對母機或備份。",
    "version": "未能確認母機上的 Dragon Poker 版本，請確認已完成安裝。",
    "outdated": "母機遊戲版本過舊或與現有版本記錄不符，請先更新母機。",
    "changed_version": "無法核對此批次的遊戲版本，請在 VMOSCloud 核對後放棄這次更新。",
    "calculate": "未能確認備份容量。",
    "backup": "未能完成備份。",
    "publish": "未能啟用新備份。",
    "cleanup": "未能清理舊備份。",
    "interrupted": "更新工作中斷，請核對後再試。",
    "blocked": "暫時無法更新，請核對現有工作。",
}


def _release(record):
    if not isinstance(record, dict):
        return None, None, None
    generation = record.get("generation")
    if type(generation) is not int or generation < 0:
        return None, None, None
    name, code = record.get("game_version"), record.get("version_code")
    return (generation, name, code) if valid_version(name, code) else (generation, None, None)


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
    elif state == "review" and step == "changed_version":
        message = FAILURES[step]
    if step == "abandoned":
        message = STEPS[step]
    generation, game, code = _release(image.current)
    previous, old_game, old_code = _release(image.previous)
    return dict(generation=generation or 0, gameVersion=game, versionCode=code,
                previousGeneration=previous, previousGameVersion=old_game, previousVersionCode=old_code,
                updateRequired=image.update_required, blockedVersion=image.blocked_version,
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
            if (image.state != "review" or not image.pending or image.cleanup or image.execution
                    or not (image.step == "changed_version" or
                            (image.step == "missing_batch" and not image.pending.get("batch")))):
                raise Problem("目前沒有需要手動核對的備份。", 409)
            image.step, image.state, image.actor = "abandoned", "ready" if image.current else "idle", admin
            image.pending = {}
            image.revision += 1
            image.save()
            audit(admin, "人手核對後放棄母機備份更新")
            return {"master": summary(image)}
        if data["action"] == "resume":
            if image.state == "cleanup_pending" and image.previous and not image.pending:
                # Old workers used previous as the delete target. Reconcile it without deleting.
                if not image.cleanup:
                    image.cleanup = {"legacy": True}
            elif (image.state != "review" or not image.pending.get("batch") or image.cleanup
                  or image.step in ("missing_batch", "changed_version")):
                raise Problem("目前沒有可繼續核對或清理的備份。", 409)
            event = "繼續處理母機備份"
        else:
            if image.state not in ("idle", "ready", "failed") or image.cleanup or image.pending.get("batch"):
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
