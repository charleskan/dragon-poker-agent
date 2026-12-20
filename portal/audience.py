"""Player projections. Transport and provider diagnostics stay on the operator side."""
import re

from django.conf import settings


def player(request):
    return settings.CLOUD and not (request.user.is_authenticated and request.user.is_superuser)


# Log messages or errors from provisioning and the worker may refer to service
# accounts, provider inventory, a specific device or an invoice. Do not forward
# operational details, even when replaying jobs saved by the previous release.
_OPERATIONS = re.compile(
    r"VMOS|Clous?d|Google|控制台|雲端|雲手機|手機|子機|母機|"
    r"專屬裝置|裝置|V08|ADB|SSH|Worker|伺服器|供應商|開機|關機|電源|引繼機|自管|日租|"
    r"扣[費款]|收費|充值|增值|費用|餘額|購買|\$|USD|按量|租用|租期|租金|續租|付款|訂單|"
    r"備份|還原|裝機|儲值|(?:日|港)圓|Play 商店|\.run\.app|https?://|vmos-[0-9a-f]+|"
    r"Jev|Open\s*Router|Gemini|Codex|Agent|Android|OpenCV|Poker\s*Engine|OCR|API|HTTP|"
    r"判讀|模型|本機|本地選單|視覺記憶|記憶(?:命中|候選)|截圖|擷取畫面|畫面擷取|畫面分類|"
    r"重讀畫面|送出畫面|傳送此畫面|選單(?:核對)?結果不一致",
    re.IGNORECASE,
)

PHASES = {
    "rent": "check", "provision": "check", "restore": "check", "play": "login",
    "boot": "login", "power": "check", "balance": "check", "shutdown": "results", "off": "results",
}
_FALLBACK = "目前未能完成，請稍後再試。若問題持續，請聯絡管理員。"
_STATUS = {"success": "已完成。", "stopped": "已停止。", "running": "正在處理。", "pending": "正在準備。"}
_PARTIAL = "部分活動仍待核對。"
_SCAN_WARNING = re.compile(
    r"未能核對活動|未能完整核對活動|未能從首頁開啟|未能確認(?:活動|難度|已返回角色首頁)|"
    r"部分活動尚未讀到難度|未完成活動探索|活動掃描已達工作時限|仍待核對|需要重新掃描|保留上次活動紀錄|活動清單未能更新|選單(?:核對)?結果不一致"
)


def _public_text(text, scan):
    if not isinstance(text, str):
        return ""
    if not _OPERATIONS.search(text):
        return text
    # Older workers combined player results and private diagnostics in one line.
    # Rebuild only known facts, never echo the rest of a diagnostic sentence.
    if scan:
        count = re.search(r"([0-9]{1,4})\s*個活動", text)
        levels = re.search(r"(?:核對到|確認到|[、，,])\s*([0-9]{1,4})\s*個難度", text)
        facts = []
        if count:
            facts.append(f"已掃描 {count[1]} 個活動")
        if levels:
            facts.append(f"核對到 {levels[1]} 個難度")
        summary = "，".join(facts) + "。" if facts else ""
        notes = ("未能核對活動難度頁。", "未能確認已返回角色首頁。", "保留上次活動紀錄。")
        warning = "".join(note for note in notes if note in text)
        if not warning and _SCAN_WARNING.search(text):
            warning = _PARTIAL
        if summary or warning:
            return summary + warning
    if "已暫停管理" in text:
        return "已暫停管理。請核對後再恢復。"
    return ""


def player_error(request, message):
    if player(request) and _OPERATIONS.search(message):
        return _FALLBACK
    return message


def player_job(data):
    # Explicitly select only UI state, never commands, diagnostics or encrypted payloads.
    reply = {k: data[k] for k in (
        "id", "count", "sp", "deckGroup", "spGroup", "started", "done", "sent", "verified", "seconds", "victories",
        "job", "action", "active", "result", "stopping", "updated", "transferStep",
    ) if k in data}
    target = data.get("target")
    if isinstance(target, str) and not _OPERATIONS.search(target):
        reply["target"] = target
    phase = data.get("phase", "check")
    reply["phase"] = PHASES.get(phase, phase)
    scan = data.get("action") in ("events", "sync", "link")
    reply["events"] = []
    for item in data.get("events") or []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = _public_text(item["text"], scan)
        if text:
            event = {k: item[k] for k in ("t", "at", "time", "tone", "seconds") if k in item}
            reply["events"].append(dict(event, text=text))
    message = _public_text(data.get("message") or "", scan)
    if scan:
        warning = next((e["text"] for e in reply["events"]
                        if e.get("tone") == "warn" and _SCAN_WARNING.search(e["text"])), "")
        partial = data.get("scanPartial")
        if type(partial) is not bool:
            partial = data.get("result") == "success" and bool(_SCAN_WARNING.search(message) or warning)
        reply["scanPartial"] = partial
        if partial and data.get("result") == "success" and not _SCAN_WARNING.search(message):
            message = ("" if message == "已完成。" else message) + (warning or _PARTIAL)
    if message or data.get("message"):
        reply["message"] = message or _STATUS.get(data.get("result"), _FALLBACK)
    return reply
