"""Small HTTP helper shared by every ingest source.

Two eCFR-specific facts are encoded here because they silently break ingest:

1. ``/api/versioner/v1/full/...`` returns **406** unless the request permits
   response compression (``This endpoint requires response compression``).
   curl without ``--compressed`` hits this; we always send Accept-Encoding.
2. These are shared public endpoints, so requests are serialized with a
   polite User-Agent and a bounded retry with backoff on 429/5xx.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

USER_AGENT = "far-mcp/0.1 (SureForgeTech; regulatory ingest; contact via repository issues)"

RETRYABLE = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = 2.0


class FetchError(RuntimeError):
    """Raised when a source cannot be fetched after retries."""


class SourceClient:
    """Thin GET client with retries and compression enabled."""

    def __init__(self, timeout: float = 60.0, pause: float = 0.1) -> None:
        self._pause = pause
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                # eCFR's versioner/full endpoint 406s without this.
                "Accept-Encoding": "gzip, deflate, br",
                "Accept": "*/*",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SourceClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get_text(self, url: str, params: dict[str, Any] | None = None) -> str:
        return self._request(url, params).text

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        return self._request(url, params).json()

    def get_bytes(self, url: str, params: dict[str, Any] | None = None) -> bytes:
        return self._request(url, params).content

    def _request(self, url: str, params: dict[str, Any] | None) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._client.get(url, params=params)
            except httpx.HTTPError as exc:
                last = exc
                time.sleep(BACKOFF_SECONDS * (attempt + 1))
                continue

            if response.status_code in RETRYABLE:
                last = FetchError(f"{url} -> HTTP {response.status_code}")
                # Honour Retry-After when the origin supplies it.
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else BACKOFF_SECONDS * (attempt + 1)
                time.sleep(min(delay, 60.0))
                continue

            if response.status_code >= 400:
                raise FetchError(f"{url} -> HTTP {response.status_code}: {response.text[:300]}")

            if self._pause:
                time.sleep(self._pause)
            return response

        raise FetchError(f"{url} failed after {MAX_ATTEMPTS} attempts: {last}")
