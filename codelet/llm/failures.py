"""Provider errors. Only retry a rejected or provably unsent/dropped model request."""
from __future__ import annotations

import httpx

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 529})

_UNSENT_OR_DROPPED_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    ConnectionRefusedError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


def _is_retryable_connection_error(exc: Exception, cause: Exception) -> bool:
    if isinstance(cause, httpx.ReadTimeout) or isinstance(exc, httpx.ReadTimeout):
        return False
    if isinstance(cause, _UNSENT_OR_DROPPED_ERRORS) or isinstance(exc, _UNSENT_OR_DROPPED_ERRORS):
        return True
    # OpenAI / Anthropic SDKs wrap low-level drops in APIConnectionError.
    return type(exc).__name__ == "APIConnectionError"


class ModelFailure(RuntimeError):
    def __init__(self, exc: Exception, partial: str = "", emitted: bool = False):
        super().__init__(f"{type(exc).__name__}: {exc}")
        self.partial = partial
        status = getattr(exc, "status_code", None)
        cause = exc.__cause__ or exc
        retryable_conn = _is_retryable_connection_error(exc, cause)
        if status in (401, 403):
            self.kind = "auth"
        elif status == 429:
            self.kind = "rate_limit"
        elif status == 404 or getattr(exc, "code", "") == "model_not_found":
            self.kind = "model"
        elif status in (400, 422):
            self.kind = "parameters"
        elif retryable_conn or isinstance(cause, (httpx.TransportError, ConnectionError, TimeoutError)):
            self.kind = "network"
        else:
            self.kind = "provider"
        self.retry_delay = None
        retryable_status = isinstance(status, int) and status in _RETRYABLE_STATUS_CODES
        if emitted or partial or not (retryable_conn or retryable_status):
            return
        raw_headers = getattr(getattr(exc, "response", None), "headers", None) or {}
        headers = {str(k).lower(): str(v) for k, v in raw_headers.items()} if hasattr(raw_headers, "items") else {}
        if headers.get("x-should-retry", "").strip().lower() == "false" or getattr(exc, "code", "") == "insufficient_quota":
            return
        try:
            delay = float(headers.get("retry-after", 1))
        except (ValueError, TypeError):
            return
        if 0 <= delay <= 10:
            self.retry_delay = max(.25, delay)


def error_frame(exc: Exception) -> dict:
    frame = {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
    if isinstance(exc, ModelFailure):
        frame.update(category=exc.kind, partial=bool(exc.partial), message=str(exc))
    return frame
