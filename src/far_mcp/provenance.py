"""Provenance: the mechanism that makes "never answer from memory" structural.

Every tool result passes through :func:`sourced`, which attaches a ``source``
block, and :func:`require_source`, which refuses to return anything that is
missing one. A tool therefore *cannot* emit an unsourced answer -- not because
the prompt says so, but because the only exit path raises.

The guarantee tested in ``tests/test_provenance.py`` is exactly this: take any
tool result, walk every record in it, and fail if any record lacks a source URL
and an effective date.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

SOURCE_KEYS = ("url", "effective_date")


class MissingSource(ValueError):
    """Raised when a tool result would be returned without provenance."""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def source_block(
    *,
    url: str,
    effective_date: str | None,
    name: str,
    retrieved_at: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Build the provenance block attached to every result.

    ``effective_date`` is the date the cited text was in force, not the date
    we happened to fetch it -- for a version span that is ``effective_from``;
    for a current-only artifact it is the source's published freshness marker.
    """
    if not url or not isinstance(url, str):
        raise MissingSource("source url is required")
    if not effective_date or not isinstance(effective_date, str):
        raise MissingSource(f"source effective_date is required (url={url})")

    block: dict[str, Any] = {
        "name": name,
        "url": url,
        "effective_date": effective_date,
        "retrieved_at": retrieved_at or utcnow(),
    }
    if note:
        block["note"] = note
    return block


def sourced(
    payload: dict[str, Any],
    *,
    url: str,
    effective_date: str | None,
    name: str,
    retrieved_at: str | None = None,
    note: str | None = None,
    source_key: str = "source",
) -> dict[str, Any]:
    """Attach provenance to a result and validate it before returning."""
    payload[source_key] = source_block(
        url=url,
        effective_date=effective_date,
        name=name,
        retrieved_at=retrieved_at,
        note=note,
    )
    require_source(payload)
    return payload


def _walk(obj: Any, path: str = "$") -> Iterable[tuple[str, dict[str, Any]]]:
    """Yield (path, container) for every dict that looks like a result record."""
    if isinstance(obj, dict):
        yield path, obj
        for key, value in obj.items():
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            yield from _walk(value, f"{path}[{idx}]")


def _looks_like_record(container: dict[str, Any]) -> bool:
    """A record is anything carrying regulation text or a citation.

    Keys that mark a record: regulation, citation, clause_id, id, text, title.
    Provenance/source bookkeeping keys are not records themselves.
    """
    record_markers = {"regulation", "citation", "clause_id", "text", "title", "id", "far_case", "agency"}
    return bool(record_markers & container.keys())


def require_source(payload: Any, *, source_key: str = "source") -> None:
    """Raise :class:`MissingSource` if the result lacks provenance.

    Two obligations:

    1. The top-level envelope must carry a complete source block. A payload
       with no source at all is rejected -- this was a real hole: a result
       whose source key was simply deleted used to pass.
    2. Any nested dict that carries a source block must carry it *completely*.
       A child may omit the block and inherit an ancestor's, but it may not
       present a partial one, because children can carry different effective
       dates from their parent.
    """
    problems: list[str] = []

    if not isinstance(payload, dict):
        raise MissingSource(f"result must be a mapping, got {type(payload).__name__}")

    _check_block(payload.get(source_key), source_key, "$", problems)

    for path, container in _walk(payload):
        if container is payload:
            continue
        block = container.get(source_key)
        if block is None:
            continue
        _check_block(block, source_key, path, problems)

    if problems:
        raise MissingSource("result would be returned without provenance: " + "; ".join(problems))


def _check_block(block: Any, source_key: str, path: str, problems: list[str]) -> None:
    if not isinstance(block, dict):
        problems.append(f"{path}.{source_key} is missing")
        return
    for key in SOURCE_KEYS:
        if not block.get(key):
            problems.append(f"{path}.{source_key}.{key} is missing")


def require_sources_for(records: Iterable[dict[str, Any]], *, source_key: str = "source") -> None:
    """Validate that every record in a flat collection carries its own source."""
    problems: list[str] = []
    for idx, record in enumerate(records):
        block = record.get(source_key)
        if not isinstance(block, dict):
            problems.append(f"[{idx}] has no {source_key} block")
            continue
        for key in SOURCE_KEYS:
            if not block.get(key):
                problems.append(f"[{idx}].{source_key}.{key} is missing")
    if problems:
        raise MissingSource("records missing provenance: " + "; ".join(problems))
