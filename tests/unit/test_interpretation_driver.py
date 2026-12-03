"""Context readiness and freshness across the ordinary pipeline boundaries."""

import io
from datetime import UTC, datetime

import pytest
from PIL import Image

from tests.fixtures import pdfs
from tests.fixtures.document_processing import make_batch
from tests.unit.test_pdf_exclusions import (
    EXTRACT,
    TITLE,
    RecordingClient,
    scan,
)
from tests.unit.test_run_provenance import fixed_capture  # noqa: F401
from yizkr.claims import ArtifactRef, ClaimBatch, ExtractionRunMetadata
from yizkr.core.corpus import ExclusionList
from yizkr.pipeline import text_stages
from yizkr.pipeline.estimate import CHUNKS, Estimator, _keyed, _Made, _Tally
from yizkr.pipeline.interpretation_contexts import (
    InterpretationContexts,
    saved_image_readings,
)
from yizkr.pipeline.llm import cached_client, open_cache, read_cache
from yizkr.pipeline.scratch import ScratchDriver
from yizkr.pipeline.transcribe import Transcription

pytestmark = pytest.mark.usefixtures("fixed_capture")


def inputs(tmp_path, *, standalone, neighbour=False):
    folder = tmp_path / "sources"
    folder.mkdir()
    if standalone:
        (folder / "0-original.jpg").write_bytes(pdfs.JPEG)
    for number in (1, 2):
        page = pdfs.Page().text(pdfs.lines(TITLE))
        # Distinct containers, with the same original source at actual pages.
        pages = [page] * number
        if neighbour:
            # another original image's page, read on its own, just before it
            pages.append(scan(other_jpeg()))
        pages.append(scan(pdfs.jpeg()))
        (folder / f"{number}-booklet.pdf").write_bytes(pdfs.pdf(pages))
    return folder


def other_jpeg() -> pdfs.Image:
    """A JPEG of the fixture's size whose bytes are not pdfs.JPEG's."""
    data = io.BytesIO()
    Image.linear_gradient("L").resize(pdfs.JPEG_SIZE).save(data, "JPEG")
    width, height = pdfs.JPEG_SIZE
    return pdfs.Image(
        f"/Width {width} /Height {height} /ColorSpace /DeviceGray "
        "/BitsPerComponent 8 /Filter /DCTDecode",
        data.getvalue(),
    )


