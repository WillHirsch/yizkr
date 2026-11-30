"""Transcription step: artifact media -> text, with pluggable engines.

Engines implement `Transcriber`. Provided:

* `LlmVisionTranscriber` — LLM-vision first (ADR-0004 W1), via any
  `yizkr.pipeline.llm.LlmClient`.
* `PagedTranscriber` — a paged container read page by page by its
  format's reader (yizkr.pipeline.containers): each page from the text
  the file holds where it holds a usable one, deterministically and
  without a model call, and by the vision engine otherwise; and each
  independent image source it places, on any page, read by the vision
  engine on its own, as a witness of its own (ADR-0008).
  `PdfPageTranscriber` reads a PDF so (yizkr.pipeline.textlayer), when
  it has native text or independently readable image sources, and
  otherwise leaves it to be read whole by `LlmVisionTranscriber`;
  `DeckTranscriber` reads native slide XML by default and supports explicitly
  selected, admitted container-owned slide renders through the same vision
  reader (yizkr.pipeline.slide_reading).
* `TextFileTranscriber` — reads an existing transcription from a text
  file (manual transcriptions, or output of any external tool). Keeps
  the pipeline fully runnable with no LLM configured.
* `HtrPlatformAdapter` — stub for HTR platforms (e.g. Transkribus);
  not implemented, it raises with a pointer.

Output is a `Transcription` JSON document consumed by the extraction
step. It names the artifact it transcribes by content: the SHA-1 of the
media's bytes, which the transcriber hashes from the file it is given
(ADR-0010), so a transcription is the same whatever instance the
artifact is registered on. The transcription itself is NOT written to
the graph — only the claims extracted from it are, each carrying its
fragment locator and excerpt (ADR-0003).

The vision engine answers with the transcription record (ADR-0037,
yizkr.pipeline.transcription_record): the document's class, and per page
the number printed on it, a status, its text with the editorial marks,
its languages and notes. The transcription keeps the record: its `pages`
hold each page's fields, `page` being the page's physical index and
`printed_page` the number printed on it, and its `document_class` the
class; its text opens each page with a ``[Page N]`` marker. Its language
is the one that holds most of the record's text
(language.record_language). A text file's transcription has no record,
and its language is detected from its text.

Every engine's `transcribe()` runs the transcription check
(`yizkr.pipeline.transcription_check`) on its output and raises
`TranscriptionCheckFailed` instead of returning an output that fails it:
a tool-failure message, or an answer that is not the record (a refusal,
in any language), is never handed on as a transcription. An output the
check passes with a flag carries the flag (`Transcription.flag`). The
check runs on every output, whether the engine made it in this call or
the LLM cache kept it from an earlier one (ADR-0032). The vision
transcriber rejects a failing output through its client, so that a client
that keeps answers never serves it again; when the failing output was one
the client kept, rather than the engine's answer now, it asks once more,
and the engine's answer is checked in its place, as it would have been
without the cache. An answer whose engine reports the stop reason
max_tokens (llm.at_output_limit) is cut off, and fails and is rejected
so. An engine whose own record of the call says its Read tool failed on
the input raises `EngineToolError` instead of answering
(yizkr.pipeline.llm); the transcriber checks that as a tool error, which
fails the output whatever it says. A claude CLI that gave up on its
answer at the output limit raises `OutputLimitReached`, and the
transcriber checks that as cut off. Nothing kept either answer, so it is
not asked for again: the document fails, and the next run asks the engine
again, unless the failed call was a refresh (`--refresh transcribe`). A
refreshed call that raises replaces nothing, so the answer the cache kept
and the transcription view stay, and the next run reuses them without
asking the engine (yizkr.pipeline.transcription_check).
`transcribe_unchecked()` is the transcription step alone, for a caller
that runs the check as a step of its own; an engine error, the tool error
among them, still raises from it, and so does an answer it cannot make a
transcription of (`UnreadableAnswer`: not the record, or cut off). A
caller that keeps transcriptions checks the ones it reuses again
(yizkr.pipeline.scratch), so a stricter check applies to every
transcription, apart from its reading of tool errors and of a cut-off
answer, which only a call records (yizkr.pipeline.transcription_check).

A container read page by page (`PagedTranscriber`) has one transcription
of its own text: its pages in order, each opened by its marker, a PDF's
``[Page N]`` and a deck's ``[Slide N]``, so that every claim read from it
carries its page. An image placed on a page and read on its own is marked
where it sits, below the page's marker, by the SHA-1 of its bytes
(``[Page 6, image 1: sha1:…]``, ``[Slide 2, image 1: sha1:…]``), but what
is read from the image is never part of it: the image's own transcription
names the image, so that the claims read from each cite the witness that
makes them (ADR-0008). A deck's slides are joined by one line break, and
its notes stand behind a ``[Slide N notes]`` marker within its slide.
The transcription's `pages` hold, page by page, where the page's text
lies in `text`, the images placed within it and the record's fields,
which are content, and apart from them the page's provenance: the method
that read it (text-layer, vision, or none, for a page with nothing to
read), what made it, and how many annotations its text layer leaves
unread. A page read by vision takes the record's fields from its
reading; a text-layer page, or a deck's slide, read from its XML
(`slide-xml`), is transcribed, or blank when it holds no text, and a page
with nothing to read blank. The check runs
on the reading of each page and each image the vision engine read, as on
any vision transcription, and never on text read from a text layer or a
slide's XML: that is the document's own text, read without an engine,
which no engine failure can have shaped.

Vision transcription of a PDF read whole needs poppler-utils on the
ingestion host: the claude-code engine's Read tool renders the pages with
``pdftoppm``, and the check counts them with ``pdfinfo``. A PDF read page
by page gives the engine images, and needs neither, but whether a PDF is
read whole is known only once its pages are read. So a caller checks the
host once for any PDF, before it transcribes anything:
`preflight_vision_transcription` for a whole run's media, which fails
fast with the install command (`require_pdf_renderer`).
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from yizkr.claims import ArtifactRef, SourceSupport
from yizkr.core.corpus import DECK_SUFFIXES
from yizkr.core.provenance import ProcessRecord
from yizkr.pipeline.language import (
    LanguageResolution,
    record_language,
    resolve_language,
)
from yizkr.pipeline.llm import (
    EngineToolError,
    LlmClient,
    OutputLimitReached,
    at_output_limit,
    reject_response,
)
from yizkr.pipeline.prompts import load_prompt
from yizkr.pipeline.slide_layout import NativeSlideLayout
from yizkr.pipeline.source_context import SourceContext
from yizkr.pipeline.stages import canonical_json
from yizkr.pipeline.transcription_check import (
    TranscriptionCheck,
    TranscriptionCheckFailed,
    check_answer,
    check_transcription,
    is_pdf,
    media_page_count,
)
from yizkr.pipeline.transcription_record import (
    BLANK,
    TRANSCRIBED,
    UNCLASSIFIED,
    LanguageCode,
    PageStatus,
    RecordPage,
    TranscriptionRecord,
    artifact_classes,
    merged,
    printed_pages,
    prompt_text,
    record_text,
)

if TYPE_CHECKING:
    from yizkr.pipeline.pdf_inventory import PdfInventory
    from yizkr.pipeline.presentation import PresentationContent
    from yizkr.pipeline.slide_reading import (
        SlideVisionProof,
        SlideVisionRequest,
    )


def _transcription_prompt(classes: Sequence[str]) -> str:
    """The prompt that asks for the transcription record (ADR-0037),
    naming the document classes it may give: `classes` and UNCLASSIFIED."""
    return load_prompt("transcription.md").format(
        listed=", ".join(f'"{name}"' for name in classes),
        unclassified=UNCLASSIFIED,
    )


TRANSCRIPTION_PROMPT = _transcription_prompt(artifact_classes())

# The poppler-utils tools a PDF needs: the renderer the vision engine
# reads pages through, and the page counter the transcription check uses.
PDF_TOOLS = ("pdftoppm", "pdfinfo")
PDF_TOOLS_INSTALL = (
    "install poppler-utils on the ingestion host (Debian/Ubuntu: "
    "`sudo apt-get install poppler-utils`; macOS: `brew install poppler`), "
    "check it with `pdftoppm -v`, then re-run"
)


class MissingPrerequisite(RuntimeError):
    """A host tool the requested transcription needs is not installed."""


def require_pdf_renderer(
    which: Callable[[str], str | None] | None = None,
) -> None:
    """Fail fast, with the fix, when the PDF tools are not on PATH.

    `which` looks a tool up (default `shutil.which`)."""
    which = which or shutil.which
    missing = [tool for tool in PDF_TOOLS if which(tool) is None]
    if missing:
        raise MissingPrerequisite(
            "vision transcription of a PDF needs poppler-utils (pdftoppm "
            "renders the pages for the engine, pdfinfo counts them for the "
            f"transcription check), and {' and '.join(missing)} "
            f"{'is' if len(missing) == 1 else 'are'} not on PATH: "
            f"{PDF_TOOLS_INSTALL}"
        )


# the leading bytes of a ZIP archive, as a deck is: a member's local
# header, an empty archive's end record, a spanned archive's marker
ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def is_archive(media_path: Path) -> bool:
    """Is the file at `media_path` a deck, by its suffix, or any ZIP
    archive, by its own leading bytes, whatever it is called? Reads those
    four bytes and nothing else; raises OSError for a file it cannot
    read."""
    if media_path.suffix.lower() in DECK_SUFFIXES:
        return True
    with open(media_path, "rb") as file:
        return file.read(4).startswith(ZIP_SIGNATURES)


def refuse_archive(media_path: Path) -> None:
    """Raise ValueError for a file the vision engine is never given whole:
    a deck, or any other ZIP archive (`is_archive`), whose members the
    never-ingest list may name. A deck is read slide by slide
    (`DeckTranscriber`), leaving those members out (ADR-0008); a renamed
    one routed to vision fails its document instead of being sent."""
    if is_archive(media_path):
        raise ValueError(
            f"{media_path.name} is a deck or another ZIP archive: it is "
            "never sent whole to the vision engine"
        )


def preflight_vision_transcription(
    media_paths: Iterable[Path],
    which: Callable[[str], str | None] | None = None,
) -> None:
    """Check the host once, before a run transcribes any of
    `media_paths` by vision: a PDF among them needs the PDF renderer. A
    PDF is known as the transcription check knows it (`is_pdf`), by its
    content as well as its suffix, reading at most a file's first 1024
    bytes: a PDF saved under an image name needs the renderer too."""
    if any(is_pdf(Path(path)) for path in media_paths):
        require_pdf_renderer(which)


# the SHA-1 of an image's bytes, as a page names it
Sha1 = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
# the methods a page of a container read page by page is read by
# (yizkr.pipeline.containers): a PDF's page from its text layer, a deck's
# slide from its XML, or by vision; "none" reads a page with nothing to
# read
PageMethod = Literal[
    "text-layer", "slide-xml", "vision", "none", "image-source"
]


class PageProvenance(BaseModel):
    """What read one page of a container read page by page (a PDF's
    page, a deck's slide): its method, what made its text (the text-layer
    method with its version and the library's, the deck's adapter, or the
    vision client), and how many annotations the page shows that its text
    layer leaves unread (a PDF's text-layer page's). Selected slide renders
    also identify the actual PNG and admitted render product; these do not
    change the source owner."""

    model_config = ConfigDict(extra="forbid")

    method: PageMethod
    engine: str = Field(min_length=1)
    annotations: int = Field(default=0, ge=0)
    reading_input: ArtifactRef | None = None
    render_product_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    native_layout: NativeSlideLayout | None = None

    @model_serializer(mode="wrap")
    def _without_absent_render_details(self, handler):
        data = handler(self)
        for key in ("reading_input", "render_product_sha256", "native_layout"):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data


class TranscribedPage(BaseModel):
    """One page of a transcription: its place in the media (`page`, from
    1, the physical index), where its text lies in the transcription's
    `text` (`start` to `end`, after its markers), the images placed within
    it that have transcriptions of their own, by the SHA-1 of their bytes
    in their order on the page, and the transcription record's fields
    (ADR-0037): the page number printed on it (`printed_page`), its
    `status`, the `languages` its text is written in and the engine's
    `notes`. `body_end`, when present, ends the vision body before appended
    native speaker notes. Apart from that content, its provenance."""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(ge=1)
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    images: list[Sha1] = Field(default_factory=list)
    printed_page: str | None = None
    status: PageStatus
    languages: list[LanguageCode] = Field(default_factory=list)
    notes: str = ""
    provenance: PageProvenance
    body_end: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _body_lies_in_page(self):
        if self.body_end is not None:
            if not self.start <= self.body_end <= self.end:
                raise ValueError("the visual body must lie within its page")
            if self.provenance.method != "vision":
                raise ValueError(
                    "only a vision page has a separate visual body"
                )
        return self

    @model_serializer(mode="wrap")
    def _without_absent_body_end(self, handler):
        data = handler(self)
        if self.body_end is None:
            data.pop("body_end", None)
        return data


class Transcription(BaseModel):
    """A transcription of one artifact's media. `artifact` names the
    artifact by the SHA-1 of the media's bytes: the key its claims cite,
    and part of the transcription's content, which depends on no
    instance. `pages` are its pages in order (`TranscribedPage`): a vision
    transcription's, from its record, and a container's read page by page
    (a PDF's pages, a deck's slides); a transcription with no pages (a
    text file's, a correction) holds no `pages` key. `document_class` is
    the class its record gives (a vision transcription made whole), and is
    absent otherwise. `flag` names the signature the transcription check
    flagged its wording by, when it did (yizkr.pipeline.
    transcription_check), and is absent otherwise; like the provenance, it
    is no part of its content hash. `input_representation` identifies a
    checked PDF rendering rather than an original-file model upload;
    it is provenance, not a change of source identity."""

    model_config = ConfigDict(extra="forbid")

    artifact: ArtifactRef
    text: str = Field(min_length=1)
    language: str = Field(default="en", pattern=r"^[a-z]{2,3}(-[a-z0-9-]+)?$")
    engine: str = Field(min_length=1)
    document_class: str | None = None
    pages: list[TranscribedPage] | None = None
    flag: str | None = None
    input_representation: Literal["rendered-pdf-v1"] | None = None
    source_context: SourceContext | None = None
    reading_input: ArtifactRef | None = None
    provenance: SkipJsonSchema[ProcessRecord | None] = None
    # what a page-by-page reading made beside the transcription, for its
    # caller to keep (PagedReading); never part of the view
    _reading: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _pages_lie_in_the_text(self) -> Transcription:
        """Each page's text lies within the text, the pages in order."""
        last = 0
        for page in self.pages or ():
            if not last <= page.start <= page.end <= len(self.text):
                raise ValueError(
                    f"page {page.page}'s text does not lie in the "
                    "transcription's text, after the page before it"
                )
            last = page.end
        numbers = [page.page for page in self.pages or ()]
        if numbers != sorted(set(numbers)):
            raise ValueError("the pages are not in order, each once")
        return self

    @model_serializer(mode="wrap")
    def _without_absent_fields(self, handler: Any) -> dict[str, Any]:
        """The transcription as written: one with no pages, class or flag
        holds no key for it."""
        data = handler(self)
        for name in (
            "pages",
            "document_class",
            "flag",
            "input_representation",
            "source_context",
            "reading_input",
            "provenance",
        ):
            if getattr(self, name) is None:
                data.pop(name, None)
        return data

    @property
    def reading(self) -> PagedReading | None:
        """What the page-by-page reading that made this transcription made
        beside it, while its caller has yet to keep it; None for any
        other transcription."""
        return self._reading

    def forget_reading(self) -> None:
        """Let go of the reading once its caller has kept it."""
        self._reading = None

    def page_text(self, page: TranscribedPage) -> str:
        """The text of one page, as `pages` places it."""
        return self.text[page.start : page.end]

    def record(self) -> TranscriptionRecord | None:
        """The transcription record this transcription was made from: its
        class and its pages, each with its text; None for one that has no
        class (no record, or a container read page by page), and for a
        stored one whose fields the record no longer accepts (a class the
        manifest has since dropped, say), which the check then fails as
        holding no record."""
        if self.document_class is None or not self.pages:
            return None
        try:
            return TranscriptionRecord(
                document_class=self.document_class,
                pages=[
                    RecordPage(
                        page=page.page,
                        printed_page=page.printed_page,
                        status=page.status,
                        text=self.page_text(page),
                        languages=page.languages,
                        notes=page.notes,
                    )
                    for page in self.pages
                ],
            )
        except ValidationError:
            return None

    def page_record(self, page: TranscribedPage) -> TranscriptionRecord | None:
        """The one-page record of one of its pages, as the reading of
        one image with no class: the page's text and its record's fields,
        numbered 1, excluding any appended native speaker notes. A page of
        a container read page by page that the vision
        engine read is checked by it, as its reading was when the page was
        made. None when the page's fields are not a record's page (a page
        called transcribed with no text)."""
        try:
            return TranscriptionRecord(
                document_class=UNCLASSIFIED,
                pages=[
                    RecordPage(
                        page=1,
                        printed_page=page.printed_page,
                        status=page.status,
                        text=self.text[
                            page.start : page.end
                            if page.body_end is None
                            else page.body_end
                        ],
                        languages=page.languages,
                        notes=page.notes,
                    )
                ],
            )
        except ValidationError:
            return None

    def printed_pages(self) -> dict[int, str]:
        """The page numbers printed on the transcription's pages, by their
        physical index (`page`): each page that gives one. Empty for a
        transcription without pages, or whose pages show none. A page's
        physical index is its place in the media; the number printed on
        it may differ, or be no number at all ("iv")."""
        return printed_pages(self.pages or ())

    def prompt_text(self) -> str:
        """The text as the extraction prompts carry it: each page's
        printed page number, where its record gives one, beside its
        `[Page N]` marker on the marker's line, so that every line number
        into `text` holds (transcription_record.prompt_text). `text`
        itself, the transcription's content, is unchanged; with no printed
        page number the two are the same."""
        return prompt_text(self.text, self.pages or ())

    @classmethod
    def from_record(
        cls,
        record: TranscriptionRecord,
        *,
        artifact: ArtifactRef,
        language: str,
        engine: str,
    ) -> Transcription:
        """A vision transcription made whole, from its record: its text is
        the record's (transcription_record.record_text), each page's
        fields are the record's, and each page's provenance is the vision
        engine that read it."""
        text, spans = record_text(record.pages)
        return cls(
            artifact=artifact,
            text=text,
            language=language,
            engine=engine,
            document_class=record.document_class,
            pages=[
                TranscribedPage(
                    page=page.page,
                    start=start,
                    end=end,
                    printed_page=page.printed_page,
                    status=page.status,
                    languages=page.languages,
                    notes=page.notes,
                    provenance=PageProvenance(method="vision", engine=engine),
                )
                for page, (start, end) in zip(record.pages, spans, strict=True)
            ],
        )


def check_vision_page(
    transcription: Transcription, page: TranscribedPage
) -> TranscriptionCheck:
    """The transcription check of one page of a PDF read page by page
    that the vision engine read: of the page's one-page record
    (`Transcription.page_record`), as its reading was checked when the
    page was made, so that a page the record calls blank needs no text
    whenever it is checked again."""
    record = transcription.page_record(page)
    return check_transcription(
        record_text(record.pages)[0] if record else "",
        pages=1,
        record=record,
        expect_record=True,
    )


def reading_digest(transcription: Transcription) -> str:
    """Semantic reading identity, excluding context and process provenance."""
    value = transcription.model_dump(
        mode="json",
        exclude={
            "source_context",
            "engine",
            "flag",
            "input_representation",
            "reading_input",
            "provenance",
        },
    )
    for page in value.get("pages", []):
        page.pop("provenance", None)
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


class Transcriber(Protocol):
    def transcribe(self, media_path: Path) -> Transcription: ...


class UnreadableAnswer(RuntimeError):
    """The engine's answer is not the transcription record, or the engine
    stopped it at its output limit: `check` is the transcription check's
    failing verdict, and `response` the answer, for its client to
    reject."""

    def __init__(self, check: TranscriptionCheck, response: str) -> None:
        self.check = check
        self.response = response
        super().__init__(check.reason)


class _CheckedTranscriber:
    """`transcribe()` = the engine's `transcribe_unchecked()`, then the
    transcription check on its output."""

    # the check behind the last transcribe(), for callers to record
    last_check: TranscriptionCheck | None = None
    # whether the engine's transcriptions carry a record, and one without
    # fails the check
    expects_record = False

    def transcribe_unchecked(self, media_path: Path) -> Transcription:
        raise NotImplementedError

    def transcribe(self, media_path: Path) -> Transcription:
        """The checked transcription of `media_path`. An output that fails
        the check is rejected; one its client kept from an earlier call,
        rather than the engine's answer now, is asked for once more, and
        the engine's answer is checked in its place. An engine that reports
        a tool failing on the input, or that the claude CLI gave up on at
        its output limit, answers nothing: the check fails it as a tool
        error or as cut off, and it is not asked for again, since nothing
        kept it. An output that passes with a flag carries the flag."""
        pages = media_page_count(media_path)
        for _ask in range(2):
            try:
                transcription = self.transcribe_unchecked(media_path)
            except EngineToolError as exc:
                self.last_check = check_transcription(
                    exc.response, pages=pages, tool_failures=exc.failures
                )
                raise TranscriptionCheckFailed(self.last_check) from exc
            except OutputLimitReached as exc:
                self.last_check = check_transcription(
                    "", pages=pages, cut_off=True
                )
                raise TranscriptionCheckFailed(self.last_check) from exc
            except UnreadableAnswer as exc:
                self.last_check = exc.check.model_copy(update={"pages": pages})
            else:
                self.last_check = check_transcription(
                    transcription.text,
                    pages=pages,
                    record=transcription.record(),
                    expect_record=self.expects_record,
                    whole_pdf=is_pdf(media_path),
                )
                if self.last_check.passed:
                    if self.last_check.flagged:
                        transcription.flag = self.last_check.signature
                    return transcription
            failed = TranscriptionCheckFailed(self.last_check)
            if not self._reject(failed):
                break
        raise failed

    def _reject(self, failed: TranscriptionCheckFailed) -> bool:
        """Nothing to reject: no engine answered for this output, so
        asking again would give the same one."""
        return False


class LlmVisionTranscriber(_CheckedTranscriber):
    expects_record = True

    def _prompt_templates(self):
        """Use standard templates unless the reader specializes them."""
        return None

    def __init__(
        self,
        client: LlmClient,
        language: str = "en",
        fallback_language: str = "en",
        excluded: Callable[[str], bool] | None = None,
        pdf_inventory: PdfInventory | None = None,
        before_read: Callable[[Path], None] | None = None,
    ) -> None:
        self.client = client
        self.excluded = excluded
        self.pdf_inventory = pdf_inventory
        self.before_read = before_read
        self.language = language
        self.fallback_language = fallback_language
        # the resolution behind the last transcribe(), for callers to log
        self.last_resolution: LanguageResolution | None = None
        # the engine's answer behind the last transcription
        self._response: str | None = None

    def transcribe_unchecked(self, media_path: Path) -> Transcription:
        """The engine's reading of the media at `media_path`, named by the
        SHA-1 of its bytes, which are hashed before the engine is asked:
        the transcription its record makes (`Transcription.from_record`),
        in the language the record gives (language.record_language). Its
        `engine` names the client that made the reading: the one asked,
        or, for a reading the client's cache adopted rather than an engine
        gave (an archived transcription), the one the adoption names
        (`made_by`). Raises UnreadableAnswer for an answer the engine cut
        off at its output limit (llm.at_output_limit), or that is not the
        record. Raises ValueError for an archive (`refuse_archive`)
        before anything hashes or sends it."""
        self._response = None
        refuse_archive(media_path)
        if self.before_read is not None:
            self.before_read(media_path)
        artifact = ArtifactRef.from_path(media_path)
        from yizkr.pipeline.textlayer import is_pdf_input, prepare_pdf_vision

        prepared = self.excluded is not None and is_pdf_input(media_path)
        sources = None
        if prepared:
            from yizkr.pipeline.container_sources import (
                prepare_sources,
                project_sources,
            )
            from yizkr.pipeline.pdf_inventory import inventory_pdf

            with tempfile.TemporaryDirectory(prefix="yizkr-pdf-vision-") as d:
                plan = self.pdf_inventory or inventory_pdf(
                    media_path.read_bytes(), self.excluded
                )
                plan.replace_inventory(
                    prepare_sources(
                        plan.inventory,
                        plan.data,
                        Path(d),
                        excluded=lambda sha1, _names: self.excluded(sha1),
                    )
                )
                outbound = prepare_pdf_vision(
                    media_path,
                    Path(d),
                    self.excluded,
                    inventory=plan,
                )
                sources = project_sources(
                    plan.inventory,
                    Path(d),
                    data=plan.data,
                    excluded=lambda sha1, _names: self.excluded(sha1),
                )
                text = self.client.complete(TRANSCRIPTION_PROMPT, [outbound])
        else:
            text = self.client.complete(TRANSCRIPTION_PROMPT, [media_path])
        self._response = text
        check, record = check_answer(
            text, cut_off=at_output_limit(self.client, text)
        )
        if record is None:
            raise UnreadableAnswer(check, text)
        self.last_resolution = record_language(
            record.pages, self.language, fallback=self.fallback_language
        )
        made_by = getattr(text, "made_by", None)
        result = Transcription.from_record(
            record,
            artifact=artifact,
            language=self.last_resolution.code,
            engine=f"llm-vision:{made_by or self.client.model_identifier}",
        )
        if prepared:
            result.input_representation = "rendered-pdf-v1"
            from yizkr.pipeline.container_sources import source_context

            result.source_context = source_context(result, sources)
        return result

    def transcribe(self, media_path: Path) -> Transcription:
        """The checked transcription (`_CheckedTranscriber.transcribe`),
        refusing an archive (`refuse_archive`) before its pages are
        counted."""
        refuse_archive(media_path)
        from yizkr.pipeline.run_provenance import Capture
        from yizkr.pipeline.textlayer import is_pdf_input

        capture = Capture(
            "transcription",
            "model",
            document_kind=("pdf" if is_pdf_input(media_path) else "media"),
            configuration={
                "route": "vision",
                "language": self.language,
                "fallback_language": self.fallback_language,
            },
            prompt_templates=self._prompt_templates(),
        )
        result = super().transcribe(media_path)
        adopted = getattr(self._response, "made_by", None)
        dependencies = {
            "source_sha1": result.artifact.sha1,
            "configuration": {
                "route": "vision",
                "language": self.language,
                "fallback_language": self.fallback_language,
            },
        }
        if adopted:
            capture.process = "deterministic"
            dependencies["adopted_producer_identifier"] = adopted
        result.provenance = capture.finish(
            dependencies,
            client=None if adopted else self.client,
            limitations=(
                "archived response has no complete producer metadata",
            )
            if adopted
            else (),
        )
        return result

    def _reject(self, failed: TranscriptionCheckFailed) -> bool:
        """Reject the answer through the client, so that a client that
        keeps answers asks the engine again rather than serving it; True
        when the answer was a kept one, which the engine has not given in
        this call (llm.reject_response)."""
        if self._response is None:
            return False
        return reject_response(self.client, self._response, str(failed))


class TextFileTranscriber(_CheckedTranscriber):
    """Wrap an existing transcription file (manual or external tool): the
    text is the file's, and the transcription names the media it is of,
    the `media_path` given to transcribe(), by the SHA-1 of its bytes. It
    has no record: its language is detected from its text."""

    def __init__(
        self,
        text_file: Path,
        language: str = "en",
        fallback_language: str = "en",
    ) -> None:
        self.text_file = text_file
        self.language = language
        self.fallback_language = fallback_language
        self.last_resolution: LanguageResolution | None = None

    def transcribe_unchecked(self, media_path: Path) -> Transcription:
        artifact = ArtifactRef.from_path(media_path)
        text = self.text_file.read_text()
        self.last_resolution = resolve_language(
            text, self.language, fallback=self.fallback_language
        )
        return Transcription(
            artifact=artifact,
            text=text,
            language=self.last_resolution.code,
            engine=f"text-file:{self.text_file.name}",
        )


# the route a PDF read page by page names first in its transcription's
# `engine`, before the text-layer method it reads pages with
PDF_PAGES = "pdf-pages"
# the leading phrase of the note a container's reading makes of an image
# whose own reading the transcription check failed, so that a reason's
# label is one phrase, whatever the image's place
READING_FAILED = "image reading failed the check"
# what reads a deck's slides from its XML: its transcription's `engine`,
# and the engine of each slide's provenance
DECK_ENGINE = "pptx-adapter"


def is_paged(transcription: Transcription) -> bool:
    """Was the transcription made by a container read page by page
    (`PagedTranscriber`): a PDF read page by page, or a deck?"""
    return transcription.engine.startswith(f"{PDF_PAGES}:") or (
        transcription.engine == DECK_ENGINE
    )


def pdf_reading_failure(
    path: Path,
    transcription: Transcription,
    excluded: Callable[[str], bool],
    *,
    inventory: PdfInventory | None = None,
) -> str | None:
    """Check current PDF exclusions before reusing or consuming a reading.

    A legacy whole-PDF response may have used resources absent from the
    visible pages, so only a reading of the checked representation is reusable.
    The caller can regenerate a stale reading; an unsafe vision route raises.
    """
    from yizkr.pipeline.textlayer import check_pdf_vision, is_pdf_input

    if not is_pdf_input(path):
        return None
    pages = transcription.pages or ()
    paged = transcription.engine.startswith(f"{PDF_PAGES}:")
    selected = (
        {
            page.page
            for page in pages
            if page.provenance.method in {"vision", "image-source"}
        }
        if paged and pages
        else None
    )
    count = check_pdf_vision(
        path, excluded, pages=selected, inventory=inventory
    )
    if paged and (
        [page.page for page in pages] != list(range(1, count + 1))
        or any(
            page.provenance.method
            not in {"vision", "text-layer", "none", "image-source"}
            for page in pages
        )
    ):
        return "PDF reading lacks complete physical-page provenance"
    if is_paged(transcription) and not paged:
        return "PDF reading has another container's provenance"
    for page in pages:
        for sha1 in page.images:
            if excluded(sha1):
                return (
                    f"the never-ingest list names image {sha1[:12]}, which "
                    "it marks"
                )
    if (
        not is_paged(transcription)
        and transcription.engine.startswith("llm-vision:")
        and transcription.input_representation != "rendered-pdf-v1"
    ):
        return "PDF reading needs the checked rendered representation"
    return None


@dataclass
class ImageReading:
    """An image placed within a page of a container read page by page, and
    its own reading: its bytes (in the reading's scratch folder until the
    reading is closed), each place it has, as (page, its place among that
    page's images read on their own), its transcription, or the
    transcription check's failure that left it without one, and what the
    container calls its pages (`unit`: a PDF's pages, a deck's slides)."""

    sha1: str
    suffix: str
    path: Path
    places: list[tuple[int, int]]
    transcription: Transcription | None = None
    failure: str | None = None
    unit: str = "page"
    source_supports: list[SourceSupport] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        """What the image is called, once for each place it has, in the
        order the container places it: "page 6, image 1" (ADR-0008)."""
        return [
            f"{self.unit} {page}, image {place}" for page, place in self.places
        ] or [f"image source {self.sha1[:12]}"]

    @property
    def pages(self) -> list[int]:
        return sorted({page for page, _place in self.places})


@dataclass
class PagedReading:
    """What reading a container page by page made beside its
    transcription, for its caller to keep: each image read on its own,
    and notes on what could not be read. The images' bytes live in a
    scratch folder of the reading's own, private to its owner, until
    `close`."""

    images: list[ImageReading]
    notes: list[str]
    folder: tempfile.TemporaryDirectory = field(repr=False)

    def attention(self) -> list[str]:
        """What a reader should look at: each image whose reading failed
        the transcription check, and so has no transcription of its own,
        and each image that could not be read."""
        failed = [
            f"{READING_FAILED}: {image.names[0]} (sha1 {image.sha1[:12]}): "
            f"its reading failed the transcription check ({image.failure}), "
            "so it has no transcription of its own"
            for image in self.images
            if image.failure is not None
        ]
        return failed + list(self.notes)

    def close(self) -> None:
        """Remove the images' bytes from the scratch folder."""
        self.folder.cleanup()


class PagedTranscriber:
    """A paged container (yizkr.pipeline.containers) read page by page by
    its format's reader (`_read`): each page from the text the file holds
    where it holds a usable one, by the vision engine where it does not,
    and not at all where it holds nothing to read; and each independent
    image source placed within any of its pages, read by the vision engine
    on its own, as a witness of its own (ADR-0008).

    `transcribe` gives the container's transcription, with the page
    markers and the provenance the module docstring describes, and the
    images' readings as its `reading`, for the caller to keep and then
    close. It gives None when the reader gives nothing to read page by
    page (a PDF none of whose pages reads from its text layer and that
    reads no image on its own). `client` gives the vision engine's
    client, and is called only once a page or an image is to be read by
    vision, so a container read wholly from its own text, with no image
    read on its own, starts no engine. `excluded` says whether the
    never-ingest list names an image by the SHA-1 of its bytes, or, for a
    deck's, by any of its names in the archive (given as a second
    argument): such an image is never read, kept or marked.

    The reading of each vision page is checked, as any vision
    transcription is, and one that fails raises: the container's
    transcription fails with it. An image's reading that fails the check
    leaves the image without a transcription, and its reason in
    `reading.attention`, since the container's own text does not hold
    it."""

    # what the container calls its pages, in its markers
    unit = "Page"
    # what stands between two pages' text
    separator = "\n\n"

    def __init__(
        self,
        client: Callable[[], LlmClient],
        language: str = "en",
        fallback_language: str = "en",
        excluded: Callable[..., bool] | None = None,
    ) -> None:
        self._client = client
        self.language = language
        self.fallback_language = fallback_language
        self.excluded = excluded or (lambda sha1, names=(): False)
        # the resolution behind the last transcribe(), for callers to log
        self.last_resolution: LanguageResolution | None = None
        self._vision: LlmVisionTranscriber | None = None

    def _read(self, media_path: Path, directory: Path) -> Any:
        """The container's pages (containers.ContainerPages), their files
        for the vision engine written into `directory`, or None when it is
        not to be read page by page."""
        raise NotImplementedError

    def _engines(self) -> tuple[str, str]:
        """(the transcription's `engine`, the engine of the provenance of
        a page read from the file's own text)."""
        raise NotImplementedError

    def _marker(self, number: int) -> str:
        return f"[{self.unit} {number}]"

    def _before_vision(self, path: Path) -> None:
        """Revalidate a format's current admission before a model attempt."""

    def _read_by_vision(self, path: Path) -> Transcription:
        """The checked vision transcription of one page's or one image's
        file."""
        self._before_vision(path)
        if self._vision is None:
            self._vision = LlmVisionTranscriber(
                self._client(),
                language=self.language,
                fallback_language=self.fallback_language,
                before_read=self._before_vision,
            )
        return self._vision.transcribe(path)

    def _read_page_by_vision(self, page) -> Transcription:
        """Read one visual body using its format's admitted contract."""
        return self._read_by_vision(page.vision)

    def transcribe(self, media_path: Path) -> Transcription | None:
        """The container at `media_path` read page by page, or None when
        it is to be read whole."""
        folder = tempfile.TemporaryDirectory(prefix="yizkr-pages-")
        try:
            read = self._read(media_path, Path(folder.name))
            if read is None:
                folder.cleanup()
                return None
            transcription = self._transcription(
                ArtifactRef.from_path(media_path), read
            )
            reading = PagedReading(
                [
                    ImageReading(
                        image.sha1,
                        image.suffix,
                        image.path,
                        image.places,
                        unit=self.unit.lower(),
                        source_supports=image.source_supports,
                    )
                    for image in read.images.values()
                ],
                list(read.notes),
                folder,
            )
            for image in reading.images:
                try:
                    image.transcription = self._read_by_vision(image.path)
                    if image.source_supports:
                        from yizkr.pipeline.container_sources import (
                            image_source_context,
                        )

                        image.transcription.reading_input = (
                            image.transcription.artifact
                        )
                        image.transcription.artifact = ArtifactRef(
                            sha1=image.sha1
                        )
                        image.transcription.source_context = (
                            image_source_context(
                                image.transcription, image.source_supports
                            )
                        )
                except TranscriptionCheckFailed as failed:
                    image.failure = failed.check.failure
        except BaseException:
            folder.cleanup()
            raise
        transcription._reading = reading
        return transcription

    def _transcription(
        self, artifact: ArtifactRef, read: Any
    ) -> Transcription:
        """The container's own text (`read`, containers.ContainerPages),
        page by page in order: each page opened by its marker and the
        markers of the images placed within it, then its text, read by its
        method. A page with nothing to read is its markers alone: its
        status is blank. A page read by vision takes its text and the
        record's fields from the record of its reading, merged into one
        page (transcription_record.merged); a page read from the file's
        own text (a PDF's text layer, a deck's slide XML) is transcribed,
        with no printed page number, languages or notes, since no engine
        read it, or blank when it holds no text. The transcription carries
        the flag of the first vision page the check flagged."""
        from yizkr.pipeline import textlayer

        engine_name, own_text = self._engines()
        text, pages, bodies = "", [], []
        flag = None
        for page in read.pages:
            marks = [self._marker(page.number)] + [
                f"[{self.unit} {page.number}, image {place}: sha1:{sha1}]"
                for place, sha1 in page.images
            ]
            fields: dict[str, Any] = {
                "status": TRANSCRIBED if page.text else BLANK
            }
            visual_length = None
            native_layout = None
            if page.method == textlayer.VISION:
                reading = self._read_page_by_vision(page)
                record = reading.record()
                one = merged(record.pages, page.number)
                body, engine = one.text.strip(), reading.engine
                fields = one.model_dump(exclude={"page", "text"})
                flag = flag or reading.flag
                if len(reading.pages or ()) == 1:
                    native_layout = reading.pages[0].provenance.native_layout
                if page.speaker_notes:
                    visual_length = len(body)
                    body += ("\n" if body else "") + (
                        f"[{self.unit} {page.number} notes]\n"
                        + page.speaker_notes
                    )
            else:
                body, engine = page.text, own_text
            opening = (self.separator if text else "") + "\n".join(marks)
            opening += "\n" if body else ""
            start = len(text) + len(opening)
            text += opening + body
            bodies.append(body)
            pages.append(
                TranscribedPage(
                    page=page.number,
                    start=start,
                    end=len(text),
                    body_end=(
                        start + visual_length
                        if visual_length is not None
                        else None
                    ),
                    images=[sha1 for _place, sha1 in page.images],
                    **fields,
                    provenance=PageProvenance(
                        method=page.method,
                        engine=engine,
                        annotations=page.annotations,
                        reading_input=(
                            page.reading_input
                            if page.method == textlayer.VISION
                            else None
                        ),
                        render_product_sha256=(
                            page.render_product_sha256
                            if page.method == textlayer.VISION
                            else None
                        ),
                        native_layout=native_layout,
                    ),
                )
            )
        self.last_resolution = resolve_language(
            "\n\n".join(body for body in bodies if body),
            self.language,
            fallback=self.fallback_language,
        )
        result = Transcription(
            artifact=artifact,
            text=text,
            language=self.last_resolution.code,
            engine=engine_name,
            pages=pages,
            flag=flag,
        )
        if read.sources is not None:
            from yizkr.pipeline.container_sources import source_context

            result.source_context = source_context(result, read.sources)
        return result


class PdfPageTranscriber(PagedTranscriber):
    """A PDF read page by page (yizkr.pipeline.textlayer): each page from
    its text layer where it has a usable one, by the vision engine where
    it does not; and independently bound image sources from the common
    inventory read on their own, regardless of page route. It gives None
    when there is no native text or independent image to read; the caller
    reads a checked bitmap-only PDF in one vision
    call. Exclusion enforcement refuses unreadable or unsafe pages before
    any model input is produced; it never falls back around that refusal."""

    def __init__(
        self,
        client: Callable[[], LlmClient],
        language: str = "en",
        fallback_language: str = "en",
        excluded: Callable[..., bool] | None = None,
        *,
        inventory: PdfInventory | None = None,
    ) -> None:
        super().__init__(client, language, fallback_language, excluded)
        self.inventory = inventory

    def _read(self, media_path: Path, directory: Path) -> Any:
        from yizkr.pipeline import textlayer

        read = textlayer.read_pages(
            media_path,
            directory,
            excluded=self.excluded,
            inventory=self.inventory,
        )
        if read is None or (not read.by_own_text and not read.images):
            return None
        return read

    def _engines(self) -> tuple[str, str]:
        from yizkr.pipeline import textlayer

        method = f"{textlayer.METHOD}/{textlayer.VERSION}"
        return f"{PDF_PAGES}:{method}", f"{method} ({textlayer.LIBRARY})"


class DeckTranscriber(PagedTranscriber):
    """Read native slides and independent images, with explicit slide vision.

    The default reads each slide from XML behind its `[Slide N]` marker.
    An optional selection replaces only admitted container-owned visual
    bodies with checked vision readings, keeping native notes separate.
    Images retain their independent readings. Native slides are joined by
    one line break.
    """

    unit = "Slide"
    separator = "\n"

    def __init__(
        self,
        client: Callable[[], LlmClient],
        language: str = "en",
        fallback_language: str = "en",
        excluded: Callable[..., bool] | None = None,
        *,
        content: PresentationContent | None = None,
        slide_vision: SlideVisionRequest | None = None,
    ) -> None:
        if slide_vision is not None and excluded is None:
            raise ValueError(
                "slide vision requires a current exclusion predicate"
            )
        super().__init__(client, language, fallback_language, excluded)
        self.content = content
        self.slide_vision = slide_vision
        self.slide_vision_proof: SlideVisionProof | None = None
        self.slide_routing: dict[str, Any] | None = None
        self._slide_routing_source: Path | None = None
        self._slide_routing_images: tuple[Path, dict] | None = None

    def _read(self, media_path: Path, directory: Path) -> Any:
        from yizkr.pipeline.presentation import slide_pages, unpack_pptx

        content = self.content or unpack_pptx(media_path)
        if (
            content.inventory is None
            or content.inventory.source != ArtifactRef.from_path(media_path)
        ):
            raise ValueError("prepared presentation belongs to another source")
        read = slide_pages(content, directory, excluded=self.excluded)
        if self.slide_vision is not None:
            from yizkr.pipeline.slide_reading import (
                resolve_slide_vision,
                select_slide_vision,
                slide_image_inputs,
            )

            effective, self.slide_routing = resolve_slide_vision(
                media_path,
                content,
                self.slide_vision,
                excluded=self.excluded,
            )
            self._slide_routing_source = media_path
            if self.slide_routing is not None:
                self._slide_routing_images = (
                    directory,
                    slide_image_inputs(read),
                )
                for decision in self.slide_routing["slides"]:
                    if decision["limitations"]:
                        read.notes.append(
                            "slide visual reading unsupported: "
                            f"slide {decision['position']} "
                            f"({', '.join(decision['limitations'])})"
                        )
            if effective is not None:
                self.slide_vision_proof = select_slide_vision(
                    media_path,
                    directory,
                    content,
                    read,
                    effective,
                    excluded=self.excluded,
                )
            self.content = content
        return read

    def _before_vision(self, path: Path) -> None:
        if self.slide_vision_proof is not None:
            self.slide_vision_proof.before_vision(path)
        elif self.slide_routing is not None:
            self._verify_slide_routing(path)

    def _read_page_by_vision(self, page) -> Transcription:
        if page.native_blocks is None:
            return super()._read_page_by_vision(page)
        from yizkr.pipeline.slide_layout_reading import NativeLayoutTranscriber

        reader = NativeLayoutTranscriber(
            self._client(),
            page.native_blocks,
            language=self.language,
            fallback_language=self.fallback_language,
            before_read=self._before_vision,
        )
        return reader.transcribe(page.vision)

    def _verify_slide_routing(self, path: Path | None = None) -> None:
        from yizkr.pipeline.slide_reading import (
            resolve_slide_vision,
            verify_slide_image_inputs,
        )

        _, current = resolve_slide_vision(
            self._slide_routing_source,
            self.content,
            self.slide_vision,
            excluded=self.excluded,
        )
        if current != self.slide_routing:
            raise ValueError("slide routing changed during reading")
        directory, inputs = self._slide_routing_images
        verify_slide_image_inputs(
            self.content, directory, inputs, excluded=self.excluded, path=path
        )

    def transcribe(self, media_path: Path) -> Transcription | None:
        self.slide_vision_proof = None
        self.slide_routing = None
        self._slide_routing_source = None
        self._slide_routing_images = None
        result = super().transcribe(media_path)
        try:
            if self.slide_vision_proof is not None:
                self.slide_vision_proof.verify()
            if self.slide_routing is not None:
                self._verify_slide_routing()
        except BaseException:
            if result is not None and result.reading is not None:
                result.reading.close()
            raise
        return result

    def _engines(self) -> tuple[str, str]:
        return DECK_ENGINE, DECK_ENGINE


class HtrPlatformAdapter:
    """Handwritten-text-recognition platform adapter: a stub that raises.

    LLM vision is sufficient for handwriting, so no HTR platform is
    integrated; the `llm` and `textfile` engines transcribe instead.
    """

    def __init__(self, platform: str = "transkribus") -> None:
        self.platform = platform

    def transcribe(self, media_path: Path) -> Transcription:
        raise NotImplementedError(
            f"HTR adapter for {self.platform!r} is a stub and not "
            f"implemented. Use the llm or textfile engine instead."
        )
