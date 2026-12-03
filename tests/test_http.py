"""FetchError classification tests.

The deviation extractor branches on the status CODE to decide whether a failed
download is a dead link (stop retrying) or transient (retry next refresh).
Branching on the message text instead swept up HTTP 429 -- which ``http.py``
treats as retryable and backs off on -- and would permanently abandon rows
during a rate-limit storm.
"""

from __future__ import annotations

import pytest

from far_mcp.http import FetchError, RETRYABLE


def test_429_is_not_permanent() -> None:
    err = FetchError("... -> HTTP 429", status_code=429)
    assert err.is_permanent_client_error is False, "a rate limit must remain retryable"


def test_408_is_not_permanent() -> None:
    assert FetchError("x", status_code=408).is_permanent_client_error is False


@pytest.mark.parametrize("code", [400, 403, 404, 410])
def test_genuine_client_errors_are_permanent(code: int) -> None:
    assert FetchError("x", status_code=code).is_permanent_client_error is True


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_server_errors_are_not_permanent(code: int) -> None:
    assert FetchError("x", status_code=code).is_permanent_client_error is False


def test_unknown_status_is_not_permanent() -> None:
    """A transport failure with no status must stay pending for retry."""
    assert FetchError("connection reset").is_permanent_client_error is False


def test_429_is_in_the_retryable_set() -> None:
    """Guards the premise: 429 is backed off and retried by the client."""
    assert 429 in RETRYABLE


def test_status_is_preserved_when_retries_are_exhausted() -> None:
    """The exhausted-retry error must still carry the underlying status."""
    from far_mcp import http as http_mod

    captured: list[FetchError] = []

    class StubResponse:
        def __init__(self, code: int) -> None:
            self.status_code = code
            self.headers: dict[str, str] = {}
            self.text = "slow down"

        def json(self):  # pragma: no cover - not used
            return {}

    class StubClient:
        def get(self, url, params=None):
            return StubResponse(429)

        def close(self) -> None:
            return None

    original = http_mod.httpx.Client
    original_backoff = http_mod.BACKOFF_SECONDS
    http_mod.httpx.Client = lambda **kwargs: StubClient()  # type: ignore[assignment]
    http_mod.BACKOFF_SECONDS = 0.01  # keep the suite fast; the logic is unchanged
    try:
        with http_mod.SourceClient(pause=0.0) as client:
            with pytest.raises(FetchError) as excinfo:
                client.get_text("https://example.gov/x")
    finally:
        http_mod.httpx.Client = original  # type: ignore[assignment]
        http_mod.BACKOFF_SECONDS = original_backoff

    err = excinfo.value
    captured.append(err)
    assert err.status_code == 429, "the exhausted-retry error must carry the status"
    assert err.is_permanent_client_error is False, "429 must never be treated as a dead link"
