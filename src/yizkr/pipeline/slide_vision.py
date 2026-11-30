"""A driver's slide-vision selection, and where its slides are rendered.

`SlideVision` holds the selection a driver is configured with: for each
deck it names, by the SHA-1 of its bytes, the slides to read by vision
(slide_reading.SlideVisionSelection). It answers for a document: the
request its reading takes, or none; whether the selection fits the
documents found; what a reading of the selected slides depends on; the
restoration of their verified render bytes into the prepared inventory;
and why a saved slide reading no longer stands. It reads each document's
prepared container and the never-ingest predicate from the
ContainerPreparations it is given, at every call, so it observes the list
as discovery expands it.

Where the selected slides are rendered is an argument, a RenderWorkspace:
a run renders, observes and checks them in the document's own
`slide-render-workspace/` directory, and the call estimate
(yizkr.pipeline.estimate) gives a workspace of its own, which keeps
rendering out of the run's directories. Neither class takes a driver, and
the driver decides when each operation runs. The refusal of a selection
that does not fit a document, or of selected inputs or a saved reading
that cannot be inspected, is a ScratchRefused, as the driver's own are. A
selection keyed by anything but a SHA-1 or holding anything but
SlideVisionSelection values, and a render product that restoration finds
missing or stale, raise ValueError.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from yizkr.claims import ArtifactRef
from yizkr.pipeline.document_state import (
    PAGED,
    DocumentRun,
    route_transcription,
    set_aside_reason,
)
from yizkr.pipeline.rundir import ScratchRefused
from yizkr.pipeline.slide_reading import (
    SlideVisionRequest,
    SlideVisionSelection,
    resolve_slide_vision,
    restore_slide_render_representations,
    slide_vision_dependencies,
    slide_vision_reading_failure,
)
from yizkr.pipeline.slide_renderer import SlideRenderError
from yizkr.pipeline.slide_renders import inspect_slide_renders
from yizkr.pipeline.textlayer import VISION

if TYPE_CHECKING:
    from yizkr.pipeline.container_lifecycle import ContainerPreparations
    from yizkr.pipeline.transcribe import Transcription

# the directory, in a document's directory, that a run renders the
# document's selected slides in
WORKSPACE = "slide-render-workspace"


class RenderWorkspace:
    """Where a document's selected slides are rendered, for each use.

    This one is a run's: the document's own WORKSPACE for every use, so
    its renders are kept across the run's invocations. A caller that must
    leave the run's directories as they are gives a subclass. `observed`
    and `reading` hold their workspace only while the use lasts; `selects`
    says whether the selection picks any of the document's slides, which
    a layout selection may not, and a workspace that does not need the
    answer never asks it."""

    def saved(self, doc: DocumentRun) -> Path:
        """The workspace the document's directory keeps: the one its saved
        reading was made in, which restoration and the check of that
        reading read."""
        return doc.dir / WORKSPACE

    def observed(
        self, doc: DocumentRun, selects: Callable[[], bool]
    ) -> AbstractContextManager[Path]:
        """The workspace whose renders the dependency fingerprint
        observes."""
        return nullcontext(self.saved(doc))

    def reading(
        self, doc: DocumentRun, selects: Callable[[], bool]
    ) -> AbstractContextManager[Path]:
        """The workspace a reading renders the selected slides in and
        reads them from."""
        return nullcontext(self.saved(doc))


@contextlib.contextmanager
def _inspecting() -> Iterator[None]:
    """Refuse the selected slides' inputs when they cannot be inspected."""
    try:
        yield
    except (OSError, ValueError, SlideRenderError) as exc:
        raise ScratchRefused(
            f"cannot inspect selected slide inputs: {exc}"
        ) from exc


