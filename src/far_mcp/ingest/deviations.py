"""Agency deviation ingest.

The RFO deviation guide links each agency's deviation filing as a PDF, e.g.
``DoD_RFO_Deviation_Part-1.pdf``. There is no HTML or XML alternative: the
guide's ``<details class="agency-deviations">`` block contains nothing but
links. So PDF text extraction is the only route to "which agencies have
adopted the deviation" and their deviation text.

These are published policy documents, not CUI. We never touch SAM.gov and
never store entity registration answers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pypdf import PdfReader

from ..http import SourceClient


@dataclass
class ExtractedDeviation:
    agency: str
    part: str
    pdf_url: str
    text: str
    page_count: int


def extract_pdf_text(payload: bytes) -> tuple[str, int]:
    """Extract text from a PDF payload.

    Returns (text, page_count). Text is whitespace-normalised per page and
    joined with newlines so paragraph boundaries survive into FTS.
    """
    import io

    reader = PdfReader(io.BytesIO(payload))
    pages: list[str] = []
    for page in reader.pages:
        raw = page.extract_text() or ""
        # Collapse the vertical whitespace PDF extractors emit, keep lines.
        cleaned = "\n".join(line.rstrip() for line in raw.splitlines())
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        if cleaned:
            pages.append(cleaned)
    return "\n\n".join(pages), len(reader.pages)


def fetch_deviation(
    client: SourceClient,
    agency: str,
    part: str,
    pdf_url: str,
) -> ExtractedDeviation:
    payload = client.get_bytes(pdf_url)
    text, page_count = extract_pdf_text(payload)
    return ExtractedDeviation(
        agency=agency,
        part=part,
        pdf_url=pdf_url,
        text=text,
        page_count=page_count,
    )


def agency_code(agency: str) -> str | None:
    """Pull a short code out of a parenthesised agency name.

    'Department of Defense (DoD)' -> 'DoD'
    'National Science Foundation (NSF)' -> 'NSF'
    'United States Department of the Treasury' -> None (no code given)
    """
    m = re.search(r"\(([A-Za-z0-9&.\- ]+)\)\s*$", agency)
    return m.group(1).strip() if m else None


def normalise_agency(agency: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", agency).strip()
