"""Historical consent is scoped to exact meaning, evidence and assignments."""

import copy
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest
from wikibaseintegrator.datatypes import Item, String
from wikibaseintegrator.wbi_enums import WikibaseRank

from tests.unit.test_identity_provenance import Wiki
from yizkr.claims import ArtifactRef, Claim, ClaimBatch
from yizkr.core.write_recovery import (
    GENERATION_PAGE,
    CreationRegistry,
    write_existing,
)
from yizkr.pipeline.assignment_stages import accept_reviewed_assignments
from yizkr.pipeline.assignment_writes import apply_reviewed_claims
from yizkr.pipeline.claim_review import (
    LOCATION_REFUSALS,
    ClaimDecisionInput,
    ClaimRefusal,
    ClaimRefused,
    ClaimSelection,
    KindSelection,
    locate_support,
    pin_claim_review,
    prepare_claim_review,
    prepare_source_claims,
    record_claim_decisions,
)
from yizkr.pipeline.identity_review import ReviewRefused, ReviewStore
from yizkr.pipeline.review_stages import (
    MentionKey,
    ReviewBlocker,
    ReviewProposal,
    ReviewRequest,
    ReviewSource,
    prepare_review,
)
from yizkr.pipeline.transcribe import TranscribedPage, Transcription

WHEN = "2026-01-01T12:00:00Z"
TEXT = "Leopold Löbig gave refuge to Klara Löbig in Rekau."


def local(key):
    return {"kind": "local", "local_id": key}


def item(key):
    return {"type": "item", "value": local(key)}


@pytest.fixture
def case(tmp_path, request):
    native = getattr(request, "param", False)
    wiki = Wiki(detached=True)
    registry = CreationRegistry(wiki)
    artifact = ArtifactRef.from_bytes(b"fictional refuge account")
    source_item = wiki.wbi.item.new()
    source_item.labels.set("en", "Fictional refuge account")
    source_item.claims.add(
        String(prop_nr=wiki.vocabulary()[0]["media_sha1"], value=artifact.sha1)
    )
    registry.create(
        {"kind": "source", "sha1": artifact.sha1},
        source_item,
        summary="fixture source",
    )
    entities = [
        {
            "id": "leopold",
            "label": "Leopold Löbig",
            "kind": "human",
            "mention_lines": [1],
        },
        {
            "id": "klara",
            "label": "Klara Löbig",
            "kind": "human",
            "mention_lines": [1],
        },
        {
            "id": "rekau",
            "label": "Rekau",
            "kind": "place",
            "type_hint": "town",
            "mention_lines": [1],
        },
    ]
    batch = ClaimBatch.model_validate(
        {
            "extraction_run": {
                "model_identifier": "fictional",
                "pipeline_version": "test",
                "started_at": WHEN,
            },
            "entities": entities,
            "claims": [
                {
                    "subject": local("leopold"),
                    "property": "gave_refuge_to",
                    "value": item("klara"),
                    "qualifiers": [
                        {"property": "location", "value": item("rekau")},
                        {
                            "property": "point_in_time",
                            "value": {
                                "type": "time",
                                "year": 1900,
                                "precision": "year",
                            },
                        },
                    ],
                    "source": {
                        "artifact": artifact.model_dump(),
                        "transcription_excerpt": {
                            "text": TEXT,
                            "language": "en",
                        },
                    },
                }
            ],
        }
    )
    reading = Transcription(
        artifact=artifact, text=TEXT, language="en", engine="fixture"
    )
    if native:
        from yizkr.claims import SourceSupport
        from yizkr.pipeline.source_context import LocatedReading, SourceContext
        from yizkr.pipeline.transcribe import reading_digest

        support = SourceSupport(
            container=artifact,
            part_id="a" * 64,
            locator={"kind": "page_body", "position": 1},
            reading_sha256=reading_digest(reading),
        )
        reading.source_context = SourceContext(
            container=artifact,
            readings=[
                LocatedReading(
                    start=0, end=len(TEXT), owner=artifact, support=support
                )
            ],
        )
        batch.claims[0].source.support = support
    bindings, proposals = {}, []
    for entity in entities:
        target = wiki.wbi.item.new()
        target.labels.set("en", entity["label"])
        binding = registry.create(
            {"kind": "fictional-claim-target", "name": entity["id"]},
            target,
            summary="fixture target",
        )
        bindings[entity["id"]] = binding
        proposals.append(
            ReviewProposal(
                operation="assign",
                mentions=(
                    MentionKey(
                        artifact_sha1=artifact.sha1, local_id=entity["id"]
                    ),
                ),
                target=binding,
            )
        )
    request = ReviewRequest(
        sources=(ReviewSource(artifact.sha1, batch, reading),),
        proposals=tuple(proposals),
        current_targets=tuple(bindings.values()),
    )
    database = tmp_path / "review.sqlite"
    with ReviewStore(database) as store:
        identity = prepare_review(store, request)
        for proposal in identity.proposals:
            store.decide(
                proposal.id,
                proposal.revision,
                expected_digest=proposal.digest,
                outcome="approve",
                actor="curator",
                time=WHEN,
            )
        accepted = accept_reviewed_assignments(store, request, registry)
        yield SimpleNamespace(
            wiki=wiki,
            registry=registry,
            store=store,
            request=request,
            selection=ClaimSelection(artifact_sha1=artifact.sha1, index=0),
            accepted=accepted,
            bindings=bindings,
            database=database,
        )


def prepare(case, request=None, selections=None):
    return prepare_claim_review(
        case.store,
        request or case.request,
        case.registry,
        selections=selections or (case.selection,),
    )


def approve(case, prepared, **kwargs):
    inputs = [
        ClaimDecisionInput(
            proposal_id=c.proposal.id,
            expected_digest=c.proposal.digest,
            outcome="approve",
            actor="curator",
            time=WHEN,
            **kwargs,
        )
        for c in prepared.claims
    ]
    return record_claim_decisions(case.store, prepared, inputs)


def replace_batch(request, batch):
    return replace(
        request, sources=(replace(request.sources[0], batch=batch),)
    )


def test_all_assignment_roles_require_separate_historical_consent(case):
    pages = dict(case.wiki._recovery_pages)
    graph = {
        qid: copy.deepcopy(entity.get_json())
        for qid, entity in case.wiki.wbi.item.store.items()
    }
    prepared = prepare(case)
    claim = prepared.claims[0]
    assert len(claim.roles) == 3
    assert {r.role.split(":")[0] for r in claim.roles} == {
        "subject",
        "object",
        "qualifier",
    }
    assert all(
        case.accepted.snapshot.assignments[r.mention_id] == r.assignment
        for r in claim.roles
    )
    with (
        pytest.raises(ReviewRefused, match="affirmative approval"),
        pin_claim_review(case.store, prepared),
    ):
        pytest.fail("identity consent is not claim approval")
    decisions = approve(case, prepared)
    with ReviewStore(case.database) as reopened:
        current = prepare_claim_review(
            reopened, case.request, case.registry, selections=(case.selection,)
        )
        assert current.claims[0].decision == decisions[0]
        with pin_claim_review(reopened, current):
            pass
    assert pages == case.wiki._recovery_pages
    assert graph == {
        qid: entity.get_json()
        for qid, entity in case.wiki.wbi.item.store.items()
    }


