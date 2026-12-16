"""Player projections. Transport and provider diagnostics stay on the operator side."""
import re

from django.conf import settings


def player(request):
    return settings.CLOUD and request.user.is_authenticated and not request.user.is_superuser


# Log messages or errors from provisioning and the worker may refer to service
# accounts, provider inventory, a specific device or an invoice. Do not forward
# operational details, even when replaying jobs saved by the previous release.
_OPERATIONS = re.compile(
    r"VMOS|Clous?d|Google\s*Play|Google 帳|API\s*(?:key|費)|控制台|雲端|雲手機|手機|子機|母機|"
    r"專屬裝置|裝置|V08|ADB|SSH|Worker|伺服器|供應商|開機|關機|電源|引繼機|自管|日租|"
    r"扣[費款]|收費|充值|增值|費用|餘額|購買|\$|USD|按量|租用|租期|租金|續租|付款|訂單|"
    r"備份|還原|裝機|儲值|(?:日|港)圓|Gemini|Play 商店|\.run\.app|https?://|vmos-[0-9a-f]+",
    re.IGNORECASE,
)

PHASES = {
    "rent": "check", "provision": "check", "restore": "check", "play": "login",
    "boot": "login", "power": "check", "balance": "check", "shutdown": "results", "off": "results",
}
_FALLBACK = "目前未能完成，請稍後再試。若問題持續，請聯絡管理員。"


def player_error(request, message):
    if player(request) and _OPERATIONS.search(message):
        return _FALLBACK
    return message


def player_job(data):
    # Explicitly select only UI state, never commands, diagnostics or encrypted payloads.
    reply = {k: data[k] for k in (
        "id", "count", "sp", "started", "done", "sent", "verified", "seconds", "victories",
        "target", "job", "action", "active", "result", "stopping", "updated", "transferStep",
    ) if k in data}
    phase = data.get("phase", "check")
    reply["phase"] = PHASES.get(phase, phase)
    events = data.get("events") or []
    reply["events"] = [
        {key: item[key] for key in ("text", "t", "at", "time", "tone", "seconds") if key in item}
        for item in events if isinstance(item, dict) and isinstance(item.get("text"), str)
        and not _OPERATIONS.search(item["text"])
    ]
    message = data.get("message", "")
    if message:
        if _OPERATIONS.search(message):
            message = {"success": "已完成。", "stopped": "已停止。",
                       "running": "正在處理。", "pending": "正在準備。"}.get(data.get("result"), _FALLBACK)
        reply["message"] = message
    return reply
