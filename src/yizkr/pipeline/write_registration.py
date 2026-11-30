"""A document's registration as its write begins.

`WriteRegistration` registers each document the write takes, on a
registrar of its own (yizkr.pipeline.registrar): its artifact item, found
or made by the SHA-1 of the source's bytes; for a deck, its slides as page
fragments; and for a deck or a PDF, the image sources its common container
inventory binds (yizkr.pipeline.container_sources), each by the SHA-1 of
its own bytes and part of the container on each slide or page that paints
it. An excerpt is registered as the derived medium of each container that
places it, each container registered first. A source that no longer has
the bytes the run read, or that is on the never-ingest list, is refused
before anything is registered or uploaded, and an embedded image the list
names is left out.

What the registrar flags as maybe an older artifact is raised as an alert
of the write on the document (docs/ANOMALIES.md), and the derived media
registered for each container are kept by the container's SHA-1 for the
write of its claims, whose captions may take them as their subject
(yizkr.pipeline.writer).

The component takes no driver. It is built from the run's prepared
containers (yizkr.pipeline.container_lifecycle), the artifact type, the
command an artifact's description names, providers of what a run
replaces after it is built, and a log. The providers give the wiki
client, which a reset drops with its voided login; the never-ingest list,
which discovery replaces with one that also names the images a deck's
globs name; and the run directory, which each invocation opens anew. Each
provider is asked when a registration needs it. The log takes each line
registration logs (the driver forwards it to its own log, as that then
stands). Registration raises no error of the driver's: what the
registrar, the container preparation and the wiki client raise passes
through.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from yizkr.pipeline.document_state import DocumentRun, ExcerptRun

if TYPE_CHECKING:
    from yizkr.core.corpus import ExclusionList
    from yizkr.core.wiki import WikiClient
    from yizkr.pipeline.container_lifecycle import ContainerPreparations
    from yizkr.pipeline.registrar import Registrar, RegistrationFlag
    from yizkr.pipeline.rundir import RunDir


@dataclass(eq=False, kw_only=True)
class WriteRegistration:
    """The write's registration of a run's documents.

    `client` gives the wiki client, `exclusions` the never-ingest list and
    `rundir` the run directory the alerts are raised in, each as it stands
    when a registration asks it. `containers` holds each document's
    prepared container; `artifact_type` is the type of an artifact that is
    neither a deck nor a GEDCOM export; `command` is the command an
    artifact's description says ingested it; `log` takes each line
    registration logs. `media` holds the derived media registered, by the
    SHA-1 of their container: each medium's QID by its SHA-1."""

    client: Callable[[], WikiClient]
    exclusions: Callable[[], ExclusionList | None]
    containers: ContainerPreparations
    artifact_type: str
    command: str
    rundir: Callable[[], RunDir]
    log: Callable[..., Any]
    media: dict[str, dict[str, str]] = field(default_factory=dict, init=False)

    def register(self, doc: DocumentRun) -> str:
        """Register `doc` as its write begins, and return its artifact's
        QID: an excerpt's is the QID of its derived medium.

        Each document has a registrar of its own, which reads the instance
        afresh: a label an earlier write gave an item (a person the writer
        minted, say) is taken, and a deck, its slides and its media are
        registered in one reading. Its flags are raised (raise_flags)
        however the registration ends, those of a registration cut short
        by an error or an interrupt included. An item is flagged on each
        write while the condition holds, whether registration made it or
        found it, so a flag a killed process never raised is raised by the
        next write."""
        from yizkr.pipeline.registrar import Registrar

        registrar = Registrar(self.client(), exclusions=self.exclusions())
        try:
            return self._register_document(registrar, doc)
        finally:
            self.raise_flags(doc, registrar.flags)

    def raise_flags(
        self, doc: DocumentRun, flags: Iterable[RegistrationFlag]
    ) -> None:
        """Raise each flag as an alert of the write on `doc`, its check the
        flag's kind, and log it. The alert holds ids and hashes alone:
        `artifact`, the item; `others`, the items it may be; `medium`, the
        first 12 hex digits of the item's media SHA-1."""
        rundir = self.rundir()
        for flag in flags:
            rundir.alert(
                stage="write",
                check=flag.kind,
                subject=doc.sha1[:12],
                value=True,
                carried=False,
                kind=doc.kind,
                artifact=flag.artifact,
                others=list(flag.others),
                medium=flag.sha1[:12],
            )
            self.log(
                f"  flagged {flag.kind}: item {flag.artifact}, "
                f"against {', '.join(flag.others)}"
            )

    def _register_document(
        self, registrar: Registrar, doc: DocumentRun
    ) -> str:
        """The document's QID, an excerpt's through each of its containers:
        ExcludedMedia when none of them records it."""
        from yizkr.pipeline.registrar import ExcludedMedia

        if not isinstance(doc, ExcerptRun):
            return self._register(registrar, doc)[0]
        found = None
        for container in doc.containers:
            derived = self._register(registrar, container)[1]
            found = found or derived.get(doc.sha1)
        if found is None:
            raise ExcludedMedia(
                f"image {doc.sha1[:12]} is on the never-ingest list, or no "
                "container that places it records it: nothing of it was "
                "registered"
            )
        return found

    def _register(
        self, registrar: Registrar, doc: DocumentRun
    ) -> tuple[str, dict[str, str]]:
        """(the QID of a document that is not an excerpt, its derived
        media's QIDs by SHA-1). The source is checked before its inventory
        is published or anything is asked of the wiki. A deck is a compound
        artifact whose slides are its page fragments, so a claim's locator
        points into a slide."""
        from yizkr.pipeline.container_lifecycle import publish_inventory

        registrar.check_media_source(doc.source, sha1=doc.sha1)
        publish_inventory(doc, self.containers)
        artifact_type = self.artifact_type
        pages = 0
        if doc.kind == "presentation":
            artifact_type = "presentation"
            pages = self.containers.presentation(doc).slide_count
        elif doc.kind == "gedcom":
            artifact_type = "genealogical_report"
        result = registrar.register_artifact(
            doc.source,
            artifact_type=artifact_type,
            title=doc.state.title,
            description=(
                f"ingested by `{self.command}` from {doc.source.name}"
            ),
            pages=pages,
            sha1=doc.sha1,
        )
        sources = self.containers.container_sources(doc)
        derived: dict[str, str] = {}
        if sources is not None:
            derived = registrar.register_container_sources(
                sources, doc.dir, title=doc.state.title
            )
            self.media[doc.sha1] = dict(derived)
            left_out = len(sources.sources) - len(derived)
            self.log(
                f"  derived media: {len(derived)} registered"
                + (
                    f", {left_out} left out (never-ingest list)"
                    if left_out
                    else ""
                )
            )
        return result.artifact_qid, derived
