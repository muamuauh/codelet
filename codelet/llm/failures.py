"""Provider errors. Only retry a rejected or provably unsent model request."""
from __future__ import annotations

import httpx


class ModelFailure(RuntimeError):
    def __init__(self, exc: Exception, partial: str = "", emitted: bool = False):
        super().__init__(f"{type(exc).__name__}: {exc}")
        self.partial = partial
        status = getattr(exc, "status_code", None)
        cause = exc.__cause__ or exc
        unsent = isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                                    ConnectionRefusedError))
        if status in (401, 403):
            self.kind = "auth"
        elif status == 429:
            self.kind = "rate_limit"
        elif status == 404 or getattr(exc, "code", "") == "model_not_found":
            self.kind = "model"
        elif status in (400, 422):
            self.kind = "parameters"
        elif unsent or isinstance(cause, (httpx.TransportError, ConnectionError, TimeoutError)):
            self.kind = "network"
        else:
            self.kind = "provider"
        self.retry_delay = None
        if emitted or partial or not (unsent or status == 429):
            return
        raw_headers = getattr(getattr(exc, "response", None), "headers", None) or {}
        headers = {str(k).lower(): str(v) for k, v in raw_headers.items()} if hasattr(raw_headers, "items") else {}
        if headers.get("x-should-retry", "").strip().lower() == "false" or getattr(exc, "code", "") == "insufficient_quota":
            return
        try:
            delay = float(headers.get("retry-after", 1))
        except (ValueError, TypeError):
            return
        if 0 <= delay <= 5:
            self.retry_delay = max(.25, delay)


def error_frame(exc: Exception) -> dict:
    frame = {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
    if isinstance(exc, ModelFailure):
        frame.update(category=exc.kind, partial=bool(exc.partial), message=str(exc))
    return frame
