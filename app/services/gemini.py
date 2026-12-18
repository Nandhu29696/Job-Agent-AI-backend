"""
Client for Google's Gemini API (generateContent), used only for L1 recruiting
interviews. Disabled unless GEMINI_API_KEY and GEMINI_MODEL are both set.

Privacy rules for callers (REQ-014): send only what the task needs — job
criteria, the interview questions and redacted answers. Never a candidate's
name, contact details or resume. This module never logs prompts or replies.
"""
from __future__ import annotations

import json
import logging

import httpx
from fastapi import HTTPException

from app.config import settings

logger = logging.getLogger("job_agent.gemini")

# Tests swap in an httpx.MockTransport to inspect exactly what would be sent
_transport: httpx.AsyncBaseTransport | None = None


class GeminiUnavailable(HTTPException):
    def __init__(self, detail: str = "The interview AI service is unavailable right now. Please try again shortly."):
        super().__init__(status_code=503, detail=detail)


class GeminiBadResponse(HTTPException):
    def __init__(self, detail: str = "The interview AI service returned an unusable response. Please try again."):
        super().__init__(status_code=502, detail=detail)


class GeminiDisabled(HTTPException):
    def __init__(self):
        super().__init__(status_code=503, detail="AI interviews are not configured on this server.")


def enabled() -> bool:
    return settings.gemini_enabled


def _url() -> str:
    return f"{settings.gemini_base_url.rstrip('/')}/models/{settings.gemini_model}:generateContent"


async def generate_json(system: str, prompt: str, schema: dict, temperature: float = 0.3) -> dict:
    """One structured-output call. Raises GeminiUnavailable (503) or GeminiBadResponse (502);
    never returns a partial result."""
    if not enabled():
        raise GeminiDisabled()
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    # The key travels in a header, so it never appears in URLs or access logs
    headers = {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=settings.gemini_timeout_seconds, transport=_transport) as client:
            res = await client.post(_url(), json=payload, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("Gemini unreachable: %s", type(exc).__name__)
        raise GeminiUnavailable() from exc
    if res.status_code in (429, 500, 502, 503, 504):
        logger.warning("Gemini temporarily failed with HTTP %s", res.status_code)
        raise GeminiUnavailable()
    if res.status_code != 200:
        logger.error("Gemini request rejected with HTTP %s", res.status_code)
        raise GeminiUnavailable()
    candidate: dict = {}
    try:
        body = res.json()
        candidate = (body.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (candidate.get("content") or {}).get("parts") or [])
        data = json.loads(text)
    except (ValueError, AttributeError, IndexError, TypeError):
        logger.warning("Gemini returned no usable JSON (finish reason %s)",
                       candidate.get("finishReason") if isinstance(candidate, dict) else None)
        raise GeminiBadResponse()
    if not isinstance(data, dict):
        raise GeminiBadResponse()
    return data
