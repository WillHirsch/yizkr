"""A driver's slide-vision selection, held without a driver: the request
each document's reading takes, the selection's fit to the documents found,
the run manifest's record of it, the check of a saved slide reading, the
render workspace it is given, and the estimate's workspace, which leaves
the saved one as it is."""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures import example_universe as u
from tests.fixtures import slides
from yizkr.claims import ArtifactRef
from yizkr.core.corpus import ExclusionList
from yizkr.pipeline.container_lifecycle import ContainerPreparations
from yizkr.pipeline.document_state import DocumentRun
from yizkr.pipeline.estimate import TemporarySlideWorkspace
from yizkr.pipeline.media_stages import MediaReadRequest, read_media
from yizkr.pipeline.rundir import ScratchRefused
from yizkr.pipeline.slide_reading import SlideVisionSelection
from yizkr.pipeline.slide_vision import RenderWorkspace, SlideVision

DECK = "library-talk-2018.pptx"


def containers() -> ContainerPreparations:
    return ContainerPreparations(lambda: ExclusionList())


def document(tmp_path: Path, name: str = DECK, data=None) -> DocumentRun:
    folder = tmp_path / "corpus"
    folder.mkdir(exist_ok=True)
    source = folder / name
    if name.endswith(".pptx"):
        source.write_bytes(data or slides.native_presentation())
    else:
        source.write_text(u.SOURCES[0].text)
    return DocumentRun(source, tmp_path / "state")


def recorded(doc: DocumentRun) -> DocumentRun:
    """The document's directory as a run leaves it, with its record and
    its state, read again."""
    doc.dir.mkdir(parents=True, exist_ok=True)
    doc.derivations.begin()
    doc.state.content_sha1 = doc.sha1
    doc.save()
    return DocumentRun(doc.source, doc.dir.parent)


def native_reading(doc: DocumentRun, prepared: ContainerPreparations):
    """The deck read from its slide XML alone, with no model."""

    def no_client():
        pytest.fail("a native deck reading needs no model")

    with read_media(
        MediaReadRequest(
            source=doc.source,
            route="paged",
            expected_artifact=ArtifactRef(sha1=doc.sha1),
            prepared=prepared.preparation(doc),
            excluded=prepared.excluded,
        ),
        no_client,
    ) as result:
        return result.transcription


