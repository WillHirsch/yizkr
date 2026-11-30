"""Semantic carry-forward through the production identity-review operations."""

import csv
import io
from dataclasses import replace

import pytest

from yizkr.claims import ArtifactRef, ClaimBatch
from yizkr.pipeline.identity_review import ReviewRefused, ReviewStore
from yizkr.pipeline.review_stages import (
    MentionKey,
    ReviewedRemap,
    ReviewProposal,
    ReviewRequest,
    ReviewSource,
    export_review,
    prepare_review,
    record_review,
)
from yizkr.pipeline.source_context import SourceContext
from yizkr.pipeline.transcribe import Transcription


def request(document=b"fictional family names"):
    artifact = ArtifactRef.from_bytes(document)
    batch = ClaimBatch.model_validate(
        {
            "extraction_run": {
                "model_identifier": "fictional",
                "pipeline_version": "test",
                "started_at": "2026-01-01T12:00:00Z",
            },
            "entities": [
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
                    "mention_lines": [2],
                },
            ],
        }
    )
    reading = Transcription(
        artifact=artifact,
        text="Leopold Löbig.\nKlara Löbig.",
        language="de",
        engine="fixture",
    )
    return ReviewRequest(
        sources=(ReviewSource(artifact.sha1, batch, reading),),
        proposals=tuple(
            ReviewProposal(
                operation="new_entity",
                mentions=(
                    MentionKey(artifact_sha1=artifact.sha1, local_id=key),
                ),
            )
            for key in ("leopold", "klara")
        ),
    )


def approve_sheet(store, prepared):
    reader = csv.DictReader(io.StringIO(export_review(store, prepared)))
    rows = list(reader)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, reader.fieldnames)
    writer.writeheader()
    writer.writerows(dict(row, decision="approve") for row in rows)
    record_review(store, output.getvalue(), actor="curator")


def test_locator_shift_preserves_then_corrected_reading_requeues_only_affected(
    tmp_path,
):
    original = request()
    with ReviewStore(tmp_path / "reviews.sqlite") as store:
        first = prepare_review(store, original)
        approve_sheet(store, first)
        source = original.sources[0]
        shifted = source.batch.model_copy(deep=True)
        for entity in shifted.entities:
            entity.mention_lines = [entity.mention_lines[0] + 1]
        shifted_reading = source.reading.model_copy(
            update={"text": "\n" + source.reading.text}
        )
        current = replace(
            original,
            sources=(
                ReviewSource(source.artifact_sha1, shifted, shifted_reading),
            ),
        )
        retained = prepare_review(store, current)
        assert set(retained.projection.new_entities) == {
            mention.id for mention in first.mentions.values()
        }
        leopold = retained.mentions[source.artifact_sha1, "leopold"]
        corrected = shifted_reading.model_copy(
            update={
                "text": "\nLeopold Löbig, son of Felix Löbig.\nKlara Löbig."
            }
        )
        changed = replace(
            current,
            sources=(ReviewSource(source.artifact_sha1, shifted, corrected),),
            remaps=(
                ReviewedRemap(
                    mention=MentionKey(
                        artifact_sha1=source.artifact_sha1, local_id="leopold"
                    ),
                    prior_id=leopold.id,
                    prior_revision=leopold.revision,
                    actor="curator",
                    reason="Corrected the same located occurrence",
                    time="2026-01-02T12:00:00Z",
                ),
            ),
        )
        projected = prepare_review(store, changed)
        assert (
            projected.mentions[source.artifact_sha1, "leopold"].id
            == leopold.id
        )
        assert projected.projection.new_entities == (
            first.mentions[source.artifact_sha1, "klara"].id,
        )
        assert sorted(
            app.status for app in projected.projection.applications
        ) == [
            "applied",
            "needs_review",
        ]


def test_source_keys_normalize_and_duplicate_remaps_refuse_before_changes(
    tmp_path,
):
    original = request()
    source = original.sources[0]
    uppercase = ReviewSource(
        source.artifact_sha1.upper(), source.batch, source.reading
    )
    assert uppercase.artifact_sha1 == source.artifact_sha1
    with ReviewStore(tmp_path / "reviews.sqlite") as store:
        prepared = prepare_review(
            store, replace(original, sources=(uppercase,))
        )
        mention = prepared.mentions[source.artifact_sha1, "leopold"]
        remap = ReviewedRemap(
            mention=MentionKey(
                artifact_sha1=source.artifact_sha1, local_id="leopold"
            ),
            prior_id=mention.id,
            prior_revision=mention.revision,
            actor="curator",
            reason="Reviewed occurrence",
            time="2026-01-02T12:00:00Z",
        )
        other = remap.model_copy(
            update={
                "mention": MentionKey(
                    artifact_sha1=source.artifact_sha1,
                    local_id="klara",
                )
            }
        )
        with pytest.raises(ReviewRefused, match="prior occurrence"):
            prepare_review(store, replace(original, remaps=(remap, other)))


