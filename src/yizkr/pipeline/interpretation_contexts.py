"""The interpretation contexts of a run's documents, and the container
readings they are built from.

An image that a container places as a whole page is interpreted with the
readings around it: its interpretation context. What one context holds,
and how it is built from the readings it is given, is
yizkr.pipeline.interpretation_context's. That module is one of the
extraction and critique stages' processing resources
(yizkr.pipeline.stage_planning), so an edit to it changes the processing
fingerprint of every extraction and critique view; this module is not
one of them. `InterpretationContexts` keeps
what a run needs to build them: the containers that place each source as
a page (the parent index, made anew from the documents each discovery
finds), the reading of each container whose transcription has completed
since, and the context last built for each document. A context reads a
container's pages, and the readings of its images, only once the
container's reading has completed; until then the container is a gap. A
context is published as the document's `interpretation-context.json`,
with its content hash in the document's derivation record, so the
extraction and critique made from it stand only while it does.

Where a container's image readings come from is the caller's to say
(`ImageReadings`): a run takes those the container's directory keeps that
pass the saved-reading check (`saved_image_readings`); the call estimate
takes first those it counted with the container's transcription. The
class takes no driver: the scratch driver and the call estimate
(yizkr.pipeline.estimate) hold one each and decide when each operation
runs. The driver holds a source's extraction while the transcription of a
container that places it is yet to end (`waits`).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from yizkr.claims import ArtifactRef
from yizkr.pipeline.document_state import DocumentRun, _write_view
from yizkr.pipeline.stages import content_hash

if TYPE_CHECKING:
    from yizkr.pipeline.container_lifecycle import ContainerPreparations
    from yizkr.pipeline.container_sources import ContainerSources
    from yizkr.pipeline.interpretation_context import InterpretationContext
    from yizkr.pipeline.reading_checks import ReadingChecks
    from yizkr.pipeline.transcribe import Transcription

# The readings of the images a container places, by the SHA-1 of each
# image, given the container and its current source projection.
ImageReadings = Callable[
    [DocumentRun, "ContainerSources"], Mapping[str, "Transcription"]
]


def saved_image_readings(checks: ReadingChecks) -> ImageReadings:
    """The image readings a container's directory keeps: those of its
    readable sources whose saved reading `checks` finds nothing wrong with
    (ReadingChecks.image_failure). A reading that cannot be read is left
    out, and the context builder records the gap."""

    def images(
        parent: DocumentRun, sources: ContainerSources
    ) -> dict[str, Transcription]:
        from yizkr.pipeline.transcribe import Transcription

        found = {}
        for owner, source in sources.sources.items():
            if (
                source.readable
                and source.reading_path is not None
                and checks.image_failure(parent, owner) is None
            ):
                with contextlib.suppress(OSError, ValueError):
                    found[owner] = Transcription.model_validate_json(
                        (parent.dir / source.reading_path).read_bytes()
                    )
        return found

    return images


class InterpretationContexts:
    """The parent index, the containers' completed readings and the
    documents' contexts, for the documents last indexed.

    `containers` gives each document's current source projection, which
    the index and every context are made from; `images` gives the
    readings of a container's images that a context may use."""

    def __init__(
        self, containers: ContainerPreparations, images: ImageReadings
    ) -> None:
        self._containers = containers
        self._images = images
        # source SHA-1 -> the containers that place it as a whole page, in
        # their SHA-1s' order. Frozen from every admitted current container
        # before reading begins, so that the discovery of excerpt readings
        # does not choose a context's scope.
        self._parents: dict[str, tuple[DocumentRun, ...]] = {}
        # container SHA-1 -> its reading, completed since the index was made
        self._readings: dict[str, Transcription | None] = {}
        # document SHA-1 -> its context as last built; None when it has none
        self._contexts: dict[str, InterpretationContext | None] = {}

    def index(self, docs: Sequence[DocumentRun]) -> None:
        """Index the containers that place each source as a whole page,
        from the current source projection of each document discovery
        found, and forget every reading and context recorded before. An
        unreadable document places nothing, and nor does one whose
        preparation fails, which supplies no verified correspondence."""
        from yizkr.pipeline.container_sources import image_page_source

        parents: dict[str, dict[str, DocumentRun]] = {}
        seen = set()
        for doc in docs:
            if doc.unreadable is not None or doc.sha1 in seen:
                continue
            seen.add(doc.sha1)
            try:
                projection = self._containers.container_sources(doc)
            except Exception:
                continue
            if projection is None:
                continue
            for body in projection.inventory.parts:
                if body.kind != "page_body":
                    continue
                located = image_page_source(projection, body)
                if located is not None:
                    source, _part, _placement = located
                    parents.setdefault(source.owner.sha1, {})[doc.sha1] = doc
        self._parents = {
            owner: tuple(values[key] for key in sorted(values))
            for owner, values in parents.items()
        }
        self._contexts = {}
        self._readings = {}

    def parents(self, doc: DocumentRun) -> tuple[DocumentRun, ...]:
        """The containers that place the document as a whole page, in
        their SHA-1s' order; none for a document no container places."""
        return self._parents.get(doc.sha1, ())

    def every_parent(self) -> tuple[DocumentRun, ...]:
        """Every container that places some indexed source as a whole
        page, once each, in their SHA-1s' order."""
        found = {
            parent.sha1: parent
            for group in self._parents.values()
            for parent in group
        }
        return tuple(found[sha1] for sha1 in sorted(found))

    def waits(
        self, doc: DocumentRun, stage: str, unread: Collection[str]
    ) -> bool:
        """Whether the document's stage waits for a container's reading:
        its extraction does while any container that places it is among
        `unread`, the SHA-1s of the documents whose transcription is yet
        to end, since its context is built from their completed readings.
        Its critique comes after its extraction."""
        return stage == "extraction" and any(
            parent.sha1 in unread for parent in self.parents(doc)
        )

    def record(
        self, container: DocumentRun, reading: Transcription | None
    ) -> None:
        """Keep the container's completed reading: the contexts built
        after this, of the sources it places, read it."""
        self._readings[container.sha1] = reading

    def drop(self, container: DocumentRun) -> None:
        """Forget the container's reading: until another is recorded, a
        context built has a gap where the container's pages would be."""
        self._readings.pop(container.sha1, None)

    def reading(self, container: DocumentRun) -> Transcription | None:
        """The container's completed reading as last recorded, or None."""
        return self._readings.get(container.sha1)

    def build(
        self, doc: DocumentRun, transcription: Transcription
    ) -> InterpretationContext | None:
        """The document's context, built from its reading `transcription`
        and the completed readings of the containers that place it, and
        kept as its last built context (`context`); None for a document no
        container places. A container with no completed reading, or whose
        preparation is unavailable, is a gap: no file stands in for a
        reading not recorded. Nothing is written."""
        parents = self.parents(doc)
        context = self._assemble(transcription, parents) if parents else None
        self._contexts[doc.sha1] = context
        return context

    def _assemble(
        self, transcription: Transcription, parents: Sequence[DocumentRun]
    ) -> InterpretationContext:
        from yizkr.pipeline.interpretation_context import (
            ContainerReadings,
            ContextGap,
            build_interpretation_context,
        )

        containers, unavailable = [], []
        for parent in parents:
            try:
                sources = self._containers.container_sources(parent)
            except Exception:
                sources = None
            if sources is None:
                unavailable.append(
                    ContextGap(
                        container=ArtifactRef(sha1=parent.sha1),
                        reason="container preparation unavailable",
                    )
                )
                continue
            reading = self.reading(parent)
            images = (
                self._images(parent, sources) if reading is not None else {}
            )
            containers.append(ContainerReadings(sources, reading, images))
        context = build_interpretation_context(transcription, containers)
        return context.model_copy(
            update={"gaps": (*context.gaps, *unavailable)}
        )

    def built(self, doc: DocumentRun) -> bool:
        """Whether the document's context has been built since the
        documents were last indexed, as None or as a context."""
        return doc.sha1 in self._contexts

    def context(self, doc: DocumentRun) -> InterpretationContext | None:
        """The document's context as last built: None when it has none,
        and when none has been built since the documents were last
        indexed (`built` tells the two apart)."""
        return self._contexts.get(doc.sha1)

    def publish(
        self, doc: DocumentRun, context: InterpretationContext | None
    ) -> None:
        """Publish the context as the document's interpretation-context.json,
        with its content hash in the document's derivation record, leaving
        an identical file as it is; for None, remove the file and its
        record, if there is one."""
        path = doc.interpretation_context
        if context is None:
            if path.exists():
                path.unlink()
                doc.derivations.forget(path)
        else:
            data = context.model_dump(mode="json")
            _write_view(path, json.dumps(data, indent=2, sort_keys=True))
            doc.derivations.set_content(path.name, content_hash(data))
