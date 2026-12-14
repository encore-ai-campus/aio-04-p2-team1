"""Gemini Developer API verification."""
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from common import PROMPT, TIMEOUT, Skipped


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None



def gemini_request_trace(headers, error=None):
    for header in ("x-goog-request-id", "x-request-id", "x-google-request-id", "x-cloud-trace-context"):
        if headers and headers.get(header):
            return {"request_trace_id": headers[header], "request_trace_source": header}
    for detail in (error or {}).get("details") or []:
        if (isinstance(detail, dict) and detail.get("@type") == "type.googleapis.com/google.rpc.RequestInfo"
                and detail.get("requestId")):
            return {"request_trace_id": detail["requestId"], "request_trace_source": "google.rpc.RequestInfo"}
    return {"request_trace_id": None, "request_trace_source": None}



def gemini(model, options):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise Skipped("Set GEMINI_API_KEY from a Gemini Developer API Free Tier project.")
    if not options.gemini_free:
        raise Skipped("Confirm Free Tier in AI Studio, then add --gemini-free.")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": PROMPT}]}], "generationConfig": {"maxOutputTokens": 48}}
    request = Request(url, json.dumps(body).encode("utf-8"), {
        "Content-Type": "application/json", "x-goog-api-key": key,
    })
    opener = build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            value = json.load(response)
            http_status = response.status
            trace = gemini_request_trace(response.headers)
    except HTTPError as error:
        with error:
            try:
                payload = json.load(error)
            except (ValueError, OSError):
                payload = {}
        provider_error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(provider_error, dict):
            provider_error = {}
        message = provider_error.get("message")
        return {
            "source": "Gemini generateContent", "state": "failed", "http_status": error.code,
            "detail": f"Gemini API returned HTTP {error.code}.",
            "provider_error_status": provider_error.get("status"),
            "error_message": message.replace(key, "[REDACTED]") if isinstance(message, str) else None,
            **gemini_request_trace(error.headers, provider_error),
            "raw_response": payload,
        }
    except URLError:
        raise RuntimeError("Could not connect to Gemini API.") from None
    candidate = next(iter(value.get("candidates") or []), {})
    finish = candidate.get("finishReason")
    u = value.get("usageMetadata") or {}
    parts = (candidate.get("content") or {}).get("parts", [])
    reply_text = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
    return {
        "source": "Gemini generateContent", "model": value.get("modelVersion"),
        "state": "completed" if finish == "STOP" else "incomplete",
        "http_status": http_status, "finish_reason": finish, "response_id": value.get("responseId"),
        **trace,
        "reply_ok": reply_text == "OK", "reply_text": reply_text,
        "tokens": {"input": u.get("promptTokenCount"), "output": u.get("candidatesTokenCount"),
                   "cached_input": u.get("cachedContentTokenCount"), "thinking": u.get("thoughtsTokenCount"),
                   "total": u.get("totalTokenCount")},
        "quota": None, "quota_note": "GenerateContent returns per-request usage. Check project rate limits in Google AI Studio.",
        "raw_response": value,
    }