def test_local_renumber_order_and_run_metadata_preserve_meaning(case):
    original = prepare(case)
    approve(case, original)
    raw = case.request.sources[0].batch.model_dump(mode="json")
    names = {"leopold": "b", "klara": "c", "rekau": "a"}

    def rename(value):
        if isinstance(value, dict):
            if value.get("kind") == "local":
                value["local_id"] = names[value["local_id"]]
            for child in value.values():
                rename(child)
        elif isinstance(value, list):
            for child in value:
                rename(child)

    rename(raw)
    for entity in raw["entities"]:
        entity["id"] = names[entity["id"]]
    raw["entities"].reverse()
    raw["claims"][0]["qualifiers"].reverse()
    raw["extraction_run"]["started_at"] = "2026-02-01T12:00:00Z"
    raw["extraction_run"]["model_identifier"] = "different fictional producer"
    raw["claims"][0]["confidence"] = 0.8
    current = replace_batch(case.request, ClaimBatch.model_validate(raw))
    current = replace(
        current,
        proposals=tuple(
            p.model_copy(
                update={
                    "mentions": tuple(
                        m.model_copy(update={"local_id": names[m.local_id]})
                        for m in p.mentions
                    )
                }
            )
            for p in current.proposals
        ),
    )
    for binding in case.bindings.values():
        entity = case.wiki.wbi.item.get(binding.qid)
        entity.labels.set("en", "Curator display")
        write_existing(entity, summary="fixture curator edit")
    repeated = prepare(case, current)
    assert repeated.claims[0].basis == original.claims[0].basis
    assert repeated.claims[0].proposal.id == original.claims[0].proposal.id
    assert repeated.claims[0].decision is not None
    assert repeated.claims[0].provenance != original.claims[0].provenance
    with pin_claim_review(case.store, repeated):
        pass


def test_new_evidence_does_not_reapprove_identity_or_existing_claim(case):
    first = prepare(case)
    approve(case, first)
    batch = case.request.sources[0].batch.model_copy(deep=True)
    added = batch.claims[0].model_copy(
        update={
            "property": "residence",
            "value": batch.claims[0].qualifiers[0].value,
            "qualifiers": [],
        }
    )
    batch.claims.append(added)
    current = replace_batch(case.request, batch)
    prepared = prepare(
        case,
        current,
        (case.selection, case.selection.model_copy(update={"index": 1})),
    )
    assert prepared.claims[0].decision is not None
    assert prepared.claims[0].proposal == first.claims[0].proposal
    assert prepared.claims[1].decision is None
    assert all(
        r.assignment == case.accepted.snapshot.assignments[r.mention_id]
        for c in prepared.claims
        for r in c.roles
    )
    approve(case, prepared)
    with pin_claim_review(
        case.store, prepare(case, current, prepared.selections)
    ):
        pass


@pytest.mark.parametrize(
    "change", ["old_value", "interpretation", "support", "blocked", "revoke"]
)
def test_identity_or_support_material_change_cannot_use_old_consent(
    case, change
):
    original = prepare(case)
    approve(case, original)
    batch = case.request.sources[0].batch.model_copy(deep=True)
    current = case.request
    if change == "old_value":
        batch.claims[0].qualifiers[1].value.year += 1
    elif change == "interpretation":
        batch.entities[0].aliases.append("Leopold")
    elif change == "support":
        batch.claims[0].source.transcription_excerpt.text = "Klara Löbig"
    elif change == "blocked":
        current = replace(
            current,
            blocked=(
                ReviewBlocker(
                    mention=current.proposals[0].mentions[0],
                    reasons=("new validation failure",),
                ),
            ),
        )
    else:
        proposal = original.identity.proposals[0]
        case.store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="reject",
            actor="curator",
            time=WHEN,
            expected_decision_revision=1,
        )
    current = replace_batch(current, batch)
    with pytest.raises(ReviewRefused):
        prepare(case, current)


def test_new_warning_has_no_old_claim_approval(case):
    original = prepare(case)
    approve(case, original)
    warning = case.selection.model_copy(
        update={"warnings": ("uncertain historical reading",)}
    )
    revised = prepare(case, selections=(warning,))
    assert revised.claims[0].proposal.id != original.claims[0].proposal.id
    assert revised.claims[0].decision is None
    with (
        pytest.raises(ReviewRefused, match="affirmative"),
        pin_claim_review(case.store, revised),
    ):
        pytest.fail("a new warning needs claim review")


