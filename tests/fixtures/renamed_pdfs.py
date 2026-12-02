"""A fictional PDF saved under an image name, and the PDF tools a host
may lack, faked on PATH.

The vision route and the transcription check recognize a PDF by its
content as well as its suffix, so a PDF named ``.png`` is read as the
PDF it is and checked against its pages. `NATURALISATION` is the
universe's naturalisation certificate (docs/EXAMPLES.md) set out on
three typed pages, and `record` the transcription record of the first
`pages` of them, a page more than the PDF has repeating its last.

`fake_poppler` puts a ``pdfinfo`` and a ``pdftoppm`` of a test's own
first on PATH, so a test sees the same host whether or not poppler-utils
is installed: the offline CI runner has none, a developer's host may.
The fake ``pdfinfo`` gives the page count it was set to, or fails as
pdfinfo does on a file it cannot read, so the count is unknown; the fake
``pdftoppm`` satisfies the renderer preflight and renders nothing.

    from tests.fixtures import renamed_pdfs

    renamed_pdfs.fake_poppler(tmp_path / "bin", monkeypatch, pages=3)
    path = renamed_pdfs.write(tmp_path / "naturalisation-1952.png")
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest
from tests.fixtures import example_universe as u
from tests.fixtures import pdfs
from tests.fixtures.records import record_answer

NAME = "naturalisation-1952.png"
_SENTENCES = re.split(
    r"(?<=\.) ",
    next(
        source.text
        for source in u.SOURCES
        if source.key == "naturalisation-1952"
    ),
)
# the certificate's text, a part on each of three pages: who was
# naturalised, the birth, the arrival and the grant
NATURALISATION = (
    " ".join(_SENTENCES[:2]),
    _SENTENCES[2],
    " ".join(_SENTENCES[3:]),
)


def pdf() -> bytes:
    """The certificate as a three-page PDF, each page typed."""
    return pdfs.pdf(
        [pdfs.Page().text(pdfs.lines(part)) for part in NATURALISATION]
    )


def write(path: Path) -> Path:
    """The three-page PDF saved at `path`, whatever its name."""
    path.write_bytes(pdf())
    return path


def record(pages: int) -> str:
    """The transcription record of a reading that gives `pages` pages of
    the certificate, in order; one beyond the third repeats it."""
    texts = [NATURALISATION[min(page, 2)] for page in range(pages)]
    return record_answer(*texts, document_class="certificate")


def fake_poppler(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pages: int | None,
) -> None:
    """Put a ``pdfinfo`` that counts `pages` (fails, for None) and a
    ``pdftoppm`` first on PATH. Called again with the same `directory`,
    it sets the count anew."""
    directory.mkdir(parents=True, exist_ok=True)
    counted = (
        f"echo 'Pages:          {pages}'"
        if pages is not None
        else "echo 'Syntax Error: Could not read the file' >&2; exit 1"
    )
    tools = {
        "pdfinfo": counted,
        "pdftoppm": "echo 'the fake pdftoppm renders nothing' >&2; exit 1",
    }
    for name, body in tools.items():
        tool = directory / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    path = os.environ.get("PATH", "")
    if path.split(os.pathsep)[0] != str(directory):
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{path}")