class SlideVision:
    """The slides a driver reads by vision, deck by deck.

    `selection` maps the SHA-1 of each selected deck's bytes to its
    SlideVisionSelection; `containers` gives each document's prepared
    container and the never-ingest predicate; `workspace` says where the
    selected slides are rendered, the run's RenderWorkspace by default."""

    def __init__(
        self,
        selection: Mapping[str, SlideVisionSelection] | None,
        containers: ContainerPreparations,
        workspace: RenderWorkspace | None = None,
    ) -> None:
        self._selection = dict(selection or {})
        for owner, chosen in self._selection.items():
            ArtifactRef(sha1=owner)
            if not isinstance(chosen, SlideVisionSelection):
                raise ValueError(
                    "slide vision needs SlideVisionSelection values"
                )
        self.containers = containers
        self.workspace = workspace or RenderWorkspace()

    def configuration(self) -> dict[str, Any]:
        """Each selection's configuration, by its deck's SHA-1 in sorted
        order, as run.json records it (`config.slide_vision`, a setting the
        run keeps); empty when nothing is selected."""
        return {
            owner: chosen.configuration()
            for owner, chosen in sorted(self._selection.items())
        }

    def request(self, doc: DocumentRun) -> SlideVisionRequest | None:
        """The request a reading of the document takes, in the saved
        workspace, or None: nothing selects the document, or a curator's
        correction is its transcription. A correction in a directory the
        driver sets aside (document_state.set_aside_reason) is not, since
        the document starts afresh. A selected document that is not a deck
        read page by page is refused."""
        chosen = self._selection.get(doc.sha1)
        if chosen is None:
            return None
        route = route_transcription(
            doc.source,
            None if set_aside_reason(doc) is not None else doc.correction,
        )
        if doc.kind == "presentation" and route == "correction":
            return None
        if doc.kind != "presentation" or route != PAGED:
            raise ScratchRefused("slide vision requires a paged PPTX source")
        return chosen.request(self.workspace.saved(doc))

    def validate(
        self, docs: Sequence[DocumentRun], log: Callable[..., None]
    ) -> None:
        """Refuse a selection that does not fit the documents found, before
        anything is dispatched: one that names an unreadable or non-PPTX
        source, or a source absent from the eligible corpus. A selected
        deck whose curator's correction takes precedence is logged."""
        if not self._selection:
            return
        selected = set(self._selection)
        for doc in docs:
            try:
                owner = doc.sha1
            except OSError:
                # An unreadable unrelated source still fails only its own
                # stages. A requested owner absent from the eligible set is
                # refused below, rather than silently ignored.
                continue
            if owner not in self._selection:
                continue
            if doc.unreadable is not None or doc.kind != "presentation":
                raise ScratchRefused(
                    "slide vision selects an unreadable or non-PPTX source"
                )
            if self.request(doc) is None:
                log(
                    f"  {owner[:12]}: curator correction takes precedence "
                    "over the configured slide vision selection"
                )
            selected.discard(owner)
        if selected:
            raise ScratchRefused(
                "slide vision selects sources absent from the eligible corpus"
            )

    def _selects(self, doc: DocumentRun, request: SlideVisionRequest) -> bool:
        """Whether the request picks any of the document's slides."""
        selected, _report = resolve_slide_vision(
            doc.source,
            self.containers.presentation(doc),
            request,
            excluded=self.containers.excluded,
        )
        return selected is not None

    def dependencies(self, doc: DocumentRun) -> dict[str, Any] | None:
        """What a reading of the document's selected slides depends on, for
        its transcription's processing dependencies: the selection's
        configuration, a layout selection's routing report and the render
        product's inputs, observed in the workspace's `observed`
        directory (slide_reading.slide_vision_dependencies); None for a
        document with no request. Inputs that cannot be inspected are
        refused."""
        request = self.request(doc)
        if request is None:
            return None

        def selects() -> bool:
            with _inspecting():
                return self._selects(doc, request)

        with self.workspace.observed(doc, selects) as directory, _inspecting():
            return slide_vision_dependencies(
                doc.source,
                self.containers.presentation(doc),
                replace(request, directory=directory),
                excluded=self.containers.excluded,
            )

    @contextlib.contextmanager
    def reading(self, doc: DocumentRun) -> Iterator[SlideVisionRequest | None]:
        """The request a reading of the document takes, its slides rendered
        in the workspace's `reading` directory while the reading lasts;
        None for a document with no request."""
        request = self.request(doc)
        if request is None:
            yield None
            return
        with self.workspace.reading(
            doc, lambda: self._selects(doc, request)
        ) as directory:
            yield replace(request, directory=directory)

    def restore(self, doc: DocumentRun) -> None:
        """Carry the verified render bytes of the document's selected
        slides, from the saved workspace, into its prepared inventory, in
        memory (slide_reading.restore_slide_render_representations).
        Nothing for a document with no request or a selection that picks
        no slide; a render product that is missing or stale raises
        ValueError."""
        request = self.request(doc)
        if request is None:
            return
        content = self.containers.presentation(doc)
        excluded = self.containers.excluded
        request, _report = resolve_slide_vision(
            doc.source, content, request, excluded=excluded
        )
        if request is None:
            return
        product = inspect_slide_renders(
            doc.source,
            request.directory,
            excluded=excluded,
            settings=request.settings,
            prepared=content,
        )
        if product is None:
            raise ValueError("slide render product is missing or stale")
        restore_slide_render_representations(
            content, product, request.directory, excluded=excluded
        )

    def reading_failure(
        self, doc: DocumentRun, transcription: Transcription
    ) -> str | None:
        """Why a deck's saved reading no longer stands for its selection,
        or None; None for any other document. A selected deck's reading is
        checked against its current selection, renders and sources in the
        saved workspace (slide_reading.slide_vision_reading_failure), and
        refused when they cannot be inspected; an unselected deck's must
        read no slide by vision."""
        if doc.kind != "presentation":
            return None
        request = self.request(doc)
        if request is None:
            if any(
                page.provenance.method == VISION
                for page in transcription.pages or ()
            ):
                return "slide vision is no longer selected"
            return None
        try:
            return slide_vision_reading_failure(
                doc.source,
                transcription,
                self.containers.presentation(doc),
                request,
                excluded=self.containers.excluded,
            )
        except (OSError, ValueError, SlideRenderError) as exc:
            raise ScratchRefused(
                f"cannot inspect saved slide reading: {exc}"
            ) from exc