def test_pin_excludes_claim_and_identity_edits_and_detects_stale_decision(
    case,
):
    prepared = prepare(case)
    approve(case, prepared)
    current = prepare(case)
    claim = current.claims[0]
    request = ClaimDecisionInput(
        proposal_id=claim.proposal.id,
        expected_digest=claim.proposal.digest,
        outcome="reject",
        actor="curator",
        time=WHEN,
        expected_decision_revision=1,
    )
    with ReviewStore(case.database) as other:
        other._db.execute("PRAGMA busy_timeout=0")
        with (
            pin_claim_review(case.store, current),
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            record_claim_decisions(other, current, (request,))
        record_claim_decisions(other, current, (request,))
    with (
        pytest.raises(ReviewRefused, match="changed before"),
        pin_claim_review(case.store, current),
    ):
        pytest.fail("the recorded approval was revoked")


def test_failed_decision_packet_is_atomic(case):
    first = prepare(case)
    warning = prepare(
        case,
        selections=(
            case.selection.model_copy(
                update={"warnings": ("review separately",)}
            ),
        ),
    )
    both = replace(first, claims=first.claims + warning.claims)
    inputs = [
        ClaimDecisionInput(
            proposal_id=c.proposal.id,
            expected_digest=c.proposal.digest,
            outcome="approve",
            actor="curator",
            time=WHEN,
            expected_decision_revision=123 if i else None,
        )
        for i, c in enumerate(both.claims)
    ]
    with pytest.raises(ReviewRefused, match="changed since"):
        record_claim_decisions(case.store, both, inputs)
    assert all(
        case.store.get_claim_decision(c.proposal.id) is None
        for c in both.claims
    )


def test_bare_qid_cannot_erase_object_role(case):
    batch = case.request.sources[0].batch.model_copy(deep=True)
    raw = batch.claims[0].model_dump(mode="json")
    raw["value"] = {
        "type": "item",
        "value": {"kind": "qid", "qid": case.bindings["klara"].qid},
    }
    batch.claims[0] = Claim.model_validate(raw)
    with pytest.raises(ReviewRefused, match="bare QID"):
        prepare(case, replace_batch(case.request, batch))


def test_depicts_requires_its_explicit_association_confirmation(case):
    # Review storage checks the property independently of packet shape; a
    # source-valid face workflow must still provide its own reading admission.
    prepared = prepare(case)
    basis = copy.deepcopy(prepared.claims[0].basis)
    basis["claim"]["property"] = "depicts"
    proposal = case.store.propose_claim(
        basis, origin={"method": "fictional face review"}
    )
    current = replace(
        prepared,
        claims=(
            replace(
                prepared.claims[0],
                basis=basis,
                proposal=proposal,
                decision=None,
            ),
        ),
    )
    with pytest.raises(ReviewRefused, match="explicit association"):
        approve(case, current)
    decision = approve(case, current, depicts_confirmed=True)[0]
    assert decision.depicts_confirmed


def test_unlocated_or_ambiguous_literal_support_refuses(case):
    source = case.request.sources[0]
    batch = source.batch.model_copy(deep=True)
    batch.claims[0].source.transcription_excerpt = None
    with pytest.raises(ReviewRefused):
        prepare(case, replace_batch(case.request, batch))
    repeated = source.reading.model_copy(update={"text": TEXT + "\n" + TEXT})
    current = replace(
        case.request, sources=(replace(source, reading=repeated),)
    )
    with pytest.raises(ReviewRefused):
        prepare(case, current)


def test_proven_reading_offset_shift_keeps_claim_consent(case):
    original = prepare(case)
    approve(case, original)
    source = case.request.sources[0]
    batch = source.batch.model_copy(deep=True)
    for entity in batch.entities:
        entity.mention_lines = [2]
    shifted = replace(
        case.request,
        sources=(
            replace(
                source,
                batch=batch,
                reading=source.reading.model_copy(
                    update={"text": "\n" + TEXT}
                ),
            ),
        ),
    )
    current = prepare(case, shifted)
    assert current.claims[0].proposal == original.claims[0].proposal
    assert current.claims[0].provenance["source"]["start"] == 1
    with pin_claim_review(case.store, current):
        pass


def test_new_rejection_of_active_target_blocks_claim_application(case):
    original = prepare(case)
    approve(case, original)
    first = case.request.proposals[0]
    other = first.model_copy(
        update={"before": {"reason": "distinct review scope"}}
    )
    current = replace(case.request, proposals=(*case.request.proposals, other))
    prepared = prepare_review(case.store, current)
    proposal = next(p for p in prepared.proposals if p.before)
    case.store.decide(
        proposal.id,
        proposal.revision,
        expected_digest=proposal.digest,
        outcome="reject",
        actor="curator",
        time=WHEN,
    )
    with pytest.raises(ReviewRefused, match="unblocked identity"):
        prepare(case, current)


def test_source_hash_without_creation_authority_cannot_supply_approval(case):
    source = case.request.sources[0]
    alias = ArtifactRef.from_bytes(b"fictional renamed source identity")
    item = case.wiki.wbi.item.new()
    item.labels.set("en", "Fictional unregistered source")
    item.claims.add(
        String(
            prop_nr=case.wiki.vocabulary()[0]["media_sha1"], value=alias.sha1
        )
    )
    item.write()
    batch = source.batch.model_copy(deep=True)
    batch.claims[0].source.artifact = alias
    current = replace(
        case.request,
        sources=(
            ReviewSource(
                alias.sha1,
                batch,
                source.reading.model_copy(update={"artifact": alias}),
            ),
        ),
        proposals=(),
    )
    with pytest.raises(ReviewRefused, match="source has no verified creation"):
        prepare(
            case, current, (ClaimSelection(artifact_sha1=alias.sha1, index=0),)
        )


def test_explicit_override_retains_rejected_origin_and_confirmed_replacement(
    tmp_path,
):
    from tests.unit.test_assignment_stages import binding
    from tests.unit.test_review_stages import request as fictional_request
    from yizkr.pipeline.identity_origins import (
        owner_override_evidence,
        verified_owner_override,
    )

    wiki = Wiki(detached=True)
    registry = CreationRegistry(wiki)
    wrong, right = binding(wiki, 1), binding(wiki, 2)
    initial = fictional_request()
    key = initial.proposals[0].mentions[0]
    old = ReviewProposal(
        operation="assign",
        mentions=(key,),
        target=wrong,
        origin={"method": "adjudicated", "run_id": "fictional-origin"},
    )
    initial = replace(
        initial, proposals=(old,), current_targets=(wrong, right)
    )
    with ReviewStore(tmp_path / "override.sqlite") as store:
        prepared = prepare_review(store, initial)
        proposal = prepared.proposals[0]
        rejected = store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="reject",
            actor="curator",
            time=WHEN,
        )
        evidence = owner_override_evidence(
            store,
            proposal.id,
            replacement_mention=prepared.mentions[key.key],
            target=right,
            reason="The proposed target is the other source occurrence.",
        )
        replacement = ReviewProposal(
            operation="assign",
            mentions=(key,),
            target=right,
            evidence=evidence,
            origin={"method": "owner_override"},
        )
        current = replace(initial, proposals=(old, replacement))
        reviewed = prepare_review(store, current)
        proposal = next(
            p
            for p in reviewed.proposals
            if p.target.entity_id == right.entity_id
        )
        confirmed = store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="curator",
            time=WHEN,
        )
        accepted = accept_reviewed_assignments(store, current, registry)
        found = verified_owner_override(confirmed, accepted.snapshot)
        assert found.rejected == rejected
        assert found.rejected.proposal.origin["method"] == "adjudicated"
        assert found.target.entity_id == right.entity_id
        assert confirmed.actor == "curator"
        with pytest.raises(ReviewRefused, match="retained decision"):
            verified_owner_override(
                confirmed,
                accepted.snapshot.model_copy(update={"constraints": ()}),
            )
        # A label on a normal decision is never evidence of an override.
        forged = confirmed.model_copy(
            update={
                "proposal": confirmed.proposal.model_copy(
                    update={"basis": {"evidence": {}}}
                )
            }
        )
        with pytest.raises(ReviewRefused, match="lacks material"):
            verified_owner_override(forged, accepted.snapshot)


def test_fresh_same_target_reapproval_preserves_assignment_origin(case):
    original = prepare(case)
    approve(case, original)
    batch = case.request.sources[0].batch.model_copy(deep=True)
    batch.claims[0].qualifiers[1].value.year += 1
    current = replace_batch(case.request, batch)
    review = prepare_review(case.store, current)
    for proposal in review.proposals:
        prior = case.store.get_decision(proposal.id)
        case.store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="curator",
            time=WHEN,
            expected_decision_revision=prior.revision,
        )
    accepted = accept_reviewed_assignments(case.store, current, case.registry)
    assert accepted.snapshot.assignments == case.accepted.snapshot.assignments
    pending = prepare(case, current)
    assert pending.claims[0].proposal != original.claims[0].proposal
    assert pending.claims[0].decision is None
    approve(case, pending)
    with pin_claim_review(case.store, prepare(case, current)):
        pass


@pytest.mark.parametrize("case", [True], indirect=True)
def test_native_support_checks_reading_and_preserves_proven_offset_shift(case):
    from yizkr.pipeline.transcribe import reading_digest

    original = prepare(case)
    approve(case, original)
    source = case.request.sources[0]
    batch = source.batch.model_copy(deep=True)
    reading = source.reading.model_copy(deep=True)
    reading.text = "\n" + reading.text
    span = reading.source_context.readings[0]
    span.start += 1
    span.end += 1
    span.support.reading_sha256 = reading_digest(reading)
    batch.claims[0].source.support = span.support.model_copy(deep=True)
    for entity in batch.entities:
        entity.mention_lines = [2]
    current = replace(
        case.request, sources=(replace(source, batch=batch, reading=reading),)
    )
    shifted = prepare(case, current)
    assert shifted.claims[0].proposal == original.claims[0].proposal
    with pin_claim_review(case.store, shifted):
        pass
    span.support.reading_sha256 = "b" * 64
    with pytest.raises(ReviewRefused):
        prepare(case, current)


