"""Live pipeline flow: registration, and a second source agreeing with the
first, whose reference joins the one statement. Every claim cites its
artifact by the SHA-1 of the artifact's media (#102), which the writer
resolves to the registered item.

Every label, title and image carries the session's marker
(conftest.fixture_mark), so each session meets the fixture as a first
write: what an earlier session wrote, a live mutant's run included, never
stands on its items. Within the session a re-run finds its own items
again."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.fixtures.identity import corpus, write_mapped
from yizkr.claims import ArtifactRef, ClaimBatch
from yizkr.pipeline import registrar, writer
from yizkr.pipeline.registrar import register_artifact
from yizkr.pipeline.writer import BatchWriter

from .conftest import fictional_png, fixture_mark, register_fictional

pytestmark = pytest.mark.live

# what the fixture is; a change to it gives the fixture new items
FIXTURE = "#102: a certificate and its test person, and agreeing births"
MARK = fixture_mark(FIXTURE, writer, registrar)
ARTIFACT_TITLE = f"Integration-test certificate {MARK}"
PERSON_LABEL = f"Integration Test Person {MARK}"
# the certificate's media: bytes of the session's own
CERTIFICATE_BYTES = fictional_png(f"yizkr live test: certificate {MARK}")


def tiny_png(tmp_path):
    path = tmp_path / f"integration-test-certificate-{MARK}.png"
    path.write_bytes(CERTIFICATE_BYTES)
    return path


# the certificate the `artifact` fixture registers, by the SHA-1 of its
# media: the key its claims cite
CERTIFICATE = ArtifactRef.from_bytes(CERTIFICATE_BYTES)


def birth_batch(artifact: ArtifactRef, year: int) -> ClaimBatch:
    return ClaimBatch.model_validate(
        {
            "extraction_run": {
                "model_identifier": "integration-test",
                "pipeline_version": "0.0.0",
                "started_at": datetime.now(UTC).isoformat(),
            },
            "claims": [
                {
                    "subject": {
                        "kind": "local",
                        "local_id": "person-1",
                        "label": PERSON_LABEL,
                        "instance_of": "human",
                    },
                    "property": "date_of_birth",
                    "value": {"type": "time", "year": year},
                    "source": {
                        "artifact": artifact.model_dump(mode="json"),
                        "page_number": "1",
                        "transcription_excerpt": {
                            "text": f"born {year}",
                            "language": "en",
                        },
                    },
                }
            ],
        }
    )


@pytest.fixture(scope="module")
def artifact(client, tmp_path_factory):
    media = tiny_png(tmp_path_factory.mktemp("media"))
    return register_artifact(
        client,
        media_path=media,
        artifact_type="certificate",
        title=ARTIFACT_TITLE,
        description="written by tests/integration; safe to delete",
        pages=1,
    )


def test_register_creates_artifact_fragment_and_media(client, artifact):
    assert artifact.artifact_qid.startswith("Q")
    assert artifact.fragment_qids[1].startswith("Q")
    assert artifact.file_page.startswith("File:")


def stated_in_values(
    client, person_qid: str, year_time: str
) -> tuple[int, set[str]]:
    """(statement count for the year, set of stated-in artifact QIDs)."""
    properties, _ = client.vocabulary()
    data = client.api_get(
        {
            "action": "wbgetclaims",
            "entity": person_qid,
            "property": properties["date_of_birth"],
        }
    )
    matching = [
        claim
        for claims in data["claims"].values()
        for claim in claims
        if claim["mainsnak"]["datavalue"]["value"]["time"] == year_time
    ]
    sources = {
        snak["datavalue"]["value"]["id"]
        for claim in matching
        for ref in claim.get("references", [])
        for snak in ref["snaks"].get(properties["stated_in"], [])
    }
    return len(matching), sources


def test_agreeing_second_source_appends_reference(client, artifact):
    """A second source asserting the SAME value must not vanish: the
    existing statement gains that source's reference block (R2 — who
    asserts a fact is knowledge), and stays one statement."""
    second = register_fictional(
        client, f"{ARTIFACT_TITLE} (second source)", "certificate"
    )
    # the identity map of the two sources, in which their person is one
    # entity (#109)
    identity = corpus(
        birth_batch(CERTIFICATE, 1901),
        birth_batch(second.ref, 1901),
        entities=(PERSON_LABEL,),
    )
    # the first source's statement, written here
    write_mapped(
        BatchWriter(client), birth_batch(CERTIFICATE, 1901), identity=identity
    )
    writer = BatchWriter(client)
    result = write_mapped(
        writer, birth_batch(second.ref, 1901), identity=identity
    )
    assert result.written == 0
    # the session's first write of the second source appends its reference
    assert (result.referenced, result.skipped) == (1, 0)
    person_qid = result.created_items["person-1"]

    count, sources = stated_in_values(
        client, person_qid, "+1901-00-00T00:00:00Z"
    )
    assert count == 1  # still one statement, not a duplicate
    assert sources == {artifact.artifact_qid, second.qid}

    # re-running the same batch is a no-op (reference already present)
    rerun = write_mapped(
        BatchWriter(client), birth_batch(second.ref, 1901), identity=identity
    )
    assert rerun.written == 0
    assert rerun.referenced == 0
    assert rerun.skipped == 1
