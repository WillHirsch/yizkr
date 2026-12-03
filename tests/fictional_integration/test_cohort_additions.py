"""Protected cohort choices use real review, exclusion and creation receipts.

These cases run before other fixtures intentionally leave untyped legacy
items, which make cohort candidate coverage incomplete for every mention.
Readings are authored fiction; no provider call or simulated server guard
substitutes for the configured Wikibase persistence boundary.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from urllib.parse import parse_qs

import pytest
import requests
from wikibaseintegrator import wbi_helpers
from wikibaseintegrator.datatypes import Item
from wikibaseintegrator.wbi_enums import WikibaseRank

from tests.fixtures.saved_products import (
    EUGEN_BIRTH,
    GRAVESTONE_FILE,
    gravestone_answers,
    gravestone_image,
    saved_document,
)
from tests.fixtures.semantic_acceptance import (
    birth_batch,
    source_case,
    ursula_source,
)
from yizkr.claims import (
    ArtifactRef,
    EntityRecord,
    GivenName,
    PersonStructure,
    Surname,
)
from yizkr.core import sparql
from yizkr.core.cancellation import (
    Cancellation,
    RunCancelled,
    cancellation_scope,
)
from yizkr.core.instance import (
    KEPT_STATE_PAGE,
    carries_kept_marker,
    kept_path,
    mark_kept,
    watermark,
)
from yizkr.core.mutation_guard import (
    CAPABILITY_HEADER,
    MutationGuardError,
    protected_mutation,
)
from yizkr.core.provenance import RecordRef
from yizkr.core.wiki import WikiClient
from yizkr.core.write_recovery import CreationRegistry, write_existing
from yizkr.pipeline.assignment_writes import apply_reviewed_claims
from yizkr.pipeline.claim_review import (
    ClaimDecisionInput,
    ClaimSelection,
    KindSelection,
    prepare_claim_review,
    record_claim_decisions,
)
from yizkr.pipeline.cohort_additions import (
    SIBLINGS,
    apply_cohort_additions,
    prepare_cohort_additions,
)
from yizkr.pipeline.identity_review import ReviewRefused, ReviewStore
from yizkr.pipeline.reconcile import fetch_roster
from yizkr.pipeline.registrar import register_artifact
from yizkr.pipeline.review_stages import (
    MentionKey,
    ReviewProposal,
    ReviewRequest,
    ReviewSource,
)
from yizkr.pipeline.run_provenance import read_record
from yizkr.pipeline.source_ingestion import SourceIngestion
from yizkr.pipeline.transcribe import TranscribedPage, Transcription
from yizkr.queries.publish import load_templates, render_for_instance

from .test_write_query import _synchronize

pytestmark = pytest.mark.live
WHEN = "2026-01-01T12:00:00Z"


@contextmanager
def _stopped_after_item_creation(client, items=1):
    """Stop the operation run inside, once it has written `items` new items
    and before the registry's receipt for the last of them: a response
    hook on the client's session cancels the operation's cancellation
    scope, so the writer stops at its next cancellation check. Yields the
    IDs of the items written before the stop, in order, which must
    come."""
    stop = Cancellation()
    written = []

    def hook(response, *args, **kwargs):
        body = response.request.body or ""
        sent = parse_qs(body.decode() if isinstance(body, bytes) else body)
        if (
            len(written) < items
            and sent.get("action") == ["wbeditentity"]
            and sent.get("new") == ["item"]
        ):
            written.append(response.json()["entity"]["id"])
            if len(written) == items:
                stop.cancel("fictional interruption after an item creation")

    session = client.login.get_session()
    session.hooks["response"].append(hook)
    try:
        with cancellation_scope(stop), pytest.raises(RunCancelled):
            yield written
    finally:
        session.hooks["response"].remove(hook)


class TextAnswers:
    """Fixed fictional answers exercise real parsers, not model quality."""

    model_identifier = "authored-fictional-retained-text"

    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = 0

    def complete(self, prompt, image_paths=()):
        self.calls += 1
        return next(self.answers)

    def reject(self, response, reason):
        return False


def _source(client, directory, key, suffix, name=None):
    case = source_case(key)
    path = directory / f"{suffix}.txt"
    path.write_bytes(
        case.source_bytes + f"\nProtected cohort {suffix}.\n".encode()
    )
    artifact = ArtifactRef.from_path(path)
    register_artifact(
        client,
        path,
        "certificate",
        f"Protected cohort {suffix}: {case.title}",
        pages=1,
    )
    batch = birth_batch(key)
    name = name or (
        "Gustav" if key == "birth-extract-1938" else "Gustave LOBIG"
    )
    batch.entities[0].label = name
    batch.entities[0].aliases = [name]
    batch.entities[0].mention_lines = [1]
    batch.entities[0].structure = PersonStructure(
        given=[GivenName(written=name.split()[0])],
        surnames=[Surname(written=name.split()[-1])] if " " in name else [],
    )
    batch.claims[0].source = batch.claims[0].source.model_copy(
        update={"artifact": artifact}
    )
    return ReviewSource(
        artifact.sha1,
        batch,
        Transcription(
            artifact=artifact,
            text=path.read_text(),
            language=case.language,
            engine="authored-fictional-text",
            pages=[
                TranscribedPage(
                    page=1,
                    start=0,
                    end=len(path.read_text()),
                    status="transcribed",
                    provenance={
                        "method": "text-layer",
                        "engine": "authored-fictional-text",
                    },
                )
            ],
        ),
    )


def _seed(registry, name, key, aliases):
    properties, items = registry.client.vocabulary()
    item = registry.client.wbi.item.new()
    item.labels.set("en", name)
    item.descriptions.set("en", f"Protected cohort fixture {key}")
    item.aliases.set("en", aliases)
    item.claims.add(
        Item(prop_nr=properties["instance_of"], value=items["human"])
    )
    binding = registry.create(
        {"kind": "fictional-cohort-existing", "key": key},
        item,
        summary="fictional existing cohort candidate",
    )
    registry.index_binding(binding)
    return binding


def _entity(client, qid):
    """Terms and statements as the server keeps them, reference hashes
    included, which WBI serialization omits."""
    return client.api_get(
        {
            "action": "wbgetentities",
            "ids": qid,
            "props": "labels|descriptions|aliases|claims",
        }
    )["entities"][qid]


def _aliases(entity):
    return [
        alias["value"] for alias in entity.get("aliases", {}).get("en", [])
    ]


def _offered(client, store, registry, source, qid):
    """Whether candidate review offers the item ``qid`` for the source's
    mention, under current graph state; no proposal is stored."""
    _synchronize(client)
    prepared = prepare_cohort_additions(
        store, ReviewRequest(sources=(source,)), registry
    )
    (mention,) = prepared.candidates.mentions
    return qid in {candidate.qid for candidate in mention.candidates}


def _request(source, operation, target=None):
    return ReviewRequest(
        sources=(source,),
        current_targets=(target,) if target else (),
        proposals=(
            ReviewProposal(
                operation=operation,
                mentions=(
                    MentionKey(
                        artifact_sha1=source.artifact_sha1, local_id="gustav"
                    ),
                ),
                target=target,
            ),
        ),
    )


def _approve(store, prepared):
    (proposal,) = prepared.review.proposals
    previous = store.get_decision(proposal.id)
    return store.decide(
        proposal.id,
        proposal.revision,
        expected_digest=proposal.digest,
        expected_decision_revision=previous.revision if previous else None,
        outcome="approve",
        actor="fictional cohort curator",
        time=WHEN,
    )


def _apply(store, request, registry, directory, operation):
    _synchronize(registry.client)
    return apply_cohort_additions(
        store,
        request,
        registry,
        state_path=directory / f"{operation}.capability",
        operation_id=operation,
        record_dir=directory / "records",
    )


def _claim(store, request, registry, directory):
    selections = (
        ClaimSelection(
            artifact_sha1=request.sources[0].artifact_sha1, index=0
        ),
    )
    prepared = prepare_claim_review(
        store, request, registry, selections=selections
    )
    assert all(claim.decision is None for claim in prepared.claims)
    record_claim_decisions(
        store,
        prepared,
        [
            ClaimDecisionInput(
                proposal_id=claim.proposal.id,
                expected_digest=claim.proposal.digest,
                outcome="approve",
                actor="fictional historical-claim curator",
                time=WHEN,
            )
            for claim in prepared.claims
        ],
    )
    fresh = prepare_claim_review(
        store, request, registry, selections=selections
    )
    written = apply_reviewed_claims(
        store, fresh, registry.client, record_dir=directory / "records"
    )
    assert len(written.receipts) == 1 and written.receipts[0].statement_guid
    repeated = apply_reviewed_claims(
        store,
        prepare_claim_review(store, request, registry, selections=selections),
        registry.client,
        record_dir=directory / "records",
    )
    assert repeated.receipts == written.receipts
    return written.receipts[0]


def _retained_text_source(client, directory, target, old_support, monkeypatch):
    """A retained source uses saved products and recovers a lost receipt."""
    from yizkr.core import exact_support
    from yizkr.pipeline.assignment_writes import ApplicationInterrupted

    case = source_case("birth-extract-1938")
    source = directory / "retained-birth-extract.txt"
    source.write_text(case.text + "\nRetained fictional certificate copy.\n")
    artifact = ArtifactRef.from_path(source)
    exclusions = directory / "fictional-exclusions.txt"
    exclusions.write_text("# Explicitly empty for repository fiction.\n")
    batch = birth_batch(case.key)
    entity = batch.entities[0]
    entity.label = "Gustav"
    entity.aliases = ["Gustav"]
    entity.mention_lines = [1]
    entity.structure = PersonStructure(given=[GivenName(written="Gustav")])
    claim = batch.claims[0].model_copy(
        update={
            "source": batch.claims[0].source.model_copy(
                update={"artifact": artifact, "page_number": None}
            )
        }
    )
    extractor = TextAnswers(
        json.dumps(
            {
                "entities": [entity.model_dump(mode="json")],
                "preparation": None,
            }
        ),
        claim.model_dump_json() + '\n{"done":true}',
    )
    critic = TextAnswers('{"done":true}')
    properties, _ = client.vocabulary()
    item = client.wbi.item.get(target.qid)
    (birth,) = item.claims.get(properties["date_of_birth"])
    birth.rank = WikibaseRank.PREFERRED
    item.labels.set("en", "Curator's corrected Gustav identity")
    item.descriptions.set("en", "Curator's retained certificate annotation")
    write_existing(item, summary="fictional curator corrections to retain")

    def target_snapshot():
        # Preserve server reference hashes, which WBI serialization omits.
        return client.api_get(
            {
                "action": "wbgetentities",
                "ids": target.qid,
                "props": "labels|descriptions|claims",
            }
        )["entities"][target.qid]

    before = target_snapshot()
    (old_birth,) = before["claims"][properties["date_of_birth"]]
    database = directory / "retained-review.sqlite"
    products_dir = directory / "retained-text"
    marker = kept_path(client.config)
    assert not marker.exists() and not carries_kept_marker(client)
    original_write = exact_support.write_existing
    written = []
    attempted_receipts = []

    def counted_write(item, **kwargs):
        result = original_write(item, **kwargs)
        written.append(item.id)
        return result

    def lose_receipt(registry, receipt):
        attempted_receipts.append(receipt)
        raise OSError("fictional interruption after retained support write")

    try:
        mark_kept(client, "fictional retained-ingestion curator")
        assert marker.exists() and carries_kept_marker(client)
        with ReviewStore(database) as store:
            workflow = SourceIngestion(
                source,
                products_dir,
                client=client,
                review_store=store,
                exclusions_file=exclusions,
            )
            products = workflow.prepare(
                language="de", extractor_client=extractor, critic_client=critic
            )
            assert (extractor.calls, critic.calls) == (2, 1)
            assert tuple(
                stage.stage
                for stage in products.batch.extraction_run.provenance.stages
            ) == ("transcription", "extraction")
            assert products.critique.findings == ()
            registration = workflow.prepare_registration(
                "certificate", "Retained fictional birth certificate"
            )
            workflow.register_source(
                registration,
                expected_digest=registration.digest,
                actor="fictional source curator",
            )
            _synchronize(client)
            prepared = workflow.prepare_identities(
                (
                    ReviewProposal(
                        operation="assign",
                        mentions=(
                            MentionKey(
                                artifact_sha1=artifact.sha1,
                                local_id="gustav",
                            ),
                        ),
                        target=target,
                    ),
                )
            )
            (review_source,) = prepared.request.sources
            assert review_source.reading.text == source.read_text()
            assert review_source.reading.artifact == artifact
            assert review_source.batch.claims[0].source.page_number is None
            identity_decision = _approve(store, prepared)
            accepted = workflow.apply_identities(("gustav",))
            mention = prepared.review.mentions[artifact.sha1, "gustav"].id
            assignment = accepted.acceptance.snapshot.assignments[mention]
            assert assignment.entity_id == target.entity_id
            historical = workflow.prepare_claims((0,))
            (reviewed_claim,) = historical.claims
            assert reviewed_claim.decision is None
            record_claim_decisions(
                store,
                historical,
                [
                    ClaimDecisionInput(
                        proposal_id=reviewed_claim.proposal.id,
                        expected_digest=reviewed_claim.proposal.digest,
                        outcome="approve",
                        actor="fictional retained-claim curator",
                        time=WHEN,
                    )
                ],
            )
            with monkeypatch.context() as patch:
                patch.setattr(exact_support, "write_existing", counted_write)
                patch.setattr(
                    CreationRegistry,
                    "record_application_receipt",
                    lose_receipt,
                )
                with pytest.raises(ApplicationInterrupted) as stopped:
                    workflow.apply_claims((0,))
            assert len(written) == len(attempted_receipts) == 1
            assert stopped.value.receipts == ()

        # Resume with fresh graph/review clients and no model-response cache.
        client = WikiClient(client.config)
        with ReviewStore(database) as store:
            workflow = SourceIngestion(
                source,
                products_dir,
                client=client,
                review_store=store,
                exclusions_file=exclusions,
            )
            assert workflow.prepare() == products
            with monkeypatch.context() as patch:
                patch.setattr(exact_support, "write_existing", counted_write)
                recovered = workflow.apply_claims((0,))
            assert recovered.plan_id == stopped.value.plan_id
            assert len(written) == 1, "uncertain historical write was resent"
            (receipt,) = recovered.receipts
            assert receipt == attempted_receipts[0]
            assert receipt.statement_guid == old_support.statement_guid
            assert receipt.primary_hash != old_support.primary_hash
            after = target_snapshot()
            assert after["labels"] == before["labels"]
            assert after["descriptions"] == before["descriptions"]
            (current_birth,) = after["claims"][properties["date_of_birth"]]
            assert {
                key: value
                for key, value in current_birth.items()
                if key != "references"
            } == {
                key: value
                for key, value in old_birth.items()
                if key != "references"
            }
            references = {
                reference["hash"]: reference
                for reference in current_birth["references"]
            }
            assert all(
                references[reference["hash"]] == reference
                for reference in old_birth["references"]
            )
            assert receipt.primary_hash in references
            assert old_support.primary_hash in references
            _synchronize(client)
            frozen = watermark(client)
            workflow.register_source(
                registration,
                expected_digest=registration.digest,
                actor="fictional source curator",
            )
            carried = workflow.prepare_identities()
            assert carried.review.proposals[0].digest == (
                identity_decision.proposal.digest
            )
            repeated = workflow.apply_identities(("gustav",))
            assert (
                repeated.acceptance.snapshot.assignments[mention] == assignment
            )
            assert workflow.apply_claims((0,)) == recovered
            assert store.get_decision(identity_decision.proposal.id) == (
                identity_decision
            )
            assert watermark(client) == frozen
            assert (extractor.calls, critic.calls) == (2, 1)
    finally:
        # Restore this isolated test stack's disposable mode for later cases.
        try:
            if carries_kept_marker(client):
                wbi_helpers.mediawiki_api_call_helper(
                    data={
                        "action": "delete",
                        "title": KEPT_STATE_PAGE,
                        "reason": "fictional retained-ingestion cleanup",
                        "token": client.login.get_edit_token(),
                    },
                    login=client.login,
                )
        finally:
            marker.unlink(missing_ok=True)


def _guard_rejects_competing_and_raw_writes(client, directory, target):
    competitor = WikiClient(client.config)
    session = competitor.login.get_session()
    token = competitor.login.get_edit_token()
    revision = client.entity_revisions([target])
    with protected_mutation(
        client,
        state_path=directory / "owner.capability",
        operation_id="cohort-owner",
    ) as guard:
        capability = client._mutation_capability
        assert capability is not None
        rdf_url = (
            f"{client.config.wikibase_url}/wiki/"
            f"Special:EntityData/{target}.ttl"
        )
        rdf = requests.get(
            rdf_url, params={"flavor": "dump", "nocache": "1"}, timeout=30
        )
        assert rdf.status_code == 200 and target in rdf.text
        assert "turtle" in rdf.headers["Content-Type"]
        altered = requests.get(
            rdf_url,
            params={"action": "edit", "flavor": "dump"},
            timeout=30,
        )
        assert altered.status_code == 423
        posted = requests.post(rdf_url, data={"flavor": "dump"}, timeout=30)
        assert posted.status_code == 423
        with (
            pytest.raises(MutationGuardError),
            protected_mutation(
                competitor,
                state_path=directory / "competitor.capability",
                operation_id="cohort-competitor",
            ),
        ):
            pytest.fail("competing operation acquired the active fence")
        response = session.post(
            competitor.api_url,
            data={
                "action": "wbeditentity",
                "id": target,
                "data": json.dumps(
                    {
                        "labels": {
                            "en": {
                                "language": "en",
                                "value": "Forbidden raw edit",
                            }
                        }
                    }
                ),
                "token": token,
                "format": "json",
            },
            timeout=30,
        )
        assert response.status_code == 423
        assert response.json()["error"]["code"] == "yizkr-mutation-excluded"
        guard.assert_active()
    assert client.entity_revisions([target]) == revision
    stale = session.post(
        competitor.api_url,
        headers={CAPABILITY_HEADER: capability},
        data={
            "action": "wbeditentity",
            "id": target,
            "data": json.dumps(
                {"labels": {"en": {"language": "en", "value": "Stale edit"}}}
            ),
            "token": token,
            "format": "json",
        },
        timeout=30,
    )
    assert stale.status_code == 423
    assert stale.json()["error"]["code"] == "yizkr-mutation-excluded"
    assert client.entity_revisions([target]) == revision
    released = session.post(
        competitor.api_url,
        data={
            "action": "wbeditentity",
            "id": target,
            "data": json.dumps(
                {
                    "descriptions": {
                        "en": {
                            "language": "en",
                            "value": "Outside writes resume after release",
                        }
                    }
                }
            ),
            "token": token,
            "format": "json",
        },
        timeout=30,
    )
    assert released.status_code == 200 and "error" not in released.json()
    assert client.entity_revisions([target])[target] > revision[target]


def test_protected_cohort_choices_claims_and_creation_recovery(
    fictional_client, tmp_path, monkeypatch
):
    client = WikiClient(fictional_client.config)
    registry = CreationRegistry(client)
    properties, _ = client.vocabulary()
    target = _seed(registry, "Gustav", "existing", ["Gustave LOBIG"])
    first = _source(client, tmp_path, "birth-extract-1938", "corroboration")
    second = _source(client, tmp_path, "naturalisation-1952", "distinct")
    _guard_rejects_competing_and_raw_writes(client, tmp_path, target.qid)
    _synchronize(client)
    with ReviewStore(tmp_path / "review.sqlite") as store:
        corroborate = _request(first, "assign", target)
        prepared = prepare_cohort_additions(store, corroborate, registry)
        decision = _approve(store, prepared)
        applied = _apply(store, corroborate, registry, tmp_path, "corroborate")
        mention = prepared.review.mentions[first.artifact_sha1, "gustav"].id
        assert (
            applied.acceptance.snapshot.assignments[mention].entity_id
            == target.entity_id
        )
        assert not client.fetch_claims([target.qid])[target.qid].get(
            properties["date_of_birth"]
        )
        support = _claim(store, applied.request, registry, tmp_path)
        assert support.qid == target.qid

        renamed = client.wbi.item.get(target.qid)
        renamed.labels.set("en", "Curator's existing cohort identity")
        (curated_birth,) = renamed.claims.get(properties["date_of_birth"])
        curated_birth.rank = WikibaseRank.PREFERRED
        write_existing(renamed, summary="fictional curator rename")
        _synchronize(client)
        carried = prepare_cohort_additions(store, corroborate, registry)
        assert carried.review.proposals[0].digest == decision.proposal.digest
        assert store.get_decision(decision.proposal.id) == decision
        repeated = _apply(
            store, corroborate, registry, tmp_path, "corroborate"
        )
        assert (
            repeated.acceptance.snapshot.assignments[mention]
            == applied.acceptance.snapshot.assignments[mention]
        )
        # The accepted mention's alias update is complete, so the repeat
        # leaves the curator's label and the item's aliases as they are.
        (again,) = repeated.publications
        assert again.aliases.added == ()
        curated = _entity(client, target.qid)
        assert curated["labels"]["en"]["value"] == (
            "Curator's existing cohort identity"
        )
        assert _aliases(curated) == ["Gustave LOBIG"]
        (original_birth,) = client.fetch_claims([target.qid])[target.qid][
            properties["date_of_birth"]
        ]
        assert original_birth["rank"] == "preferred"

        # The second source gives a variant; a third names him only by it.
        corroborating_source = _source(
            client, tmp_path, "birth-extract-1938", "corroborating-reading"
        )
        corroborating_source.batch.entities[0].aliases.append("Gustav Löbig")
        assert corroborating_source.artifact_sha1 != first.artifact_sha1
        former_name = _source(
            client,
            tmp_path,
            "naturalisation-1952",
            "former-name",
            name="Gustav LÖBIG",
        )
        assert not _offered(client, store, registry, former_name, target.qid)
        corroborating_request = _request(
            corroborating_source, "assign", target
        )
        _synchronize(client)
        corroborating_review = prepare_cohort_additions(
            store, corroborating_request, registry
        )
        _approve(store, corroborating_review)
        before = _entity(client, target.qid)
        corroborated = _apply(
            store,
            corroborating_request,
            registry,
            tmp_path,
            "corroborating-reading",
        )
        # The renamed item gains the new mention's label and variant.
        (publication,) = corroborated.publications
        assert publication.aliases.added == ("Gustav", "Gustav Löbig")
        after = _entity(client, target.qid)
        assert after["labels"] == before["labels"]
        assert after["descriptions"] == before["descriptions"]
        assert _aliases(after) == [*_aliases(before), "Gustav", "Gustav Löbig"]
        link = properties["identity_record"]
        assert {
            key: value for key, value in after["claims"].items() if key != link
        } == {
            key: value
            for key, value in before["claims"].items()
            if key != link
        }
        assert all(
            statement in after["claims"][link]
            for statement in before["claims"].get(link, [])
        )
        assert _offered(client, store, registry, former_name, target.qid)
        added_support = _claim(store, corroborated.request, registry, tmp_path)
        assert added_support.statement_guid == support.statement_guid
        assert added_support.primary_hash != support.primary_hash
        (supported_birth,) = client.fetch_claims([target.qid])[target.qid][
            properties["date_of_birth"]
        ]
        assert {
            key: value
            for key, value in supported_birth.items()
            if key != "references"
        } == {
            key: value
            for key, value in original_birth.items()
            if key != "references"
        }
        references = {
            reference["hash"]: reference
            for reference in supported_birth["references"]
        }
        assert all(
            references[reference["hash"]] == reference
            for reference in original_birth["references"]
        )
        assert support.primary_hash in references
        assert added_support.primary_hash in references
        assert store.get_decision(decision.proposal.id) == decision
        assert (
            registry.assignment_snapshot().assignments[mention]
            == applied.acceptance.snapshot.assignments[mention]
        )

        distinct = _request(second, "new_entity")
        _synchronize(client)
        proposed = prepare_cohort_additions(store, distinct, registry)
        original = _approve(store, proposed)
        old_revision = client.entity_revisions([target.qid])
        additional = _seed(registry, "Gustave LOBIG", "new-candidate", [])
        assert client.entity_revisions([target.qid]) == old_revision
        existing_items = set(client.list_entity_ids())
        assignments_before = registry.assignment_snapshot()
        authorizations_before = registry.reviewed_creation_authorizations()
        with pytest.raises(ReviewRefused):
            _apply(store, distinct, registry, tmp_path, "distinct")
        assert set(client.list_entity_ids()) == existing_items
        assert registry.assignment_snapshot() == assignments_before
        assert (
            registry.reviewed_creation_authorizations()
            == authorizations_before
        )
        refreshed = prepare_cohort_additions(store, distinct, registry)
        assert refreshed.review.proposals[0].digest != original.proposal.digest
        alternatives = refreshed.review.proposals[0].basis["evidence"][
            "cohort_candidates"
        ]["candidates"]
        assert {candidate["qid"] for candidate in alternatives} == {
            target.qid,
            additional.qid,
        }
        confirmed = _approve(store, refreshed)
        with _stopped_after_item_creation(client) as interrupted:
            _apply(store, distinct, registry, tmp_path, "distinct")
        assert len(interrupted) == 1
        authorization = registry.reviewed_creation_authorization(confirmed)
        assert authorization is not None
        recovered = registry.reviewed_creation_binding(authorization)
        assert recovered is not None and recovered.qid == interrupted[0]
        current_assignments = registry.assignment_snapshot().assignments
        assert recovered.entity_id not in {
            assignment.entity_id for assignment in current_assignments.values()
        }
        item = client.wbi.item.get(recovered.qid)
        item.labels.set("en", "Curator's renamed kindless cohort identity")
        write_existing(
            item, summary="fictional rename after interrupted creation"
        )
        client = WikiClient(client.config)
        registry = CreationRegistry(client)
        created = _apply(store, distinct, registry, tmp_path, "distinct")
        assigned = refreshed.review.mentions[second.artifact_sha1, "gustav"].id
        assignment = created.acceptance.snapshot.assignments[assigned]
        assert assignment.entity_id == recovered.entity_id
        assert assignment.decision_references[0].id == confirmed.id
        assert (
            registry.reviewed_creation_authorization(confirmed)
            == authorization
        )
        assert (
            registry.binding(assignment.entity_id).binding.qid == recovered.qid
        )
        assert (
            client.wbi.item.get(recovered.qid).labels.get("en").value
            == "Curator's renamed kindless cohort identity"
        )
        claims = client.fetch_claims([recovered.qid])[recovered.qid]
        assert not claims.get(properties["instance_of"])
        (link,) = claims[properties["identity_record"]]
        digests = {
            snak["datavalue"]["value"]
            for reference in link["references"]
            for snak in reference["snaks"].get(
                properties["run_record_sha256"], []
            )
        }
        (digest,) = digests
        record = read_record(tmp_path / "records", RecordRef(sha256=digest))
        proof = record.metadata["identity_cohort"]
        assert proof["confirmation"] == confirmed.model_dump(mode="json")
        assert proof["confirmation"]["proposal"]["operation"] == "new_entity"
        assert proof["creation_authorization"] == authorization.model_dump(
            mode="json"
        )

        third = _source(
            client, tmp_path, "naturalisation-1952", "later-kindless-match"
        )
        _synchronize(client)
        later = prepare_cohort_additions(
            store, _request(third, "assign", recovered), registry
        )
        (operational,) = [
            candidate
            for candidate in later.candidates.mentions[0].candidates
            if candidate.qid == recovered.qid
        ]
        assert operational.graph is None and operational.creations
        assert (
            operational.creations[0].authorization.context.label
            == "Gustave LOBIG"
        )
        created_support = _claim(store, created.request, registry, tmp_path)
        assert created_support.qid == recovered.qid
        assert created_support.statement_guid != support.statement_guid
        assert store.get_decision(confirmed.proposal.id) == confirmed

    _retained_text_source(client, tmp_path, target, support, monkeypatch)


def _ursula(client, directory, key, artifact_type):
    """One of the two Ursula Löbigs as review reads her (``ursula_source``),
    her source's text with a line of this case's own appended, uploaded
    and registered, so the mention cites an artifact the stack holds."""
    case = source_case(key)
    path = directory / f"homonym-{key}.txt"
    path.write_bytes(
        case.source_bytes + f"\nProtected cohort homonym {key}.\n".encode()
    )
    artifact = ArtifactRef.from_path(path)
    register_artifact(
        client,
        path,
        artifact_type,
        f"Protected cohort homonym: {case.title}",
        pages=1,
    )
    review = ursula_source(key)
    for claim in review.batch.claims:
        claim.source = claim.source.model_copy(update={"artifact": artifact})
    text = path.read_text()
    reading = review.reading.model_copy(
        update={
            "artifact": artifact,
            "text": text,
            "pages": [
                page.model_copy(update={"end": len(text)})
                for page in review.reading.pages
            ],
        }
    )
    return ReviewSource(artifact.sha1, review.batch, reading)


def test_two_homonymous_creations_are_made_by_one_protected_operation(
    fictional_client, tmp_path
):
    """The two Ursula Löbigs, the daughter in the family tree and the widow
    in the directory, proposed as new entities together: each one's
    reviewed basis shows the other. One protected operation makes both
    items under one acquisition of the server exclusion, blocking the
    second against the first's row from its own authorization and payload,
    and is stopped once the second item is written and before that item's
    registry receipt. The retry, with the same operation ID, recovers the
    second creation through its intent, makes no further item and accepts
    both, each authorized by the decision that listed the other. That a
    repeat of a finished application changes nothing, the module's cohort
    case shows on a real stack for an assignment, and the unit tests for a
    batch of creations."""
    client = WikiClient(fictional_client.config)
    registry = CreationRegistry(client)
    sources = (
        _ursula(client, tmp_path, "family-tree-1984", "genealogical_report"),
        _ursula(client, tmp_path, "directory-1912", "address_book"),
    )
    request = ReviewRequest(
        sources=sources,
        proposals=tuple(
            ReviewProposal(
                operation="new_entity",
                mentions=(
                    MentionKey(
                        artifact_sha1=source.artifact_sha1,
                        local_id=source.batch.entities[0].id,
                    ),
                ),
            )
            for source in sources
        ),
    )
    _synchronize(client)
    with ReviewStore(tmp_path / "homonyms.sqlite") as store:
        prepared = prepare_cohort_additions(store, request, registry)
        keys = sorted(
            (source.artifact_sha1, source.batch.entities[0].id)
            for source in sources
        )
        first, second = (prepared.review.mentions[key].id for key in keys)
        siblings = {
            proposal.mentions[0]: [
                sibling["mention"]
                for sibling in proposal.basis["evidence"][
                    "cohort_candidates"
                ].get(SIBLINGS, ())
            ]
            for proposal in prepared.review.proposals
        }
        assert siblings == {first: [second], second: [first]}
        decisions = {
            proposal.mentions[0]: store.decide(
                proposal.id,
                proposal.revision,
                expected_digest=proposal.digest,
                outcome="approve",
                actor="fictional cohort curator",
                time=WHEN,
            )
            for proposal in prepared.review.proposals
        }
        before = set(client.list_entity_ids())

        with _stopped_after_item_creation(client, items=2) as interrupted:
            _apply(store, request, registry, tmp_path, "homonyms")
        assert set(client.list_entity_ids()) - before == set(interrupted)
        authorizations = {
            authorization.mention.id: authorization
            for authorization in registry.reviewed_creation_authorizations()
            if authorization.mention.id in decisions
        }
        assert set(authorizations) == {first, second}
        # the items the stopped operation wrote, in its order, are those of
        # its two creations' intents
        recovered = [
            registry.reviewed_creation_binding(authorizations[mention])
            for mention in (first, second)
        ]
        assert [binding.qid for binding in recovered] == interrupted
        assert decisions.keys().isdisjoint(
            registry.assignment_snapshot().assignments
        )

        applied = _apply(store, request, registry, tmp_path, "homonyms")
        assert applied.deferred == ()
        assignments = applied.acceptance.snapshot.assignments
        assert [
            registry.binding(assignments[mention].entity_id).binding.qid
            for mention in (first, second)
        ] == interrupted
        records = {
            publication.record_qid for publication in applied.publications
        }
        assert set(client.list_entity_ids()) - before == {
            *interrupted,
            *records,
        }
        for authorization in registry.reviewed_creation_authorizations():
            mention = authorization.mention.id
            if mention in decisions:
                assert authorization.decision == decisions[mention]
                (other,) = set(decisions) - {mention}
                assert [
                    sibling["mention"]
                    for sibling in authorization.decision.proposal.basis[
                        "evidence"
                    ]["cohort_candidates"][SIBLINGS]
                ] == [other]


def test_saved_image_reading_reaches_reviewed_claim_application(
    fictional_client, tmp_path
):
    """A standalone image's saved views enter the reviewed lifecycle: a
    real upload and source binding, an assigned identity and an applied,
    separately approved claim. The scheduler saved the views from authored
    answers; the lifecycle runs no stage and is given no model client."""
    client = WikiClient(fictional_client.config)
    registry = CreationRegistry(client)
    properties, _ = client.vocabulary()
    target = _seed(registry, "Eugen Löbig", "saved-image", ["EUGEN LÖBIG"])
    data = gravestone_image()
    sha1 = hashlib.sha1(data).hexdigest()
    status, doc = saved_document(
        tmp_path, GRAVESTONE_FILE, data, gravestone_answers(sha1)
    )
    assert status == 0
    exclusions = tmp_path / "fictional-exclusions.txt"
    exclusions.write_text("# Explicitly empty for repository fiction.\n")
    with ReviewStore(tmp_path / "saved-image-review.sqlite") as store:
        workflow = SourceIngestion(
            doc.source,
            tmp_path / "saved-image",
            client=client,
            review_store=store,
            exclusions_file=exclusions,
            document_dir=doc.dir,
        )
        products = workflow.prepare()
        assert products.kind == "media"
        assert products.artifact == ArtifactRef(sha1=sha1)
        registration = workflow.prepare_registration(
            "photograph", "Fictional photograph of the Löbig gravestone"
        )
        registered = workflow.register_source(
            registration,
            expected_digest=registration.digest,
            actor="fictional source curator",
        )
        statements = client.fetch_claims([registered.artifact_qid])[
            registered.artifact_qid
        ]
        ((media_sha1,), (media_file,)) = (
            [s["mainsnak"]["datavalue"]["value"] for s in statements[key]]
            for key in (properties["media_sha1"], properties["media_file"])
        )
        assert media_sha1 == sha1
        uploaded = client.api_get(
            {
                "action": "query",
                "titles": media_file,
                "prop": "imageinfo",
                "iiprop": "sha1|mime",
            }
        )
        ((info,),) = (
            page["imageinfo"] for page in uploaded["query"]["pages"].values()
        )
        assert (info["sha1"], info["mime"]) == (sha1, "image/png")

        _synchronize(client)
        prepared = workflow.prepare_identities(
            (
                ReviewProposal(
                    operation="assign",
                    mentions=(
                        MentionKey(artifact_sha1=sha1, local_id="eugen"),
                    ),
                    target=target,
                ),
            )
        )
        (review_source,) = prepared.request.sources
        assert review_source.reading == products.reading
        _approve(store, prepared)
        accepted = workflow.apply_identities(("eugen",))
        mention = prepared.review.mentions[sha1, "eugen"].id
        assert (
            accepted.acceptance.snapshot.assignments[mention].entity_id
            == target.entity_id
        )

        historical = workflow.prepare_claims((0,))
        (claim,) = historical.claims
        assert claim.decision is None
        assert claim.selection.warnings == products.extraction_attention
        record_claim_decisions(
            store,
            historical,
            [
                ClaimDecisionInput(
                    proposal_id=claim.proposal.id,
                    expected_digest=claim.proposal.digest,
                    outcome="approve",
                    actor="fictional saved-image claim curator",
                    time=WHEN,
                )
            ],
        )
        written = workflow.apply_claims((0,))
        (receipt,) = written.receipts
        assert receipt.qid == target.qid
        (birth,) = client.fetch_claims([target.qid])[target.qid][
            properties["date_of_birth"]
        ]
        assert birth["id"] == receipt.statement_guid
        (support,) = (
            reference["snaks"]
            for reference in birth["references"]
            if reference["hash"] == receipt.primary_hash
        )

        def single(key):
            (snak,) = support[properties[key]]
            return snak["datavalue"]["value"]

        assert single("stated_in")["id"] == registered.artifact_qid
        assert single("transcription_excerpt")["text"] == EUGEN_BIRTH.excerpt

        _synchronize(client)
        frozen = watermark(client)
        assert workflow.apply_claims((0,)) == written
        assert watermark(client) == frozen


def _reviewed(store, request, registry, directory, *selections):
    """Prepare the selected claims, approve each one and apply them."""
    prepared = prepare_claim_review(
        store, request, registry, selections=selections
    )
    assert all(claim.decision is None for claim in prepared.claims)
    record_claim_decisions(
        store,
        prepared,
        [
            ClaimDecisionInput(
                proposal_id=claim.proposal.id,
                expected_digest=claim.proposal.digest,
                outcome="approve",
                actor="fictional kind curator",
                time=WHEN,
            )
            for claim in prepared.claims
        ],
    )
    return apply_reviewed_claims(
        store,
        prepare_claim_review(store, request, registry, selections=selections),
        registry.client,
        record_dir=directory / "records",
    )


def _origins(client, qid):
    """The production identity-provenance query's rows for item ``qid``,
    in an order of their own, since rows that tie on the query's ordering
    may come in either order."""
    properties, items = client.vocabulary()
    query = render_for_instance(
        load_templates()["identity-provenance"],
        properties,
        items,
        client.config.concept_uri,
    )
    entity = client.config.concept_uri + "/entity/" + qid
    return sorted(
        (
            row
            for row in sparql.select(client.config.sparql_url, query)
            if row["entity"]["value"] == entity
        ),
        key=lambda row: json.dumps(row, sort_keys=True),
    )


def test_reviewed_kinds_reach_a_created_entity_and_its_later_source(
    fictional_client, tmp_path
):
    """A mention's kind and type hint reach the graph only as claims
    approved on their own. A reviewed creation's item, kindless, gets its
    mention's kind, sourced: the roster then reads it, its identity
    origin stays as the identity-provenance query read it, and cohort
    review of a later source offers it as a graph candidate. The later
    source's mention of the same person, once assigned to it, adds its
    support to the same statement; an unclassified entity that source
    names gets its kind and type hint; and a repeat writes nothing."""
    client = WikiClient(fictional_client.config)
    registry = CreationRegistry(client)
    properties, items = client.vocabulary()
    first = _source(client, tmp_path, "birth-extract-1938", "kind-first")
    second = _source(
        client, tmp_path, "naturalisation-1952", "kind-second", name="Gustav"
    )
    second.batch.entities.append(
        EntityRecord(
            id="flund",
            label="RMS Flund",
            kind="unclassified_entity",
            type_hint="ship",
            mention_lines=[1],
        )
    )
    with ReviewStore(tmp_path / "kinds-review.sqlite") as store:
        creation = _request(first, "new_entity")
        _synchronize(client)
        proposed = prepare_cohort_additions(store, creation, registry)
        _approve(store, proposed)
        created = _apply(store, creation, registry, tmp_path, "kind-created")
        mention = proposed.review.mentions[first.artifact_sha1, "gustav"].id
        person = registry.binding(
            created.acceptance.snapshot.assignments[mention].entity_id
        ).binding
        assert not client.fetch_claims([person.qid])[person.qid].get(
            properties["instance_of"]
        )
        _synchronize(client)
        origins = _origins(client, person.qid)
        assert origins
        roster = fetch_roster(client, client.config)
        assert person.qid not in {entity.qid for entity in roster}

        kind = KindSelection(
            artifact_sha1=first.artifact_sha1, local_id="gustav", part="kind"
        )
        typed = _reviewed(store, created.request, registry, tmp_path, kind)
        (receipt,) = typed.receipts
        assert receipt.qid == person.qid
        _synchronize(client)
        (entry,) = [
            entity
            for entity in fetch_roster(client, client.config)
            if entity.qid == person.qid
        ]
        assert entry.kind == "human"
        assert _origins(client, person.qid) == origins

        joining = ReviewRequest(
            sources=(second,),
            current_targets=(person,),
            proposals=(
                ReviewProposal(
                    operation="assign",
                    mentions=(
                        MentionKey(
                            artifact_sha1=second.artifact_sha1,
                            local_id="gustav",
                        ),
                    ),
                    target=person,
                ),
                ReviewProposal(
                    operation="new_entity",
                    mentions=(
                        MentionKey(
                            artifact_sha1=second.artifact_sha1,
                            local_id="flund",
                        ),
                    ),
                ),
            ),
        )
        _synchronize(client)
        offered = prepare_cohort_additions(store, joining, registry)
        (candidate,) = [
            candidate
            for each in offered.candidates.mentions
            for candidate in each.candidates
            if candidate.qid == person.qid
        ]
        assert candidate.graph is not None
        for proposal in offered.review.proposals:
            store.decide(
                proposal.id,
                proposal.revision,
                expected_digest=proposal.digest,
                outcome="approve",
                actor="fictional cohort curator",
                time=WHEN,
            )
        joined = _apply(store, joining, registry, tmp_path, "kind-joined")
        ship = offered.review.mentions[second.artifact_sha1, "flund"].id
        flund = registry.binding(
            joined.acceptance.snapshot.assignments[ship].entity_id
        ).binding
        selections = tuple(
            KindSelection(
                artifact_sha1=second.artifact_sha1,
                local_id=local_id,
                part=part,
            )
            for local_id, part in (
                ("gustav", "kind"),
                ("flund", "kind"),
                ("flund", "type_hint"),
            )
        )
        later = _reviewed(
            store, joined.request, registry, tmp_path, *selections
        )
        supports = {r.statement_guid: r for r in later.receipts}
        assert len(supports) == 3

        (stated,) = client.fetch_claims([person.qid])[person.qid][
            properties["instance_of"]
        ]
        assert stated["id"] == receipt.statement_guid
        assert stated["rank"] == "normal"
        added = supports[receipt.statement_guid]
        assert added.primary_hash != receipt.primary_hash
        cited = [
            snak["datavalue"]["value"]["id"]
            for reference in stated["references"]
            if reference["hash"] in {receipt.primary_hash, added.primary_hash}
            for snak in reference["snaks"][properties["stated_in"]]
        ]
        assert len(set(cited)) == 2 == len(cited)

        claims = client.fetch_claims([flund.qid])[flund.qid]
        (unclassified,) = claims[properties["instance_of"]]
        value = unclassified["mainsnak"]["datavalue"]["value"]
        assert value["id"] == items["unclassified_entity"]
        (hint,) = claims[properties["type_hint"]]
        assert hint["mainsnak"]["datavalue"]["value"] == "ship"
        (support,) = [
            reference["snaks"]
            for reference in hint["references"]
            if reference["hash"] == supports[hint["id"]].primary_hash
        ]
        (excerpt,) = support[properties["transcription_excerpt"]]
        assert "RMS Flund" in excerpt["datavalue"]["value"]["text"]
        assert unclassified["id"] in supports

        _synchronize(client)
        frozen = watermark(client)
        for request, chosen, applied in (
            (created.request, (kind,), typed),
            (joined.request, selections, later),
        ):
            repeated = apply_reviewed_claims(
                store,
                prepare_claim_review(
                    store, request, registry, selections=chosen
                ),
                client,
                record_dir=tmp_path / "records",
            )
            assert repeated.receipts == applied.receipts
        assert watermark(client) == frozen