@pytest.mark.parametrize("negative", ["rejected_same", "different"])
def test_current_negative_cannot_split_accepted_component(tmp_path, negative):
    from tests.unit.test_assignment_stages import assigned_request, binding

    wiki = Wiki(detached=True)
    registry = CreationRegistry(wiki)
    request = assigned_request(binding(wiki))
    source = request.sources[0]
    text = "Leopold Löbig, born in 1900.\nKlara Löbig."
    batch = source.batch.model_copy(deep=True)
    batch.claims = [
        Claim.model_validate(
            {
                "subject": local("leopold"),
                "property": "date_of_birth",
                "value": {"type": "time", "year": 1900, "precision": "year"},
                "source": {
                    "artifact": {"sha1": source.artifact_sha1},
                    "transcription_excerpt": {
                        "text": text.splitlines()[0],
                        "language": "en",
                    },
                },
            }
        )
    ]
    request = replace(
        request,
        sources=(
            replace(
                source,
                batch=batch,
                reading=source.reading.model_copy(update={"text": text}),
            ),
        ),
    )
    item_ = wiki.wbi.item.new()
    item_.labels.set("en", "Fictional birth and family note")
    item_.claims.add(
        String(
            prop_nr=wiki.vocabulary()[0]["media_sha1"],
            value=source.artifact_sha1,
        )
    )
    registry.create(
        {"kind": "source", "sha1": source.artifact_sha1},
        item_,
        summary="fixture source",
    )
    selection = ClaimSelection(artifact_sha1=source.artifact_sha1, index=0)
    with ReviewStore(tmp_path / "negative.sqlite") as store:
        identity = prepare_review(store, request)
        for p in identity.proposals:
            store.decide(
                p.id,
                p.revision,
                expected_digest=p.digest,
                outcome="approve",
                actor="curator",
                time=WHEN,
            )
        accepted = accept_reviewed_assignments(store, request, registry)
        assert (
            len({a.entity_id for a in accepted.snapshot.assignments.values()})
            == 1
        )
        current = prepare_claim_review(
            store, request, registry, selections=(selection,)
        )
        claim = current.claims[0]
        record_claim_decisions(
            store,
            current,
            (
                ClaimDecisionInput(
                    proposal_id=claim.proposal.id,
                    expected_digest=claim.proposal.digest,
                    outcome="approve",
                    actor="curator",
                    time=WHEN,
                ),
            ),
        )
        same = next(p for p in identity.proposals if p.operation == "same")
        if negative == "rejected_same":
            store.decide(
                same.id,
                same.revision,
                expected_digest=same.digest,
                outcome="reject",
                actor="curator",
                time=WHEN,
                expected_decision_revision=1,
            )
        else:
            proposed = ReviewProposal(
                operation="different", mentions=request.proposals[1].mentions
            )
            request = replace(
                request, proposals=(*request.proposals, proposed)
            )
            review = prepare_review(store, request)
            different = next(
                p for p in review.proposals if p.operation == "different"
            )
            store.decide(
                different.id,
                different.revision,
                expected_digest=different.digest,
                outcome="approve",
                actor="curator",
                time=WHEN,
            )
        pages = dict(wiki._recovery_pages)
        with pytest.raises(ReviewRefused, match="identity|split"):
            prepare_claim_review(
                store, request, registry, selections=(selection,)
            )
        assert wiki._recovery_pages == pages
        assert registry.assignment_snapshot() == accepted.snapshot


def test_new_same_cannot_merge_an_unselected_accepted_entity(case):
    source = case.request.sources[0]
    batch = source.batch.model_copy(deep=True)
    # The selected addition uses Leopold and the place, not Klara; Klara is
    # still relevant because the new identity proposal joins her to Leopold.
    batch.claims.append(
        batch.claims[0].model_copy(
            update={
                "property": "residence",
                "value": batch.claims[0].qualifiers[0].value,
                "qualifiers": [],
            }
        )
    )
    current = replace_batch(case.request, batch)
    same = ReviewProposal(
        operation="same",
        mentions=(
            current.proposals[0].mentions[0],
            current.proposals[1].mentions[0],
        ),
    )
    current = replace(current, proposals=(*current.proposals, same))
    review = prepare_review(case.store, current)
    for proposal in review.proposals:
        previous = case.store.get_decision(proposal.id)
        rejecting_old_target = (
            proposal.operation == "assign"
            and proposal.target.entity_id == case.bindings["klara"].entity_id
        )
        case.store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            expected_decision_revision=previous.revision if previous else None,
            outcome="reject" if rejecting_old_target else "approve",
            actor="curator",
            time=WHEN,
        )
    with pytest.raises(ReviewRefused, match="unsupported"):
        prepare(
            case, current, (case.selection.model_copy(update={"index": 1}),)
        )
    assert case.registry.assignment_snapshot() == case.accepted.snapshot


@pytest.mark.parametrize("fault", ["mention", "entity", "binding", "revision"])
def test_saved_claim_role_requires_its_exact_assignment_binding(case, fault):
    from yizkr.pipeline.claim_review import ClaimRole

    original = prepare(case).claims[0].roles[0]
    raw = original.model_dump(mode="json")
    if fault == "mention":
        raw["mention_id"] = "f" * 32
    elif fault == "entity":
        raw["assignment"]["entity_id"] = "f" * 32
    elif fault == "binding":
        raw["binding"]["binding"]["entity_id"] = "f" * 32
    else:
        raw["assignment"]["mention_revision"] += 1
    with pytest.raises(ValueError, match="claim role"):
        ClaimRole.model_validate(raw)
    assert (
        ClaimRole.model_validate(original.model_dump(mode="json")) == original
    )


RESIDENCE = "Agnes Nertler lived in Rekau."


def whole(case, request, sources=None, **kwargs):
    return prepare_source_claims(
        case.store,
        request,
        case.registry,
        sources=sources or (request.sources[0].artifact_sha1,),
        **kwargs,
    )


def refused(prepared):
    return {
        (r.artifact_sha1, r.index): (r.code, r.category)
        for r in prepared.refusals
    }


def stored_claim_proposals(case):
    db = sqlite3.connect(case.database)
    try:
        return db.execute("SELECT COUNT(*) FROM claim_proposals").fetchone()[0]
    finally:
        db.close()


def three_claims(case):
    """The fixture's source with an unlocatable and an unassigned claim."""
    source = case.request.sources[0]
    raw = source.batch.model_dump(mode="json")
    raw["entities"].append(
        {
            "id": "agnes",
            "label": "Agnes Nertler",
            "kind": "human",
            "mention_lines": [2],
        }
    )
    absent = copy.deepcopy(raw["claims"][0])
    absent["source"]["transcription_excerpt"]["text"] = TEXT.replace(
        "Rekau", "Flörburg"
    )
    unassigned = {
        "subject": local("agnes"),
        "property": "residence",
        "value": item("rekau"),
        "source": {
            "artifact": raw["claims"][0]["source"]["artifact"],
            "transcription_excerpt": {"text": RESIDENCE, "language": "en"},
        },
    }
    raw["claims"] += [absent, unassigned]
    reading = source.reading.model_copy(
        update={"text": TEXT + "\n" + RESIDENCE}
    )
    return replace(
        case.request,
        sources=(
            replace(
                source, batch=ClaimBatch.model_validate(raw), reading=reading
            ),
        ),
    )


def test_whole_source_prepares_admitted_claims_and_reports_the_rest(case):
    request = three_claims(case)
    sha1 = request.sources[0].artifact_sha1
    with pytest.raises(ClaimRefused) as explicit:
        prepare(
            case,
            request,
            tuple(ClaimSelection(artifact_sha1=sha1, index=i) for i in (0, 2)),
        )
    assert explicit.value.code == "no_assignment"
    assert stored_claim_proposals(case) == 0
    prepared = whole(case, request, warnings={(sha1, 0): ("caller note",)})
    assert [c.selection.index for c in prepared.claims] == [0]
    assert prepared.selections == (prepared.claims[0].selection,)
    assert prepared.claims[0].selection.warnings == ("caller note",)
    assert refused(prepared) == {
        (sha1, 1): ("excerpt_absent", "support"),
        (sha1, 2): ("no_assignment", "assignments"),
    }
    assert all(r.message for r in prepared.refusals)
    assert stored_claim_proposals(case) == 1
    selected = prepare(case, request, (prepared.claims[0].selection,))
    assert selected.claims[0].proposal == prepared.claims[0].proposal


