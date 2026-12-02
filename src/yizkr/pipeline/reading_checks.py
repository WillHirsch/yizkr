"""Whether a document's saved readings still stand against its current
sources, where a reading sits in them, and the excerpts they make.

`document_route` is the route a document's transcription takes.
`ReadingChecks` answers for a document: why the transcription check
fails its saved transcription now, or none; whether the saved reading of
an image it places still stands, and whether that reading shows a page
of a document; the verified readings an excerpt is made from; and a
transcription with its source correspondence located in the current
preparation. It reads each document's prepared container and the
never-ingest predicate from the ContainerPreparations it is given, and a
deck's slide selection from the SlideVision it is given, at every call,
so it observes the list as discovery expands it. It reads files only,
and writes none.

`ExcerptDiscovery` keeps the excerpts (document_state.ExcerptRun) found
since it last began: one for each image, however many containers place
it, and the images whose saved bytes are missing or no longer match
their SHA-1. It finds the excerpts of a container and the excerpts the
documents' directories hold, by the checks above.

Neither class takes a driver: the scratch driver and the call estimate
(yizkr.pipeline.estimate) hold them, and decide when each operation runs
and when discovery begins again. The transcription check raises what the
checks it calls raise: a PDF reading whose vision input the never-ingest
list now refuses, a textlayer.PdfExclusionError
(transcribe.pdf_reading_failure), and a deck's saved slide reading that
cannot be inspected, a ScratchRefused, which the slide component raises
(SlideVision.reading_failure).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from yizkr.claims import ArtifactRef
from yizkr.pipeline.document_state import (
    CHECKED_ROUTES,
    EXCERPT,
    DocumentRun,
    ExcerptRun,
    route_transcription,
)
from yizkr.pipeline.stages import sha1_file

if TYPE_CHECKING:
    from yizkr.pipeline.container_lifecycle import ContainerPreparations
    from yizkr.pipeline.slide_vision import SlideVision


def document_route(doc: DocumentRun) -> str:
    """The route the document's transcription takes: an excerpt's is
    the reading its container made of it (EXCERPT), unless a curator's
    correction routes it to the correction."""
    route = route_transcription(doc.source, doc.correction)
    if isinstance(doc, ExcerptRun) and route == "vision":
        return EXCERPT
    return route


class ReadingChecks:
    """The checks of a document's saved readings against its current
    sources, and the location of a reading in them.

    `containers` gives each document's prepared container and the
    never-ingest predicate; `slide_vision` gives each deck's slide
    selection and its check of a saved slide reading."""

    def __init__(
        self, containers: ContainerPreparations, slide_vision: SlideVision
    ) -> None:
        self.containers = containers
        self.slide_vision = slide_vision

    def locate(self, doc: DocumentRun, transcription):
        """Attach source correspondence verified from current preparation."""
        from yizkr.pipeline.container_sources import source_context

        if isinstance(doc, ExcerptRun):
            return self.locate_excerpt(doc, transcription)
        sources = self.containers.container_sources(doc)
        if sources is None:
            return transcription
        return transcription.model_copy(
            update={"source_context": source_context(transcription, sources)}
        )

    def excerpt_candidates(self, doc: ExcerptRun):
        """Verified readings in the existing deterministic placement order."""
        return [
            check.reading
            for container in doc.containers
            if (check := self.image_reading(container, doc.sha1)).reading
            is not None
        ]

    def locate_excerpt(self, doc: ExcerptRun, transcription):
        """Bind excerpt readings to verified original image parts."""
        from yizkr.pipeline.container_sources import image_source_context
        from yizkr.pipeline.source_context import SourceContext
        from yizkr.pipeline.transcribe import reading_digest

        context = SourceContext(
            container=ArtifactRef(sha1=doc.containers[0].sha1),
            limitations=["excerpt has no matching verified container reading"],
        )
        for candidate in self.excerpt_candidates(doc):
            # Language resolution can change without changing the image text.
            kept = candidate.transcription.model_copy(
                update={"language": transcription.language}
            )
            if reading_digest(kept) != reading_digest(transcription):
                continue
            context = image_source_context(transcription, candidate.supports)
            break
        return transcription.model_copy(update={"source_context": context})

    def transcription_failure(
        self, doc: DocumentRun, transcription
    ) -> str | None:
        """Why the transcription check fails `transcription` of the
        document now, or None when it passes. A vision transcription made
        whole is checked with its record, and fails without one; a text
        file's, which has none, by its text. A container read page by page
        (a PDF's, a deck's) is checked where the vision engine read it:
        each page it read, with the page's one-page record
        (`Transcription.page_record`), as its reading was checked when the
        page was made, so that a page the record calls blank needs no
        text; and the transcription of each image placed within a page
        that the document's directory keeps (`image_failure`). Its pages
        read from the file's own text (a PDF's text layer, a deck's slide
        XML) are the document's own text and are never checked. It is made
        again, too, when what it marks is not kept whole beside it
        (`reading_failure`). A deck's is first checked against its slide
        selection (SlideVision.reading_failure). A transcription that
        passes carries the flag of the check made now, or none (the first
        vision page's, for a container read page by page),
        since a check changed since it was made may flag it otherwise; the
        flag is no part of its content. It reads files only, and writes
        none."""
        from yizkr.pipeline.textlayer import VISION, is_pdf_input
        from yizkr.pipeline.transcribe import check_vision_page, is_paged
        from yizkr.pipeline.transcription_check import (
            TranscriptionCheckFailed,
            check_transcription,
            is_pdf,
            media_page_count,
        )

        failure = self.slide_vision.reading_failure(doc, transcription)
        if failure is not None:
            return failure

        if is_pdf_input(doc.source):
            from yizkr.pipeline.transcribe import pdf_reading_failure

            failure = pdf_reading_failure(
                doc.source,
                transcription,
                self.containers.excluded,
                inventory=self.containers.pdf_inventory(doc),
            )
            if failure is not None:
                return failure
            if document_route(doc) not in CHECKED_ROUTES:
                # A curator's correction remains exempt from model-answer
                # quality checks; it still needs source admission above.
                return None
        if not is_paged(transcription):
            sources = self.containers.container_sources(doc)
            if sources is not None and any(
                source.readable for source in sources.sources.values()
            ):
                return "container has independent source readings to prepare"
            check = check_transcription(
                transcription.text,
                pages=media_page_count(doc.source),
                record=transcription.record(),
                expect_record=transcription.engine.startswith("llm-vision:"),
                whole_pdf=is_pdf(doc.source),
            )
            if not check.passed:
                return str(TranscriptionCheckFailed(check))
            transcription.flag = check.signature if check.flagged else None
            return None
        flag = None
        for page in transcription.pages or ():
            if page.provenance.method == VISION:
                check = check_vision_page(transcription, page)
                if not check.passed:
                    return (
                        f"{TranscriptionCheckFailed(check)} (page {page.page})"
                    )
                if check.flagged and flag is None:
                    flag = check.signature
            for sha1 in page.images:
                failure = self.image_failure(doc, sha1)
                if failure is not None:
                    return failure
        failure = self.reading_failure(doc, transcription)
        if failure is None:
            transcription.flag = flag
        return failure

    def reading_failure(self, doc: DocumentRun, transcription) -> str | None:
        """Verify marked readings against eligible structural sources.

        Inventory reconstruction does not invalidate a reading. Changed
        source selection or missing image readings do: no stored marker
        grants admission by itself.
        """
        from yizkr.pipeline.presentation import derived_transcription

        images = list(
            dict.fromkeys(
                sha1
                for page in transcription.pages or ()
                for sha1 in page.images
            )
        )
        if doc.kind == "presentation" and transcription.pages is None:
            return "it has no pages, one per slide"
        projection = self.containers.container_sources(doc)
        if projection is None:
            return None if not images else "reading has no container inventory"
        if doc.kind == "presentation" and any(
            body.text is None
            or body.reading.state in {"failed", "unsupported"}
            for body in projection.bodies
        ):
            return "current slide content or background is unresolved"
        from yizkr.pipeline.container_sources import image_page_source
        from yizkr.pipeline.containers import IMAGE_SOURCE

        image_pages = {
            body.locator.position
            for body in projection.bodies
            if image_page_source(projection, body) is not None
        }
        for page in transcription.pages or ():
            if (page.page in image_pages) != (
                page.provenance.method == IMAGE_SOURCE
            ):
                return "the reading's image-source page routes have changed"
        for sha1 in images:
            source = projection.sources.get(sha1)
            if source is None or self.containers.excluded(sha1, source.names):
                return (
                    f"image {sha1[:12]} has no eligible bound source in "
                    "the current inventory"
                )
        expected = {
            sha1
            for sha1, source in projection.sources.items()
            if source.readable
        }
        placed = {
            sha1
            for sha1 in expected
            if any(
                p.occurrence == "paint"
                for p in projection.sources[sha1].placements
            )
        }
        if set(images) != placed:
            return (
                "the reading's images differ from the independent sources "
                "in the current inventory"
            )
        for sha1 in expected:
            if not derived_transcription(doc.dir, sha1).exists():
                return (
                    f"image {sha1[:12]} has no transcription of its own, so "
                    "it is read again"
                )
            failure = self.image_failure(doc, sha1)
            if failure is not None:
                return failure
        return None

    def image_reading(
        self, doc: DocumentRun, sha1: str, *, verify_product: bool = True
    ):
        """Verify a saved image product against current source preparation."""
        from yizkr.pipeline.media_stages import verify_image_reading

        return verify_image_reading(
            self.containers.container_sources(doc),
            sha1,
            doc.dir,
            verify_product=verify_product,
        )

    def image_failure(
        self, doc: DocumentRun, sha1: str, *, verify_product: bool = True
    ) -> str | None:
        """Why the saved reading of image `sha1` does not stand against the
        document's current source projection, or None when it does."""
        return self.image_reading(
            doc, sha1, verify_product=verify_product
        ).failure

    def image_shows_a_page(self, doc: DocumentRun, sha1: str) -> bool:
        """Whether the reading the document's directory keeps of the image
        with this SHA-1, one that passes the check, shows a page of a
        document: its record calls some page transcribed or illegible,
        not every page blank or not a document page (a reading with no
        record is judged by its text alone, and does)."""
        from yizkr.pipeline.transcription_record import (
            BLANK,
            NOT_A_DOCUMENT_PAGE,
        )

        checked = self.image_reading(doc, sha1)
        if checked.reading is None:
            return False
        record = checked.reading.transcription.record()
        nothing = {BLANK, NOT_A_DOCUMENT_PAGE}
        return record is None or not set(record.statuses()) <= nothing


class ExcerptDiscovery:
    """The excerpts found since discovery last began (`begin`), each by
    the SHA-1 of its image.

    `checks` judges the saved image readings; `state_dir` is the run
    directory whose EXCERPTS_DIR holds each excerpt's directory. Until
    `begin` is first called, no corpus document's bytes are known."""

    def __init__(self, checks: ReadingChecks, state_dir: Path) -> None:
        self.checks = checks
        self.state_dir = state_dir
        # the SHA-1s of the corpus's documents, which no excerpt is taken for
        self._corpus: frozenset[str] = frozenset()
        # image SHA-1 -> the excerpt found for it: one document however
        # many containers place it
        self._excerpts: dict[str, ExcerptRun] = {}
        # the images whose saved bytes are missing or no longer match
        self._unavailable: set[str] = set()

    def begin(self, corpus: Iterable[str]) -> None:
        """Begin discovery again, with no excerpt found and no image
        unavailable; `corpus` gives the SHA-1s of the corpus's documents,
        whose bytes no excerpt is taken for."""
        self._corpus = frozenset(corpus)
        self._excerpts = {}
        self._unavailable = set()

    def of(self, doc: DocumentRun) -> list[ExcerptRun]:
        """The excerpts of a container read page by page (ExcerptRun), by
        their bound media owners, from the current source projection: each
        eligible independent source that has a reading of its own
        which passes the check (ReadingChecks.image_reading), and which
        shows a page of a document (ReadingChecks.image_shows_a_page): an
        image whose record calls every page blank (a photograph with no
        writing) or not a document page (a colour chart) holds nothing to
        extract. An illegible one is an excerpt, so that a reader sees it
        was there. An image the never-ingest list names is left out, asked
        again here, and so is one whose bytes a document of the corpus has
        (the SHA-1s `begin` was given): that document is the witness, and
        its bytes are not extracted again (ADR-0010). Each is found or made
        by its SHA-1 among the excerpts found since `begin`, so an image
        that several containers place is one excerpt, with each of them
        among its containers. An image whose saved bytes are missing or no
        longer match its SHA-1 is left out, and is `unavailable`. Reads
        files only, and writes none."""
        try:
            projection = self.checks.containers.container_sources(doc)
        except Exception:
            # A failed original-source preparation is reported by the
            # document's stage. It cannot authorize any excerpt discovery.
            return []
        if projection is None:
            return []
        found = []
        for sha1, medium in sorted(projection.sources.items()):
            if (
                sha1 in self._corpus
                or medium.reading_path is None
                or not medium.readable
                or not self.checks.image_shows_a_page(doc, sha1)
            ):
                continue
            # A saved inventory can outlive its materialized bytes. Admit
            # only the original source owner; the parent stage reconstructs
            # missing, unreadable or mismatched files before arrivals recur.
            try:
                actual_sha1 = sha1_file(doc.dir / medium.file)
            except OSError:
                self._unavailable.add(sha1)
                continue
            if actual_sha1 != sha1:
                self._unavailable.add(sha1)
                continue
            excerpt = self._excerpts.get(sha1)
            if excerpt is None:
                excerpt = self._excerpts[sha1] = ExcerptRun(
                    sha1, doc, medium, self.state_dir
                )
                excerpt._sha1 = actual_sha1
            else:
                excerpt.placed_by(doc)
            found.append(excerpt)
        return found

    def held(self, docs: Sequence[DocumentRun]) -> list[ExcerptRun]:
        """The excerpts the documents' directories hold now, each once
        (`of`): read from files alone, as the run's plan and the barrier
        take them."""
        found: dict[str, ExcerptRun] = {}
        for doc in docs:
            for excerpt in self.of(doc):
                found.setdefault(excerpt.sha1, excerpt)
        return list(found.values())

    def found(self) -> dict[str, ExcerptRun]:
        """Every excerpt found since `begin`, by its image's SHA-1, in the
        order each was first found."""
        return dict(self._excerpts)

    def unavailable(self) -> frozenset[str]:
        """The images found since `begin` whose saved bytes were missing
        or no longer matched their SHA-1."""
        return frozenset(self._unavailable)
