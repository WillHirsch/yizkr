"""A source's reviewed `part_of` claim between two places reaches the graph.

The universe's 1905 marriage certificate gives Hildegard's birthplace as
"Fläckfeld, Kreis Mockburg", and so states that Fläckfeld lies in Kreis
Mockburg. Its text is registered as a certificate whose reading has no
pages. A place mention of each of the two places gains its identity by
reviewed creation: an approved `new_entity` proposal applied by the
protected cohort application, one creation a call. The claim between them
is prepared from the saved batch, approved, prepared again so that it
carries the approval, and applied by the assignment writer
(`apply_reviewed_claims`), the route every reviewed claim takes
(docs/PLACES.md, "Container mentions and link claims"). The production
containment read (`reconcile.fetch_place_containment`), fresh API reads
and the registry's support receipt then show the result, and applying the
same approval again sends no edit.

The case shares the `clusters` stack: it follows the cluster-proposals case
and precedes the media-upload cases (scripts/fictional_integration.py), so
its source's title and file name are this module's own. The reading and
the mention records are authored fiction (docs/EXAMPLES.md); no model is
called.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.fixtures import example_universe as universe
from tests.fixtures.instance_shapes import synchronize
from yizkr.claims import (
    ArtifactRef,
    Claim,
    ClaimBatch,
    EntityRecord,
    ExtractionRunMetadata,
    ItemValue,
    LocalRef,
    MonolingualText,
    SourceReference,
)
from yizkr.core.instance import watermark
from yizkr.core.provenance import RecordRef
from yizkr.core.wiki import WikiClient
from yizkr.core.write_recovery import CreationRegistry
from yizkr.pipeline.assignment_writes import apply_reviewed_claims
from yizkr.pipeline.claim_review import (
    ClaimDecisionInput,
    prepare_source_claims,
    record_claim_decisions,
)
from yizkr.pipeline.cohort_additions import (
    apply_cohort_additions,
    prepare_cohort_additions,
)
from yizkr.pipeline.identity_review import ReviewStore
from yizkr.pipeline.reconcile import fetch_place_containment
from yizkr.pipeline.registrar import register_artifact
from yizkr.pipeline.review_stages import (
    MentionKey,
    ReviewProposal,
    ReviewRequest,
    ReviewSource,
)
from yizkr.pipeline.run_provenance import read_record
from yizkr.pipeline.transcribe import Transcription

pytestmark = pytest.mark.live
UNIVERSE = universe.by_key()
WHEN = "2026-01-01T12:00:00Z"
CURATOR = "fictional place curator"
CERTIFICATE = "marriage-cert-1905"


def _stated_containment(key):
    """The universe's `part_of` assertions of the source, each with the
    passage of its text that states it."""
    return [
        assertion
        for assertion in universe.ASSERTIONS
        if assertion.source == key
        and assertion.property == "part_of"
        and assertion.excerpt
    ]


def _mention(text, key):
    """A place mention of the universe's place, labelled by its name and
    anchored in the line of the text that holds that name."""
    label = UNIVERSE[key].label
    line = text[: text.index(label)].count("\n") + 1
    return EntityRecord(
        id=key, label=label, kind="place", mention_lines=[line]
    )


def _register(client, directory, key):
    """The universe source's text, registered as its own artifact with no
    pages, and its review products: a saved batch holding a place mention
    of each place its `part_of` assertions name and a claim of each
    assertion, cited by its excerpt alone, as a claim on a reading without
    pages is cited. Returns the artifact's QID and the products."""
    source = UNIVERSE[key]
    path = directory / f"{key}.txt"
    path.write_bytes(source.text.encode())
    artifact = ArtifactRef.from_path(path)
    registered = register_artifact(
        client,
        path,
        source.artifact_class,
        f"Place containment: {source.title}",
    )
    stated = _stated_containment(key)
    places = dict.fromkeys(
        end
        for assertion in stated
        for end in (assertion.subject, assertion.value)
    )
    batch = ClaimBatch(
        extraction_run=ExtractionRunMetadata(
            model_identifier=f"authored-fixture:{key}",
            pipeline_version="place-containment-v1",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
        entities=[_mention(source.text, place) for place in places],
        claims=[
            Claim(
                subject=LocalRef(local_id=assertion.subject),
                property="part_of",
                value=ItemValue(value=LocalRef(local_id=assertion.value)),
                source=SourceReference(
                    artifact=artifact,
                    transcription_excerpt=MonolingualText(
                        text=assertion.excerpt, language=source.lang
                    ),
                ),
            )
            for assertion in stated
        ],
    )
    reading = Transcription(
        artifact=artifact,
        text=source.text,
        language=source.lang,
        engine="authored-fictional-text",
    )
    return registered.artifact_qid, ReviewSource(artifact.sha1, batch, reading)


def _create(store, review, registry, directory, local_id):
    """Give the source's mention its identity by reviewed creation: an
    explicit `new_entity` proposal, approved and applied alone by the
    protected cohort application. Returns the created item's QID."""
    request = ReviewRequest(
        sources=(review,),
        proposals=(
            ReviewProposal(
                operation="new_entity",
                mentions=(
                    MentionKey(
                        artifact_sha1=review.artifact_sha1, local_id=local_id
                    ),
                ),
            ),
        ),
    )
    synchronize(registry.client)
    prepared = prepare_cohort_additions(store, request, registry)
    mention = prepared.review.mentions[review.artifact_sha1, local_id].id
    # The store also returns the proposals of earlier creations.
    (proposal,) = (
        p for p in prepared.review.proposals if p.mentions == (mention,)
    )
    store.decide(
        proposal.id,
        proposal.revision,
        expected_digest=proposal.digest,
        outcome="approve",
        actor=CURATOR,
        time=WHEN,
    )
    synchronize(registry.client)
    applied = apply_cohort_additions(
        store,
        request,
        registry,
        state_path=directory / f"{local_id}.capability",
        operation_id=f"place-containment-{local_id}",
        record_dir=directory / "records",
        scope=[mention],
    )
    entity = applied.acceptance.snapshot.assignments[mention].entity_id
    return registry.binding(entity).binding.qid


def _prepare_claims(store, review, registry):
    """Every claim of the source, prepared for review, none refused."""
    prepared = prepare_source_claims(
        store,
        ReviewRequest(sources=(review,)),
        registry,
        sources=[review.artifact_sha1],
    )
    assert not prepared.refusals
    return prepared


def _item(client, qid):
    """The item's statements and revision, read afresh through the API."""
    return client.api_get(
        {"action": "wbgetentities", "ids": qid, "props": "claims|info"}
    )["entities"][qid]


def _value(snaks, property_id):
    (snak,) = snaks[property_id]
    return snak["datavalue"]["value"]


def _recorded_plans(client, run_qid, records, properties):
    """The application plans that the process records cited by the run
    item's statements name."""
    statements = client.fetch_claims([run_qid])[run_qid]
    digests = {
        snak["datavalue"]["value"]
        for group in statements.values()
        for statement in group
        for reference in statement.get("references", [])
        for snak in reference["snaks"].get(properties["run_record_sha256"], [])
    }
    return {
        read_record(records, RecordRef(sha256=digest)).metadata["plan_id"]
        for digest in digests
    }


def test_a_reviewed_containment_claim_is_applied_once_and_read_back(
    fictional_client, tmp_path
):
    client = WikiClient(fictional_client.config)
    registry = CreationRegistry(client)
    properties, _ = client.vocabulary()
    (stated,) = _stated_containment(CERTIFICATE)
    artifact_qid, review = _register(client, tmp_path, CERTIFICATE)
    records = tmp_path / "records"
    with ReviewStore(tmp_path / "review.sqlite") as store:
        place = {
            key: _create(store, review, registry, tmp_path, key)
            for key in (stated.subject, stated.value)
        }
        inner, container = place[stated.subject], place[stated.value]

        prepared = _prepare_claims(store, review, registry)
        (claim,) = prepared.claims
        assert claim.decision is None
        (decision,) = record_claim_decisions(
            store,
            prepared,
            [
                ClaimDecisionInput(
                    proposal_id=claim.proposal.id,
                    expected_digest=claim.proposal.digest,
                    outcome="approve",
                    actor=CURATOR,
                    time=WHEN,
                )
            ],
        )
        approved = _prepare_claims(store, review, registry)
        assert [each.decision for each in approved.claims] == [decision]
        written = apply_reviewed_claims(
            store, approved, client, record_dir=records
        )

        # The production containment read, once the query service holds
        # every revision, puts Fläckfeld's item within Kreis Mockburg's.
        synchronize(client)
        containment = fetch_place_containment(client, client.config)
        assert containment.contains(container, inner)
        assert not containment.contains(inner, container)

        # One normal-rank statement, with no qualifier, valued Kreis
        # Mockburg's item: the support the registry's receipt names.
        item = _item(client, inner)
        statements = item["claims"].get(properties["part_of"], [])
        assert len(statements) == 1
        (statement,) = statements
        (receipt,) = written.receipts
        assert receipt.qid == inner
        assert receipt.statement_guid == statement["id"]
        assert (
            registry.application_receipt(written.plan_id, receipt.claim_id)
            == receipt
        )
        assert statement["rank"] == "normal"
        assert statement["mainsnak"]["datavalue"]["value"]["id"] == container
        assert not statement.get("qualifiers")

        # Two reference blocks: the source's, with the excerpt and no
        # page, and the application's process block.
        blocks = {ref["hash"]: ref["snaks"] for ref in statement["references"]}
        (process,) = {ref["hash"] for ref in receipt.observed_process}
        assert set(blocks) == {receipt.primary_hash, process}
        cited = blocks[receipt.primary_hash]
        assert set(cited) == {
            properties["stated_in"],
            properties["transcription_excerpt"],
        }
        assert _value(cited, properties["stated_in"])["id"] == artifact_qid
        assert _value(cited, properties["transcription_excerpt"]) == {
            "text": stated.excerpt,
            "language": UNIVERSE[CERTIFICATE].lang,
        }
        run = blocks[process]
        assert set(run) == {properties["inferred_from_extraction_run"]}
        run_qid = _value(run, properties["inferred_from_extraction_run"])["id"]
        assert _recorded_plans(client, run_qid, records, properties) == {
            written.plan_id
        }

        # The same approval, prepared and applied again, writes no second
        # statement and sends no edit.
        frozen = watermark(client)
        again = apply_reviewed_claims(
            store,
            _prepare_claims(store, review, registry),
            client,
            record_dir=records,
        )
        assert again == written
        assert watermark(client) == frozen
        repeated = _item(client, inner)
        assert repeated["lastrevid"] == item["lastrevid"]
        assert repeated["claims"] == item["claims"]
        assert (
            registry.application_receipt(written.plan_id, receipt.claim_id)
            == receipt
        )