def test_whole_source_reports_an_excerpt_the_reading_repeats(case):
    request = three_claims(case)
    source = request.sources[0]
    batch = source.batch.model_copy(deep=True)
    repeated = batch.claims[0].model_copy(deep=True)
    repeated.source.transcription_excerpt.text = "Löbig"
    batch.claims.append(repeated)
    prepared = whole(case, replace_batch(request, batch))
    assert [c.selection.index for c in prepared.claims] == [0]
    assert refused(prepared)[source.artifact_sha1, 3] == (
        "excerpt_repeated",
        "support",
    )


def test_the_public_location_check_is_the_one_preparation_applies(case):
    """locate_support gives each claim of a source what whole-source
    preparation gives it: a prepared claim's located support, the location
    code of a claim refused for its support, and a location for a claim
    refused for a role."""
    request = three_claims(case)
    source = request.sources[0]
    batch = source.batch.model_copy(deep=True)
    repeated = batch.claims[0].model_copy(deep=True)
    repeated.source.transcription_excerpt.text = "Löbig"
    batch.claims.append(repeated)
    prepared = whole(case, replace_batch(request, batch))
    located, codes = {}, {}
    for index, claim in enumerate(batch.claims):
        try:
            located[index] = locate_support(claim.source, source.reading)
        except ClaimRefused as refusal:
            codes[index] = refusal.code
    assert [c.selection.index for c in prepared.claims] == [0]
    assert prepared.claims[0].provenance["source"] == located[0]
    assert codes == {
        index: code
        for (_, index), (code, _) in refused(prepared).items()
        if code in LOCATION_REFUSALS
    }
    assert set(codes) == {1, 3}
    # the claim refused for its unassigned role is one the check locates
    assert refused(prepared)[source.artifact_sha1, 2][0] == "no_assignment"
    assert 2 in located


@pytest.mark.parametrize(
    "fault", ["empty", "repeated", "outside", "index", "unnamed"]
)
def test_malformed_whole_source_arguments_refuse_the_call(case, fault):
    sha1 = case.request.sources[0].artifact_sha1
    absent = ArtifactRef.from_bytes(b"fictional absent source").sha1
    sources = {
        "empty": (),
        "repeated": (sha1, sha1),
        "outside": (sha1, absent),
    }.get(fault, (sha1,))
    warnings = {
        "index": {(sha1, 1): ("caller note",)},
        "unnamed": {(absent, 0): ("caller note",)},
    }.get(fault)
    with pytest.raises(ReviewRefused) as refusal:
        prepare_source_claims(
            case.store,
            case.request,
            case.registry,
            sources=sources,
            warnings=warnings,
        )
    assert type(refusal.value) is ReviewRefused
    assert stored_claim_proposals(case) == 0


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("unregistered", "source_not_unique"),
        ("registered_twice", "source_not_unique"),
        ("unbound", "source_unbound"),
        ("unverifiable", "source_unbound"),
        ("no_reading", "no_reading"),
        ("resolved", "resolved_entities"),
    ],
)
def test_source_problem_refuses_only_that_source(case, problem, code):
    other = ArtifactRef.from_bytes(b"fictional Stupfield residence note")
    text = "Gustav Löbig lived in Stupfield."
    first = case.request.sources[0].artifact_sha1
    residence = {
        "subject": local("gustav"),
        "property": "residence",
        "value": item("stupfield"),
        "source": {
            "artifact": other.model_dump(),
            "transcription_excerpt": {"text": text, "language": "en"},
        },
    }
    # The second claim also fails a check of its own: it cites the first
    # source. The problem of its source is still the one reported for it.
    cites_first = copy.deepcopy(residence)
    cites_first["source"]["artifact"]["sha1"] = first
    batch = ClaimBatch.model_validate(
        {
            "extraction_run": {
                "model_identifier": "fictional",
                "pipeline_version": "test",
                "started_at": WHEN,
            },
            "entities": [
                {
                    "id": "gustav",
                    "label": "Gustav Löbig",
                    "kind": "human",
                    "mention_lines": [1],
                    "qid": "Q999" if problem == "resolved" else None,
                },
                {
                    "id": "stupfield",
                    "label": "Stupfield",
                    "kind": "place",
                    "mention_lines": [1],
                },
            ],
            "claims": [residence, cites_first],
        }
    )
    reading = Transcription(
        artifact=other, text=text, language="en", engine="fixture"
    )

    def source_item():
        new = case.wiki.wbi.item.new()
        new.labels.set("en", "Fictional Stupfield residence note")
        new.claims.add(
            String(
                prop_nr=case.wiki.vocabulary()[0]["media_sha1"],
                value=other.sha1,
            )
        )
        return new

    if problem in ("registered_twice", "unverifiable"):
        binding = case.registry.create(
            {"kind": "source", "sha1": other.sha1},
            source_item(),
            summary="fixture source",
        )
    if problem in ("registered_twice", "unbound"):
        source_item().write()
    if problem == "unverifiable":
        # The creation receipt survives without its dispatch record, so the
        # registry cannot verify the source's binding.
        (dispatch,) = [
            title
            for title in case.wiki._recovery_pages
            if title.endswith(f"/{binding.intent_key}/dispatch")
        ]
        del case.wiki._recovery_pages[dispatch]
    request = replace(
        case.request,
        sources=(
            *case.request.sources,
            ReviewSource(
                other.sha1, batch, None if problem == "no_reading" else reading
            ),
        ),
    )
    prepared = whole(case, request, sources=(first, other.sha1))
    assert [c.selection.artifact_sha1 for c in prepared.claims] == [first]
    assert [(r.artifact_sha1, r.index, r.code) for r in prepared.refusals] == [
        (other.sha1, 0, code),
        (other.sha1, 1, code),
    ]
    assert stored_claim_proposals(case) == len(prepared.claims)
    context = whole(case, request, sources=(first,))
    assert context.refusals == ()
    assert [c.proposal for c in context.claims] == [
        c.proposal for c in prepared.claims
    ]


def test_preparing_a_source_again_keeps_its_proposals_and_decisions(case):
    request = three_claims(case)
    first = whole(case, request)
    decisions = approve(case, first)
    again = whole(case, request)
    assert [c.proposal for c in again.claims] == [
        c.proposal for c in first.claims
    ]
    assert [c.decision for c in again.claims] == list(decisions)
    assert again.refusals == first.refusals
    assert stored_claim_proposals(case) == len(first.claims)


def test_refused_claim_is_prepared_once_its_cause_is_removed(case):
    request = three_claims(case)
    sha1 = request.sources[0].artifact_sha1
    assert refused(whole(case, request))[sha1, 2][0] == "no_assignment"
    target = case.wiki.wbi.item.new()
    target.labels.set("en", "Agnes Nertler")
    binding = case.registry.create(
        {"kind": "fictional-claim-target", "name": "agnes"},
        target,
        summary="fixture target",
    )
    mention = MentionKey(artifact_sha1=sha1, local_id="agnes")
    current = replace(
        request,
        proposals=(
            *request.proposals,
            ReviewProposal(
                operation="assign", mentions=(mention,), target=binding
            ),
        ),
        current_targets=(*request.current_targets, binding),
    )
    review = prepare_review(case.store, current)
    proposal = next(
        p
        for p in review.proposals
        if p.target and p.target.entity_id == binding.entity_id
    )
    case.store.decide(
        proposal.id,
        proposal.revision,
        expected_digest=proposal.digest,
        outcome="approve",
        actor="curator",
        time=WHEN,
    )
    accept_reviewed_assignments(
        case.store,
        current,
        case.registry,
        scope=(review.mentions[mention.key].id,),
    )
    prepared = whole(case, current)
    assert [c.selection.index for c in prepared.claims] == [0, 2]
    assert set(refused(prepared)) == {(sha1, 1)}