class Elsewhere(RenderWorkspace):
    """A workspace of its own for observation and reading, which records
    whether the selection picked any slide when each was asked for."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.asked: list[tuple[str, bool]] = []

    @contextlib.contextmanager
    def observed(self, doc, selects):
        self.asked.append(("observed", selects()))
        yield self.directory

    @contextlib.contextmanager
    def reading(self, doc, selects):
        self.asked.append(("reading", selects()))
        yield self.directory


@pytest.mark.parametrize(
    "selection",
    [
        {"0" * 40: {"positions": [1]}},
        {"not-a-source-sha1": SlideVisionSelection((1,))},
    ],
    ids=["not-a-selection", "not-an-owner"],
)
def test_a_selection_is_checked_when_it_is_built(selection):
    with pytest.raises(ValueError):
        SlideVision(selection, containers())


def test_a_run_reads_a_selected_deck_in_the_document_s_own_workspace(
    tmp_path,
):
    doc = document(tmp_path)
    vision = SlideVision({doc.sha1: SlideVisionSelection((1,))}, containers())
    request = vision.request(doc)
    assert request.positions == (1,)
    assert request.directory == doc.dir / "slide-render-workspace"
    with vision.reading(doc) as reading:
        assert reading == request


def test_an_unselected_document_has_no_request(tmp_path):
    doc = document(tmp_path)
    vision = SlideVision({"0" * 40: SlideVisionSelection((1,))}, containers())
    assert vision.request(doc) is None
    assert vision.dependencies(doc) is None
    with vision.reading(doc) as reading:
        assert reading is None
    vision.restore(doc)
    assert not doc.dir.exists()


def test_a_correction_takes_precedence_unless_its_directory_is_set_aside(
    tmp_path,
):
    doc = recorded(document(tmp_path))
    doc.correction.write_text(u.SOURCES[0].text)
    selection = {doc.sha1: SlideVisionSelection((1,))}
    vision = SlideVision(selection, containers())
    assert vision.request(doc) is None
    lines: list[str] = []
    vision.validate([doc], lines.append)
    assert len(lines) == 1 and doc.sha1[:12] in lines[0]
    # a directory recorded for other bytes is set aside, its correction
    # with it, so the deck is read with its selection
    doc.state.content_sha1 = "0" * 40
    doc.save()
    obsolete = DocumentRun(doc.source, doc.dir.parent)
    assert vision.request(obsolete).positions == (1,)
    lines.clear()
    vision.validate([obsolete], lines.append)
    assert lines == []


@pytest.mark.parametrize("kind", ["absent", "text", "unreadable"])
def test_a_selection_that_does_not_fit_the_documents_is_refused(
    tmp_path, kind
):
    deck = document(tmp_path)
    found, owner = [deck], "0" * 40
    if kind == "text":
        letter = document(tmp_path, "a-letter.txt")
        found, owner = [deck, letter], letter.sha1
    elif kind == "unreadable":
        # a selected deck whose state.json cannot be read
        deck.dir.mkdir(parents=True)
        deck.state_path.write_text("{not json")
        unread = DocumentRun(deck.source, deck.dir.parent)
        assert unread.unreadable is not None
        found, owner = [unread], unread.sha1
    vision = SlideVision({owner: SlideVisionSelection((1,))}, containers())
    with pytest.raises(ScratchRefused):
        vision.validate(found, lambda *args: None)
    if kind == "text":
        with pytest.raises(ScratchRefused):
            vision.request(found[-1])


def test_an_unreadable_unrelated_source_is_left_to_its_own_stages(tmp_path):
    deck = document(tmp_path)
    gone = document(tmp_path, "a-letter.txt")
    gone.source.unlink()
    vision = SlideVision({deck.sha1: SlideVisionSelection((1,))}, containers())
    vision.validate([gone, deck], lambda *args: None)


def test_the_manifest_records_each_selection_by_its_owner_in_order():
    first, second = (
        SlideVisionSelection((2,)),
        SlideVisionSelection(mode="layout"),
    )
    vision = SlideVision({"b" * 40: first, "a" * 40: second}, containers())
    assert list(vision.configuration().items()) == [
        ("a" * 40, second.configuration()),
        ("b" * 40, first.configuration()),
    ]
    assert SlideVision(None, containers()).configuration() == {}


def test_the_workspace_given_is_asked_for_observation_and_holds_the_reading(
    tmp_path,
):
    doc = document(
        tmp_path, data=slides.layout_presentation(arrangement="simple")
    )
    workspace = Elsewhere(tmp_path / "elsewhere")
    selection = {doc.sha1: SlideVisionSelection(mode="layout")}
    vision = SlideVision(selection, containers(), workspace)
    # the request and the saved reading keep to the saved workspace
    assert vision.request(doc).directory == doc.dir / "slide-render-workspace"
    dependencies = vision.dependencies(doc)
    assert dependencies["slide_routing"]["positions"] == []
    with vision.reading(doc) as reading:
        assert reading.directory == workspace.directory
    # a layout that picks no slide says so to the workspace
    assert workspace.asked == [("observed", False), ("reading", False)]
    explicit = SlideVision(
        {doc.sha1: SlideVisionSelection((1,))}, containers(), workspace
    )
    with explicit.reading(doc) as reading:
        assert reading.directory == workspace.directory
    assert workspace.asked[-1] == ("reading", True)


@pytest.mark.parametrize("fresh", [False, True], ids=["standing", "fresh"])
def test_the_estimate_observes_and_reads_without_changing_the_saved_workspace(
    tmp_path, fresh
):
    doc = document(tmp_path)
    saved = doc.dir / "slide-render-workspace"
    saved.mkdir(parents=True)
    (saved / "slide-renders.json").write_text("saved renders")
    workspace = TemporarySlideWorkspace(lambda _doc: fresh)
    # a standing directory's renders are observed where they are; a
    # document the run starts afresh has none to observe
    with workspace.observed(doc, lambda: True) as observed:
        assert (observed == saved) is not fresh
        assert [path.name for path in observed.iterdir()] == (
            [] if fresh else ["slide-renders.json"]
        )
    # a reading renders in a copy of the standing renders, or in an empty
    # workspace, kept only while the reading lasts
    with workspace.reading(doc, lambda: True) as reading:
        assert reading != saved
        assert (reading / "slide-renders.json").exists() is not fresh
        reading.mkdir(parents=True, exist_ok=True)
        (reading / "slide-renders.json").write_text("renders made again")
    assert not reading.exists()
    assert [path.name for path in saved.iterdir()] == ["slide-renders.json"]
    assert (saved / "slide-renders.json").read_text() == "saved renders"
    # a selection that picks no slide needs no workspace of its own
    with (
        workspace.observed(doc, lambda: False) as observed,
        workspace.reading(doc, lambda: False) as reading,
    ):
        assert observed == reading == saved


@pytest.mark.parametrize("operation", ["dependencies", "reading_failure"])
def test_selected_inputs_that_cannot_be_inspected_are_refused(
    tmp_path, operation
):
    doc = document(tmp_path)
    prepared = containers()
    reading = native_reading(doc, prepared)
    selection = {doc.sha1: SlideVisionSelection(mode="layout")}
    vision = SlideVision(selection, prepared)
    doc.source.unlink()
    with pytest.raises(ScratchRefused):
        if operation == "dependencies":
            vision.dependencies(doc)
        else:
            vision.reading_failure(doc, reading)


def test_a_saved_reading_is_checked_against_the_deck_s_selection(tmp_path):
    doc = document(tmp_path)
    prepared = containers()
    reading = native_reading(doc, prepared)
    unselected = SlideVision({}, prepared)
    assert unselected.reading_failure(doc, reading) is None
    layout = SlideVision(
        {doc.sha1: SlideVisionSelection(mode="layout")}, prepared
    )
    # read with no selection, the reading has no slide routing report
    assert layout.reading_failure(doc, reading) is not None
    reading.pages[0].provenance.method = "vision"
    assert unselected.reading_failure(doc, reading) is not None
    # a document that is no deck has no slide reading to check
    letter = document(tmp_path, "a-letter.txt")
    assert unselected.reading_failure(letter, reading) is None


def test_the_component_does_not_import_the_driver():
    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, yizkr.pipeline.slide_vision; "
            "sys.exit('yizkr.pipeline.scratch' in sys.modules)",
        ],
        check=False,
    )
    assert found.returncode == 0
