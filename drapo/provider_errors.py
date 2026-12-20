"""Safe OpenRouter diagnostics for both worker and read-only incident views."""

# Response text may echo prompts, credentials, or account data. Only emit fixed summaries.
_MESSAGES = {
    400: "請求格式或參數錯誤", 401: "API 認證失敗", 402: "可用額度不足",
    403: "供應商拒絕存取", 404: "找不到模型或端點", 408: "供應商回應逾時",
    413: "請求內容過大", 422: "請求參數無法處理", 429: "請求頻率受限",
    500: "供應商內部錯誤", 502: "上游服務回應異常", 503: "服務暫時不可用",
    504: "上游服務逾時", 524: "上游服務逾時",
    "invalid_api_key": "API 認證失敗", "insufficient_quota": "可用額度不足",
    "rate_limit_exceeded": "請求頻率受限", "context_length_exceeded": "超出模型上下文長度",
    "invalid_request_error": "請求格式或參數錯誤", "model_not_found": "找不到模型或端點",
    "resource_exhausted": "供應商資源耗盡", "permission_denied": "供應商拒絕存取",
    "unauthenticated": "API 認證失敗", "invalid_argument": "請求參數無效",
    "unavailable": "服務暫時不可用", "internal": "供應商內部錯誤",
}
_PHRASES = {
    "not available in your region": "目前地區不支援此模型",
    "context length": "超出模型上下文長度",
    "requires more credits": "本次請求所需額度不足",
    "no endpoints found": "找不到可用模型端點",
}
_SAFE = set(_MESSAGES.values()) | set(_PHRASES.values()) | {
    "無法連線至供應商", "連線或讀取逾時", "未設定有效的 API 金鑰", "供應商回傳錯誤",
}


def details(status=None, code=None, message=None):
    """Revalidate on read as well as write. Never accept arbitrary strings."""
    data = {}
    if type(status) is int and 100 <= status <= 599:
        data["http_status"] = status
    if isinstance(code, str) and code.isascii() and code.isdecimal() and len(code) <= 6:
        code = int(code)
    if (type(code) is int and -999999 <= code <= 999999
            or isinstance(code, str) and code.lower() in _MESSAGES):
        data["provider_code"] = code
    if isinstance(message, str) and message in _SAFE:
        data["provider_message"] = message
    return data


def response_error(response, error=None):
    if error is None:
        try:
            body = response.json()
        except (ValueError, RecursionError):
            body = None
        error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        error = {}
    data = details(response.status_code, error.get("code"))
    code = data.get("provider_code")
    text = error.get("message")
    text = text.lower() if isinstance(text, str) else ""
    default = _MESSAGES.get(code.lower() if isinstance(code, str) else code,
                            _MESSAGES.get(response.status_code, "供應商回傳錯誤"))
    data["provider_message"] = next((msg for phrase, msg in _PHRASES.items() if phrase in text), default)
    return data


def failure_reason(data):
    """The provider can return an error envelope even with HTTP 200."""
    code = data["http_status"]
    if code == 200:
        code = data.get("provider_code")
    if code in (408, 504, 524):
        return "timeout"
    if isinstance(code, str):
        if code.lower() in {"rate_limit_exceeded", "resource_exhausted", "unavailable", "internal"}:
            return "unavailable"
        return "blocked"
    if isinstance(code, int) and 400 <= code < 500 and code != 429:
        return "blocked"
    return "unavailable"