@pytest.mark.parametrize("problem", ["no_generation", "absent_mention"])
def test_request_problem_still_refuses_whole_source_preparation(case, problem):
    request, registry = case.request, case.registry
    sha1 = request.sources[0].artifact_sha1
    if problem == "no_generation":
        # A server whose deployment generation was never established.
        empty = Wiki(detached=True)
        del empty._recovery_pages[GENERATION_PAGE]
        registry = CreationRegistry(empty)
    else:
        absent = MentionKey(artifact_sha1=sha1, local_id="nobody")
        request = replace(
            request,
            proposals=(
                *request.proposals,
                ReviewProposal(
                    operation="assign",
                    mentions=(absent,),
                    target=case.bindings["leopold"],
                ),
            ),
        )
    with pytest.raises(ReviewRefused):
        prepare_source_claims(case.store, request, registry, sources=(sha1,))
    assert stored_claim_proposals(case) == 0


# -- a mention's kind and type hint -------------------------------------------

INTERVIEW = (
    "Dad's cousin Leopold was taken the first week of the war and held "
    "about a month in Peiltal.\n"
    "The hat shop, the Blue Hat, was gone before 1926.\n"
    "Nana Maisie next door minded me after school."
)
CARD = (
    "LÖBIG, Ida, née SÖRNE. Born 17.4.1881 at Moshausen.\n"
    "Son: Leopold LÖBIG, arrested 3.9.1939, held in Peiltal court prison "
    "until 1.10.1939."
)
DIRECTORY = (
    "Hutmacherei zum Blauen Hut, gegr. 1863, Inh. Sebastian Löbig, "
    "Brunnenring 35."
)
# the Blue Hat's type hint as its record gives it, and as it is kept
GIVEN_HINT = " hat \t shop"
HAT_SHOP = "hat shop"
NOTE = {"category": "identity", "text": "Dad's cousin read as Leopold Löbig"}
TARGETS = {
    "leopold": "Leopold Löbig",
    "peiltal": "Peiltal",
    "firm": "Hutmacherei zum Blauen Hut",
}


def kind_sources(hint):
    """Three fictional sources, by key: each one's language, text and
    mentions, a mention being its local id, label, kind, type hint, note,
    manifest line and the target it is assigned to (None for none). Gus
    is not on his line, so his mention has no located occurrence."""
    return {
        "interview": (
            "en",
            INTERVIEW,
            [
                ("leopold", "Leopold", "human", None, NOTE, 1, "leopold"),
                ("peiltal", "Peiltal", "place", None, None, 1, "peiltal"),
                (
                    "blue-hat",
                    "the Blue Hat",
                    "unclassified_entity",
                    hint,
                    None,
                    2,
                    "firm",
                ),
                ("nana", "Nana Maisie", "human", None, None, 3, None),
                ("gus", "Gus", "human", None, None, 1, None),
            ],
        ),
        "card": (
            "de",
            CARD,
            [("leopold", "Leopold LÖBIG", "human", None, None, 2, "leopold")],
        ),
        "directory": (
            "de",
            DIRECTORY,
            [
                (
                    "firm",
                    "Hutmacherei zum Blauen Hut",
                    "organization",
                    None,
                    None,
                    1,
                    "firm",
                )
            ],
        ),
    }


class WikiWithoutPlaces(Wiki):
    """A wiki whose vocabulary has no item for the place kind."""

    def vocabulary(self):
        properties, items = super().vocabulary()
        del items["place"]
        return properties, items


@pytest.fixture
def kinds(tmp_path, request):
    """Three registered sources whose located mentions, except Nana's and
    Gus's, are assigned to existing items that state no kind. The
    parameter is the Blue Hat's type hint and the wiki's class."""
    hint, wiki_class = getattr(request, "param", (GIVEN_HINT, Wiki))
    wiki = wiki_class(detached=True)
    registry = CreationRegistry(wiki)
    properties, items = wiki.vocabulary()
    sources, sha1s, source_qids, proposals = [], {}, {}, []
    bindings = {}
    for target, label in TARGETS.items():
        entity = wiki.wbi.item.new()
        entity.labels.set("en", label)
        bindings[target] = registry.create(
            {"kind": "fictional-claim-target", "name": target},
            entity,
            summary="fixture target",
        )
    for key, (language, text, mentions) in kind_sources(hint).items():
        artifact = ArtifactRef.from_bytes(f"fictional {key}".encode())
        source_item = wiki.wbi.item.new()
        source_item.labels.set("en", f"Fictional {key}")
        source_item.claims.add(
            String(prop_nr=properties["media_sha1"], value=artifact.sha1)
        )
        source_qids[key] = registry.create(
            {"kind": "source", "sha1": artifact.sha1},
            source_item,
            summary="fixture source",
        ).qid
        batch = ClaimBatch.model_validate(
            {
                "extraction_run": {
                    "model_identifier": "fictional",
                    "pipeline_version": "test",
                    "started_at": WHEN,
                },
                "entities": [
                    {
                        "id": local_id,
                        "label": label,
                        "kind": kind,
                        "type_hint": type_hint,
                        "note": note,
                        "mention_lines": [line],
                    }
                    for local_id, label, kind, type_hint, note, line, _ in (
                        mentions
                    )
                ],
                "claims": [],
            }
        )
        # the card is read as one page, which shows a printed number
        pages = (
            [
                TranscribedPage(
                    page=1,
                    start=0,
                    end=len(text),
                    printed_page="12",
                    status="transcribed",
                    provenance={"method": "text-layer", "engine": "fixture"},
                )
            ]
            if key == "card"
            else None
        )
        reading = Transcription(
            artifact=artifact,
            text=text,
            language=language,
            engine="fixture",
            pages=pages,
        )
        sources.append(ReviewSource(artifact.sha1, batch, reading))
        sha1s[key] = artifact.sha1
        proposals += [
            ReviewProposal(
                operation="assign",
                mentions=(
                    MentionKey(artifact_sha1=artifact.sha1, local_id=mention),
                ),
                target=bindings[target],
            )
            for mention, *_, target in mentions
            if target
        ]
    request = ReviewRequest(
        sources=tuple(sources),
        proposals=tuple(proposals),
        current_targets=tuple(bindings.values()),
    )
    database = tmp_path / "kinds.sqlite"
    with ReviewStore(database) as store:
        for proposal in prepare_review(store, request).proposals:
            store.decide(
                proposal.id,
                proposal.revision,
                expected_digest=proposal.digest,
                outcome="approve",
                actor="curator",
                time=WHEN,
            )
        accept_reviewed_assignments(store, request, registry)
        yield SimpleNamespace(
            wiki=wiki,
            registry=registry,
            store=store,
            request=request,
            database=database,
            records=tmp_path / "records",
            sha1s=sha1s,
            source_qids=source_qids,
            bindings=bindings,
            properties=properties,
            items=items,
        )


def selected(kinds, key, local_id, part="kind"):
    return KindSelection(
        artifact_sha1=kinds.sha1s[key], local_id=local_id, part=part
    )


def prepare_kinds(kinds, *selections):
    return prepare_claim_review(
        kinds.store, kinds.request, kinds.registry, selections=selections
    )


def apply_kinds(kinds, *selections):
    approve(kinds, prepare_kinds(kinds, *selections))
    return apply_reviewed_claims(
        kinds.store,
        prepare_kinds(kinds, *selections),
        kinds.wiki,
        record_dir=kinds.records,
    )