def driver_for(tmp_path, folder, monkeypatch):
    driver = ScratchDriver(
        folder,
        tmp_path / "run",
        exclusions=ExclusionList(),
        until="extraction",
        log=lambda *_a, **_k: None,
    )
    client = RecordingClient()
    monkeypatch.setattr(driver, "_llm", lambda *_a: client)
    captured = []

    def extract(request, client=None, **kwargs):
        captured.append(request)
        batch = ClaimBatch(
            extraction_run=ExtractionRunMetadata(
                model_identifier="fictional",
                pipeline_version="fictional",
                started_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
        )
        return text_stages.ExtractionResult(
            "complete",
            batch,
            None,
            [],
            [],
            {},
            [],
            (),
            {},
        )

    monkeypatch.setattr(text_stages, "extract", extract)
    docs = driver.documents()
    driver.excerpts.begin(doc.sha1 for doc in docs)
    driver.rundir.start(
        documents=[
            {
                "sha1": doc.sha1,
                "kind": doc.kind,
                "stages": driver._planned(doc),
            }
            for doc in docs
        ]
    )
    pending = driver._stages(docs, driver._canaries(docs))
    return driver, docs, pending, captured


@pytest.mark.parametrize("standalone", [False, True])
def test_first_source_extraction_has_every_matching_container(
    tmp_path,
    monkeypatch,
    standalone,
):
    folder = inputs(tmp_path, standalone=standalone)
    driver, docs, pending, captured = driver_for(tmp_path, folder, monkeypatch)
    stop, left = driver._dispatch(pending)
    assert stop is None and left == []
    contexts = [request for request in captured if request.context is not None]
    assert len(contexts) == 1  # one owner, including a standalone duplicate
    (request,) = contexts
    assert request.transcription.record().pages[0].text == EXTRACT
    assert {group.container.sha1 for group in request.context.groups} == {
        doc.sha1 for doc in docs if doc.kind == "pdf"
    }
    assert request.context.has_context
    assert not request.context.gaps
    if standalone:
        assert request.transcription.source_context is None
    events = driver.rundir.events()
    extracted = next(
        i
        for i, event in enumerate(events)
        if event.get("subject") == request.artifact.sha1
        and event.get("stage") == "extraction"
        and event["event"] == "started"
    )
    # the target is the standalone image, or the excerpt the containers make
    target = next(
        doc
        for doc in [*docs, *driver.excerpts.found().values()]
        if doc.sha1 == request.artifact.sha1
    )
    parents = driver.interpretation.parents(target)
    assert parents
    for parent in parents:
        assert (
            sum(
                event.get("subject") == parent.sha1
                and event.get("stage") == "transcription"
                and event["event"] == "done"
                for event in events
            )
            == 1
        )
        assert any(
            event.get("subject") == parent.sha1
            and event.get("stage") == "transcription"
            and event["event"] == "done"
            for event in events[:extracted]
        )


@pytest.mark.parametrize("action", ["pause", "abort"])
def test_parent_control_holds_dependent_source_without_spinning(
    tmp_path,
    monkeypatch,
    action,
):
    folder = inputs(tmp_path, standalone=True)
    driver, _docs, pending, captured = driver_for(
        tmp_path, folder, monkeypatch
    )
    driver.rundir.request(action, kind="pdf")
    waits = []

    def resume(stops, announced):
        waits.append(stops)
        assert not captured
        driver.rundir.request("resume", kind="pdf")

    monkeypatch.setattr(driver, "_await_resume", resume)
    stop, left = driver._dispatch(pending)
    if action == "pause":
        assert len(waits) == 1
        assert stop is None and not left
        assert len([request for request in captured if request.context]) == 1
    else:
        assert stop and "aborted" in stop
        assert left and not captured and not waits
    assert not any(
        event["event"] == "failed" for event in driver.rundir.events()
    )


def test_failed_parent_is_a_gap_even_when_a_stale_reading_exists(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True)
    driver, docs, pending, captured = driver_for(tmp_path, folder, monkeypatch)
    parent = next(doc for doc in docs if doc.kind == "pdf")
    driver._prepare(parent)
    # A reading recorded before the dispatch does not outlast a failed one.
    driver.interpretation.record(parent, driver._transcription(parent))
    driver._views.clear()  # Current dispatch must not use the persisted view.
    transcribe = driver._step_transcribe

    def fail(doc):
        if doc.sha1 == parent.sha1:
            raise RuntimeError("fictional unavailable reading")
        return transcribe(doc)

    monkeypatch.setattr(driver, "_refresh_requested", lambda *_a: True)
    monkeypatch.setattr(driver, "_step_transcribe", fail)
    stop, left = driver._dispatch(pending)
    assert stop is None and not left
    (request,) = [request for request in captured if request.context]
    assert request.context.gaps
    assert parent.sha1 not in {
        group.container.sha1 for group in request.context.groups
    }
    assert parent.sha1 in {gap.container.sha1 for gap in request.context.gaps}


class RejectingChecks:
    """Reading checks that find something wrong with every saved image
    reading."""

    def image_failure(self, doc, sha1):
        return "fictional rejected reading"


def test_a_saved_image_reading_its_check_rejects_is_a_gap(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True, neighbour=True)
    driver, docs, pending, captured = driver_for(tmp_path, folder, monkeypatch)
    assert driver._dispatch(pending) == (None, [])
    target = next(doc for doc in docs if doc.kind == "media")
    (request,) = [
        request for request in captured if request.artifact.sha1 == target.sha1
    ]
    # The run's context reads the neighbouring image's saved reading.
    neighbours = {
        passage.owner.sha1
        for group in request.context.groups
        for passage in group.passages
        if passage.kind == "image" and passage.owner.sha1 != target.sha1
    }
    assert neighbours and not request.context.gaps
    contexts = InterpretationContexts(
        driver.containers, saved_image_readings(RejectingChecks())
    )
    contexts.index(docs)
    parents = contexts.parents(target)
    for parent in parents:
        contexts.record(parent, driver.interpretation.reading(parent))
    checked = contexts.build(target, request.transcription)
    assert neighbours.isdisjoint(
        passage.owner.sha1
        for group in checked.groups
        for passage in group.passages
    )
    assert {gap.container.sha1 for gap in checked.gaps} == {
        parent.sha1 for parent in parents
    }


class FailingPreparations:
    """The run's container preparations, except that preparing a document
    in `failing` raises."""

    def __init__(self, containers):
        self.containers = containers
        self.failing = set()

    def container_sources(self, doc):
        if doc.sha1 in self.failing:
            raise RuntimeError("fictional unavailable preparation")
        return self.containers.container_sources(doc)


def test_a_container_whose_preparation_fails_is_a_gap_and_places_nothing(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True)
    driver, docs, _pending, _captured = driver_for(
        tmp_path, folder, monkeypatch
    )
    target = next(doc for doc in docs if doc.kind == "media")
    preparations = FailingPreparations(driver.containers)
    contexts = InterpretationContexts(
        preparations, saved_image_readings(driver.reading_checks)
    )
    contexts.index(docs)
    unavailable, unread = contexts.parents(target)
    # Once the documents are indexed, a container whose preparation fails
    # is a gap, as is one whose reading has not completed.
    preparations.failing.add(unavailable.sha1)
    reading = Transcription(
        artifact=ArtifactRef(sha1=target.sha1),
        text=EXTRACT,
        engine="fictional",
    )
    built = contexts.build(target, reading)
    assert not built.groups
    assert {gap.container.sha1 for gap in built.gaps} == {
        unavailable.sha1,
        unread.sha1,
    }
    # One whose preparation fails as the documents are indexed places
    # nothing.
    contexts.index(docs)
    assert contexts.parents(target) == (unread,)


def test_context_appearance_change_and_removal_invalidate_both_views(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True)
    driver, docs, pending, captured = driver_for(tmp_path, folder, monkeypatch)
    assert driver._dispatch(pending) == (None, [])
    target = next(doc for doc in docs if doc.kind == "media")
    reading = driver._transcription(target)
    original = target.transcription.read_bytes()
    context = driver.interpretation.context(target)
    target.critique.write_text("[]")
    target.derivations.record(target.critique)
    assert target.derivations.current(target.batch)
    assert target.derivations.current(target.critique)

    for changed in (
        context.model_copy(update={"groups": context.groups[:1]}),
        None,
        context,
    ):
        driver.interpretation.publish(target, changed)
        assert target.interpretation_context.exists() is (changed is not None)
        assert target.transcription.read_bytes() == original
        assert not target.derivations.current(target.batch)
        assert not target.derivations.current(target.critique)
        target.derivations.record(target.batch)
        target.derivations.record(target.critique)
    driver.interpretation.publish(
        target, driver.interpretation.build(target, reading)
    )
    assert target.derivations.current(target.batch)
    assert target.derivations.current(target.critique)


def test_estimate_context_is_read_only_and_future_readings_are_unknown(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True, neighbour=True)
    driver, docs, pending, _captured = driver_for(
        tmp_path, folder, monkeypatch
    )
    client = RecordingClient()
    client.engine, client.model, client.effort = "fictional", "fictional", None
    client.config_hash = "fictional-context-reader"
    cache = open_cache(tmp_path / "cache")
    monkeypatch.setattr(
        driver,
        "_llm",
        lambda role, _doc: cached_client(client, cache, role=role),
    )
    assert driver._dispatch(pending) == (None, [])
    original = next(doc for doc in docs if doc.kind == "media")
    reading = driver._transcription(original)
    estimator = Estimator(folder, driver.state_dir, exclusions=ExclusionList())
    planned = estimator.documents()
    target = next(doc for doc in planned if doc.sha1 == original.sha1)
    for parent in estimator.interpretation.parents(target):
        estimator.interpretation.record(
            parent, driver.interpretation.reading(parent)
        )
    before = {
        path: path.read_bytes()
        for path in driver.state_dir.rglob("*")
        if path.is_file()
    }
    # Until the estimate builds a context, the one last published stands.
    assert (
        estimator._stands(target, target.batch, ClaimBatch.model_validate_json)
        is not None
    )
    assert not estimator._estimate_interpretation_context(target, reading)
    context = driver.interpretation.context(target)
    assert estimator.interpretation.context(target) == context
    assert (
        estimator._stands(target, target.batch, ClaimBatch.model_validate_json)
        is not None
    )

    # A fresh estimate reconstructs the same context from ordinary cache hits,
    # including image readings whose temporary preparation is then closed.
    fresh = Estimator(folder, tmp_path / "fresh", exclusions=ExclusionList())
    fresh.documents()
    fresh._as_is = read_cache(tmp_path / "cache")
    monkeypatch.setattr(
        fresh,
        "_engine_for",
        lambda role: fresh._keyed.setdefault(role, _keyed(client)),
    )
    for parent in fresh.interpretation.parents(target):
        fresh._tally = _Tally(fresh._asked)
        result = fresh._transcription(parent, True, _Made())
        assert result.view is not None and result.tally.hits > 0
        fresh.interpretation.record(parent, result.view)
    assert not fresh._estimate_interpretation_context(target, reading)
    assert (
        fresh.interpretation.context(target).prompt_block()
        == context.prompt_block()
    )
    assert not fresh.state_dir.exists()
    parent = estimator.interpretation.parents(target)[0]
    estimator._context_made[parent.sha1] = _Made()  # a future model reading
    roles = []
    monkeypatch.setattr(estimator, "_engine_for", roles.append)
    outcome = estimator._extraction(
        target, False, _Made(view=reading, changed=False)
    )
    assert outcome.estimated == CHUNKS and not outcome.reused
    assert outcome.tally.hits == 0
    assert roles == ["extract"]

    # Indexing the documents again forgets every reading recorded before, so
    # each container is a gap until its reading completes again.
    estimator.interpretation.index(planned)
    forgotten = estimator.interpretation.build(target, reading)
    assert not forgotten.groups
    assert {gap.container.sha1 for gap in forgotten.gaps} == {
        parent.sha1 for parent in estimator.interpretation.parents(target)
    }

    # Once no container places the image, its context is built as None, and
    # the context published before is no longer an input of its views.
    estimator.interpretation.index([target])
    assert estimator.interpretation.build(target, reading) is None
    assert (
        estimator._stands(target, target.batch, ClaimBatch.model_validate_json)
        is None
    )
    assert before == {
        path: path.read_bytes()
        for path in driver.state_dir.rglob("*")
        if path.is_file()
    }


def test_unchanged_claims_preserve_approval_after_context_refresh(
    tmp_path,
    monkeypatch,
):
    folder = inputs(tmp_path, standalone=True)
    driver, docs, pending, _captured = driver_for(
        tmp_path, folder, monkeypatch
    )
    assert driver._dispatch(pending) == (None, [])
    target = next(doc for doc in docs if doc.kind == "media")
    batch = make_batch()
    batch.entities[0].label = "Gustav"
    batch.claims[0].subject.label = "Gustav"
    batch.claims[0].value.year = 1919
    batch.claims[0].source.artifact = driver._transcription(target).artifact
    driver._update_batch_view(target, batch)
    target.derivations.record(target.batch)
    target.critique.write_text("[]")
    target.derivations.record(target.critique)
    target.dir.joinpath("review.csv").write_text("fictional review sheet\n")
    target.dir.joinpath("review.reviewed.csv").write_text(
        "fictional retained decision\n"
    )
    target.dir.joinpath("approved.json").write_text(batch.model_dump_json())
    decision = target.dir.joinpath("review.reviewed.csv").read_bytes()
    calls = []
    given = []

    def extract(request, client=None, **kwargs):
        calls.append("extract")
        given.append(request.context)
        return text_stages.ExtractionResult(
            "complete",
            batch,
            None,
            [],
            [],
            {},
            [],
            (),
            {},
        )

    def critique(request, client):
        calls.append("critique")
        given.append(request.context)
        return text_stages.CritiqueResult([], "complete", [], [], {})

    monkeypatch.setattr(text_stages, "extract", extract)
    monkeypatch.setattr(text_stages, "critique", critique)
    # One container's reading is withdrawn, so its placement becomes a gap;
    # primary evidence and proposed values remain the same. Both model
    # stages reconsider the input.
    withdrawn = driver.interpretation.parents(target)[0]
    driver.interpretation.drop(withdrawn)
    driver._derive(target)
    driver._critique(target, batch)
    assert calls == ["extract", "critique"]
    context = driver.interpretation.context(target)
    assert withdrawn.sha1 in {gap.container.sha1 for gap in context.gaps}
    assert withdrawn.sha1 not in {
        group.container.sha1 for group in context.groups
    }
    # Each model stage is given the context it was reconsidered for.
    assert given == [context, context]
    assert target.dir.joinpath("review.reviewed.csv").read_bytes() == decision
    assert target.dir.joinpath("approved.json").exists()
    driver._derive(target)
    driver._critique(target, batch)
    assert calls == ["extract", "critique"]