def test_approval_cannot_bypass_missing_container_attribution(tmp_path):
    original = request()
    source = original.sources[0]
    unsupported = source.reading.model_copy(
        update={
            "source_context": SourceContext(container=source.reading.artifact)
        }
    )
    current = replace(
        original,
        sources=(
            ReviewSource(source.artifact_sha1, source.batch, unsupported),
        ),
    )
    with ReviewStore(tmp_path / "reviews.sqlite") as store:
        prepared = prepare_review(store, current)
        approve_sheet(store, prepared)
        projection = prepare_review(store, current).projection
        assert projection.new_entities == ()
        assert all(app.status == "blocked" for app in projection.applications)
        assert all(
            "source evidence: ambiguous or missing source scope" in app.reasons
            for app in projection.applications
        )


class ProposalReads(ReviewStore):
    """A review store that counts the proposal records it reads."""

    reads = 0

    def list_proposals(self, *args, **kwargs):
        found = super().list_proposals(*args, **kwargs)
        self.reads += len(found)
        return found

    def get_proposal(self, *args, **kwargs):
        self.reads += 1
        return super().get_proposal(*args, **kwargs)


def test_unrelated_proposals_change_neither_the_review_nor_its_reads(
    tmp_path,
):
    current = request()
    with ProposalReads(tmp_path / "reviews.sqlite") as store:
        approve_sheet(store, prepare_review(store, current))

        def prepared():
            store.reads = 0
            review = prepare_review(store, current)
            with store.pin_projection(
                review.projection, list(review.mentions.values())
            ):
                pass
            return review, store.reads

        before, reads = prepared()
        assert reads
        registers = 0
        # One other register's proposals, then ten times as many.
        for count in (1, 10):
            while registers < count:
                other = request(b"fictional register %d" % registers)
                approve_sheet(store, prepare_review(store, other))
                registers += 1
            assert len(store.list_proposals()) == 2 + 2 * count
            assert prepared() == (before, reads)


def different(review):
    """`review` proposing only that its two people are different."""
    keys = tuple(
        MentionKey(artifact_sha1=review.sources[0].artifact_sha1, local_id=key)
        for key in ("leopold", "klara")
    )
    return replace(
        review,
        proposals=(ReviewProposal(operation="different", mentions=keys),),
    )


def test_a_retained_negative_is_prepared_when_a_request_omits_it(tmp_path):
    original = request()
    with ReviewStore(tmp_path / "reviews.sqlite") as store:
        first = prepare_review(store, different(original))
        approve_sheet(store, first)
        other = different(request(b"fictional unrelated register"))
        approve_sheet(store, prepare_review(store, other))
        (negative,) = first.proposals
        omitted = prepare_review(store, replace(original, proposals=()))
        assert omitted.proposals == (negative,)
        assert omitted.projection.different == (negative.mentions,)
        assert [app.status for app in omitted.projection.applications] == [
            "applied"
        ]


def test_an_omitted_negative_with_changed_material_is_reproposed(tmp_path):
    original = request()
    source = original.sources[0]
    with ReviewStore(tmp_path / "reviews.sqlite") as store:
        first = prepare_review(store, different(original))
        approve_sheet(store, first)
        (negative,) = first.proposals
        leopold = first.mentions[source.artifact_sha1, "leopold"]
        corrected = source.reading.model_copy(
            update={"text": "Leopold Löbig, son of Felix Löbig.\nKlara Löbig."}
        )
        changed = replace(
            original,
            sources=(
                ReviewSource(source.artifact_sha1, source.batch, corrected),
            ),
            proposals=(),
            remaps=(
                ReviewedRemap(
                    mention=MentionKey(
                        artifact_sha1=source.artifact_sha1, local_id="leopold"
                    ),
                    prior_id=leopold.id,
                    prior_revision=leopold.revision,
                    actor="curator",
                    reason="Corrected the same located occurrence",
                    time="2026-01-02T12:00:00Z",
                ),
            ),
        )
        omitted = prepare_review(store, changed)
        (current,) = omitted.proposals
        assert (current.id, current.mentions, current.revision) == (
            negative.id,
            negative.mentions,
            negative.revision + 1,
        )
        assert [
            (app.proposal_revision, app.status)
            for app in omitted.projection.applications
        ] == [(current.revision, "needs_review")]
        approve_sheet(store, omitted)
        again = prepare_review(store, replace(changed, remaps=()))
        assert again.proposals == (current,)
        assert again.projection.different == (negative.mentions,)