def graph(kinds):
    return copy.deepcopy(kinds.wiki._recovery_pages), {
        qid: entity.get_json()
        for qid, entity in kinds.wiki.wbi.item.store.items()
    }


def statements(kinds, target, key):
    entity = kinds.wiki.wbi.item.get(kinds.bindings[target].qid)
    return [
        statement.get_json()
        for statement in entity.claims.get(kinds.properties[key]) or ()
    ]


def snak_values(block, kinds, key):
    return [
        snak["datavalue"]["value"]
        for snak in block["snaks"].get(kinds.properties[key], [])
    ]


def blocks(statement, kinds, key):
    """The statement's reference blocks that hold a snak of `key`."""
    return [
        block
        for block in statement["references"]
        if snak_values(block, kinds, key)
    ]


def stated_in(statement, kinds):
    return {
        value["id"]
        for block in statement["references"]
        for value in snak_values(block, kinds, "stated_in")
    }


def test_a_mentions_kind_and_type_hint_are_proposed_at_its_occurrence(
    kinds,
):
    person = selected(kinds, "interview", "leopold")
    hat = selected(kinds, "interview", "blue-hat")
    hint = selected(kinds, "interview", "blue-hat", "type_hint")
    prepared = prepare_kinds(kinds, person, hat, hint)
    claims = {claim.selection: claim for claim in prepared.claims}
    line, shop, _ = INTERVIEW.splitlines()
    leopold = claims[person]
    assert leopold.claim.property == "instance_of"
    assert leopold.claim.value.value.key == "human"
    assert leopold.claim.note.model_dump() == NOTE
    assert leopold.claim.source.transcription_excerpt.text == line
    (role,) = leopold.roles
    assert role.role == "subject"
    assert role.binding.binding.qid == kinds.bindings["leopold"].qid
    assert claims[hat].claim.value.value.key == "unclassified_entity"
    assert claims[hint].claim.property == "type_hint"
    assert claims[hint].claim.value.value == HAT_SHOP
    assert claims[hint].claim.note is None
    assert {
        claims[s].claim.source.transcription_excerpt.text for s in (hat, hint)
    } == {shop}
    assert prepared.selections == (person, hat, hint)


def test_an_identity_decision_approves_no_kind(kinds):
    prepared = prepare_kinds(
        kinds,
        selected(kinds, "interview", "leopold"),
        selected(kinds, "interview", "blue-hat", "type_hint"),
    )
    assert all(claim.decision is None for claim in prepared.claims)
    before = graph(kinds)
    with pytest.raises(ReviewRefused):
        apply_reviewed_claims(
            kinds.store, prepared, kinds.wiki, record_dir=kinds.records
        )
    assert graph(kinds) == before


def test_approved_kinds_and_a_type_hint_reach_the_assigned_items(kinds):
    chosen = (
        selected(kinds, "interview", "leopold"),
        selected(kinds, "interview", "blue-hat"),
        selected(kinds, "interview", "blue-hat", "type_hint"),
    )
    result = apply_kinds(kinds, *chosen)
    assert len(result.receipts) == 3
    line, shop, _ = INTERVIEW.splitlines()
    interview = kinds.source_qids["interview"]

    (kind,) = statements(kinds, "leopold", "instance_of")
    assert kind["mainsnak"]["datavalue"]["value"]["id"] == kinds.items["human"]
    (source,) = blocks(kind, kinds, "stated_in")
    assert snak_values(source, kinds, "stated_in")[0]["id"] == interview
    (excerpt,) = snak_values(source, kinds, "transcription_excerpt")
    assert excerpt["text"] == line
    assert not snak_values(source, kinds, "judgement_note")
    # the record's judgement note goes in the process block
    (process,) = blocks(kind, kinds, "inferred_from_extraction_run")
    assert snak_values(process, kinds, "judgement_note") == [NOTE["text"]]

    (firm_kind,) = statements(kinds, "firm", "instance_of")
    assert (
        firm_kind["mainsnak"]["datavalue"]["value"]["id"]
        == kinds.items["unclassified_entity"]
    )
    (hint,) = statements(kinds, "firm", "type_hint")
    assert hint["mainsnak"]["datavalue"]["value"] == HAT_SHOP
    (source,) = blocks(hint, kinds, "stated_in")
    (excerpt,) = snak_values(source, kinds, "transcription_excerpt")
    assert excerpt["text"] == shop
    (process,) = blocks(hint, kinds, "inferred_from_extraction_run")
    assert not snak_values(process, kinds, "judgement_note")
    # each process block cites the reviewed application, whose record
    # names the interview's extraction as its producer
    plan = kinds.registry.application_plan(result.plan_id)
    assert len(plan.claims) == 3
    application = kinds.registry.lookup(
        {"kind": "reviewed-claim-application", "plan": result.plan_id}
    )
    for statement in (kind, firm_kind, hint):
        (process,) = blocks(statement, kinds, "inferred_from_extraction_run")
        (run,) = snak_values(process, kinds, "inferred_from_extraction_run")
        assert run["id"] == application.qid
    assert plan.record.kind == "reviewed-claim-application"
    (producer,) = plan.producers
    assert [stage.stage for stage in producer.stages] == ["extraction"]

    # a repeat writes nothing
    before = graph(kinds)
    assert apply_kinds(kinds, *chosen) == result
    assert graph(kinds) == before


def test_a_kind_decided_again_after_preparation_is_not_applied(kinds):
    chosen = (
        selected(kinds, "interview", "leopold"),
        selected(kinds, "interview", "peiltal"),
    )
    decisions = approve(kinds, prepare_kinds(kinds, *chosen))
    prepared = prepare_kinds(kinds, *chosen)
    first = prepared.claims[0]
    record_claim_decisions(
        kinds.store,
        prepared,
        [
            ClaimDecisionInput(
                proposal_id=first.proposal.id,
                expected_digest=first.proposal.digest,
                outcome="approve",
                actor="second curator",
                time=WHEN,
                expected_decision_revision=decisions[0].revision,
            )
        ],
    )
    before = graph(kinds)
    with pytest.raises(ReviewRefused):
        apply_reviewed_claims(
            kinds.store, prepared, kinds.wiki, record_dir=kinds.records
        )
    assert graph(kinds) == before


def test_a_second_source_of_the_kind_adds_its_block_to_the_one_statement(
    kinds,
):
    first = apply_kinds(kinds, selected(kinds, "interview", "leopold"))
    second = apply_kinds(kinds, selected(kinds, "card", "leopold"))
    (statement,) = statements(kinds, "leopold", "instance_of")
    assert (
        first.receipts[0].statement_guid
        == second.receipts[0].statement_guid
        == statement["id"]
    )
    assert statement["rank"] == "normal"
    assert stated_in(statement, kinds) == {
        kinds.source_qids["interview"],
        kinds.source_qids["card"],
    }
    assert len(blocks(statement, kinds, "stated_in")) == 2
    # the card's block gives the page its reading locates the mention on
    (card,) = [
        block
        for block in blocks(statement, kinds, "stated_in")
        if snak_values(block, kinds, "stated_in")[0]["id"]
        == kinds.source_qids["card"]
    ]
    assert snak_values(card, kinds, "page_number") == ["1"]
    assert snak_values(card, kinds, "printed_page_number") == ["12"]
    (excerpt,) = snak_values(card, kinds, "transcription_excerpt")
    assert excerpt["text"] == CARD.splitlines()[1]


def test_a_different_kind_coexists_and_a_curators_kind_keeps_its_rank(
    kinds,
):
    firm = kinds.wiki.wbi.item.get(kinds.bindings["firm"].qid)
    curated = Item(
        prop_nr=kinds.properties["instance_of"],
        value=kinds.items["organization"],
    )
    curated.rank = WikibaseRank.PREFERRED
    firm.claims.add(curated)
    write_existing(firm, summary="fixture curator's kind")
    (before,) = statements(kinds, "firm", "instance_of")
    apply_kinds(
        kinds,
        selected(kinds, "interview", "blue-hat"),
        selected(kinds, "directory", "firm"),
    )
    found = {
        statement["mainsnak"]["datavalue"]["value"]["id"]: statement
        for statement in statements(kinds, "firm", "instance_of")
    }
    organization = found.pop(kinds.items["organization"])
    assert organization["id"] == before["id"]
    assert organization["rank"] == "preferred"
    assert stated_in(organization, kinds) == {kinds.source_qids["directory"]}
    (unclassified,) = found.values()
    assert (
        unclassified["mainsnak"]["datavalue"]["value"]["id"]
        == kinds.items["unclassified_entity"]
    )
    assert unclassified["rank"] == "normal"
    assert stated_in(unclassified, kinds) == {kinds.source_qids["interview"]}


@pytest.mark.parametrize("curated", [HAT_SHOP, "Hat shop"])
def test_a_type_hint_is_matched_in_the_form_it_is_sent(kinds, curated):
    """The Blue Hat's hint, given with a tab and extra spaces, is sent as
    HAT_SHOP: it joins a curator's statement that differs from it only in
    spacing, and stands apart from one that differs in case."""
    firm = kinds.wiki.wbi.item.get(kinds.bindings["firm"].qid)
    firm.claims.add(
        String(prop_nr=kinds.properties["type_hint"], value=curated)
    )
    write_existing(firm, summary="fixture curator's type hint")
    (before,) = statements(kinds, "firm", "type_hint")
    apply_kinds(kinds, selected(kinds, "interview", "blue-hat", "type_hint"))
    found = {
        statement["mainsnak"]["datavalue"]["value"]: statement
        for statement in statements(kinds, "firm", "type_hint")
    }
    hint = found.pop(HAT_SHOP)
    assert stated_in(hint, kinds) == {kinds.source_qids["interview"]}
    if curated == HAT_SHOP:
        assert hint["id"] == before["id"]
        assert not found
    else:
        assert list(found.values()) == [before]


def kind_refusals(prepared):
    return {
        (r.artifact_sha1, r.local_id, r.part): (r.code, r.category)
        for r in prepared.refusals
    }


def test_whole_source_preparation_proposes_kinds_and_lists_the_rest(kinds):
    sha1 = kinds.sha1s["interview"]
    plain = prepare_source_claims(
        kinds.store, kinds.request, kinds.registry, sources=(sha1,)
    )
    assert plain.claims == () and plain.refusals == ()
    prepared = prepare_source_claims(
        kinds.store, kinds.request, kinds.registry, sources=(sha1,), kinds=True
    )
    assert [
        (c.selection.local_id, c.selection.part) for c in prepared.claims
    ] == [
        ("leopold", "kind"),
        ("peiltal", "kind"),
        ("blue-hat", "kind"),
        ("blue-hat", "type_hint"),
    ]
    assert prepared.selections == tuple(c.selection for c in prepared.claims)
    # no type hint is no refusal
    assert kind_refusals(prepared) == {
        (sha1, "nana", "kind"): ("no_assignment", "assignments"),
        (sha1, "gus", "kind"): ("mention_not_located", "roles"),
    }
    assert all(r.message for r in prepared.refusals)
    stored = stored_claim_proposals(kinds)
    assert stored == len(prepared.claims)
    again = prepare_kinds(kinds, prepared.claims[2].selection)
    assert again.claims[0].proposal == prepared.claims[2].proposal
    for local_id, code in (
        ("nana", "no_assignment"),
        ("gus", "mention_not_located"),
    ):
        with pytest.raises(ClaimRefused) as refused:
            prepare_kinds(kinds, selected(kinds, "interview", local_id))
        assert refused.value.code == code
    with pytest.raises(ReviewRefused) as absent:
        prepare_kinds(kinds, selected(kinds, "interview", "gus", "type_hint"))
    assert type(absent.value) is ReviewRefused
    assert stored_claim_proposals(kinds) == stored


@pytest.mark.parametrize(
    "kinds", [(" ".join([HAT_SHOP] * 60), WikiWithoutPlaces)], indirect=True
)
def test_a_kind_the_vocabulary_lacks_and_an_unkept_hint_are_refused(kinds):
    sha1 = kinds.sha1s["interview"]
    prepared = prepare_source_claims(
        kinds.store, kinds.request, kinds.registry, sources=(sha1,), kinds=True
    )
    refusals = kind_refusals(prepared)
    assert refusals[sha1, "peiltal", "kind"] == (
        "kind_not_in_vocabulary",
        "admission",
    )
    assert refusals[sha1, "blue-hat", "type_hint"] == (
        "type_hint_not_kept",
        "admission",
    )
    # nothing stands in for the kind the vocabulary lacks
    assert [
        (c.selection.local_id, c.selection.part) for c in prepared.claims
    ] == [("leopold", "kind"), ("blue-hat", "kind")]
    for local_id, part, code in (
        ("peiltal", "kind", "kind_not_in_vocabulary"),
        ("blue-hat", "type_hint", "type_hint_not_kept"),
    ):
        with pytest.raises(ClaimRefused) as refused:
            prepare_kinds(kinds, selected(kinds, "interview", local_id, part))
        assert refused.value.code == code


def test_a_source_without_a_reading_refuses_its_mentions_kinds(kinds):
    card = kinds.sha1s["card"]
    request = replace(
        kinds.request,
        sources=tuple(
            replace(source, reading=None)
            if source.artifact_sha1 == card
            else source
            for source in kinds.request.sources
        ),
    )
    prepared = prepare_source_claims(
        kinds.store, request, kinds.registry, sources=(card,), kinds=True
    )
    assert prepared.claims == ()
    assert kind_refusals(prepared) == {
        (card, "leopold", "kind"): ("no_reading", "support"),
    }


def test_kinds_beside_claims_leave_the_claims_proposals_as_they_were(
    case, tmp_path
):
    request = three_claims(case)
    sha1 = request.sources[0].artifact_sha1
    plain = whole(case, request)
    decisions = approve(case, plain)
    both = whole(case, request, kinds=True)
    claims = [
        c for c in both.claims if isinstance(c.selection, ClaimSelection)
    ]
    assert [c.proposal for c in claims] == [c.proposal for c in plain.claims]
    assert [c.decision for c in claims] == list(decisions)
    assert [r for r in both.refusals if isinstance(r, ClaimRefusal)] == list(
        plain.refusals
    )
    assert {
        (r.local_id, r.code)
        for r in both.refusals
        if not isinstance(r, ClaimRefusal)
    } == {("agnes", "no_assignment")}
    # a claim and a kind in one explicit call, applied together
    kind = KindSelection(artifact_sha1=sha1, local_id="leopold", part="kind")
    mixed = prepare(case, request, (case.selection, kind))
    assert mixed.claims[0].proposal == plain.claims[0].proposal
    assert mixed.claims[0].decision == decisions[0]
    approve(case, mixed)
    result = apply_reviewed_claims(
        case.store,
        prepare(case, request, (case.selection, kind)),
        case.wiki,
        record_dir=tmp_path / "records",
    )
    assert len(result.receipts) == 2
    assert {receipt.qid for receipt in result.receipts} == {
        case.bindings["leopold"].qid
    }
