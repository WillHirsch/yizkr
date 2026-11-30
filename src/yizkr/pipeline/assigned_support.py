"""Serialize a reviewed claim as the exact graph support it would assert.

`prepare_support` builds a `SupportPayload` through the batch writer's
serializers, without graph access or entity side effects. The payload is
inspected and applied by `yizkr.core.exact_support`, under the caller's
durable application intent. `resolve_artifacts` resolves current source
hashes to their items.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from yizkr.claims import ArtifactRef, Claim, LocalRef, QidRef, VocabRef
from yizkr.core.exact_support import (
    QID_PATTERN,
    REFERENCE_PROPERTIES,
    SupportPayload,
    SupportRefused,
)
from yizkr.pipeline.writer import BatchWriter, WriteResult


def resolve_artifacts(client, sha1s: Iterable[str]) -> dict[str, str]:
    """Resolve unique current source hashes, refusing retired-only matches."""
    from yizkr.pipeline.source_bindings import unique_source_qids

    wanted = {ArtifactRef(sha1=sha1).sha1 for sha1 in sha1s}
    properties, _ = client.vocabulary()
    try:
        return unique_source_qids(client, properties["media_sha1"], wanted)
    except ValueError as exc:
        raise SupportRefused(str(exc)) from exc


def _qid(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(QID_PATTERN, value) is None:
        raise SupportRefused("support resolution requires a concrete item")
    return value


def prepare_support(
    writer: BatchWriter,
    claim: Claim,
    *,
    local_qids: Mapping[str, str],
    artifact_qids: Mapping[str, str],
    run_qid: str | None = None,
) -> SupportPayload:
    """Serialize one claim without graph access or entity side effects.

    Local references remain in the caller's approved application with their
    role-specific assignment evidence. This representation is only the exact
    graph value and source blocks to inspect/apply under that authority.
    """
    claim = Claim.model_validate(claim.model_dump(mode="json"))

    def resolve(ref):
        try:
            if isinstance(ref, LocalRef):
                return _qid(local_qids[ref.local_id])
            if isinstance(ref, ArtifactRef):
                return _qid(artifact_qids[ref.sha1])
            if isinstance(ref, QidRef):
                return _qid(ref.qid)
            if isinstance(ref, VocabRef):
                return _qid(writer.items[ref.key])
        except KeyError as exc:
            raise SupportRefused(
                "support contains an unresolved reference"
            ) from exc
        raise SupportRefused("support contains an unsupported reference")

    subject = resolve(claim.subject)
    artifact = resolve(claim.source.artifact)
    if run_qid is not None:
        _qid(run_qid)
    result = WriteResult(run_qid=run_qid or "")
    statement = writer._to_wbi_claim(
        claim.property, claim.value, result, None, resolve=resolve
    )
    for qualifier in claim.qualifiers:
        statement.qualifiers.add(
            writer._to_wbi_claim(
                qualifier.property,
                qualifier.value,
                result,
                None,
                resolve=resolve,
            )
        )
    references = writer._references(
        artifact,
        None if claim.curated else run_qid,
        claim=claim,
        note=claim.note,
    )
    blocks = list(references.references)
    primary = blocks.pop(0).get_json()
    process = (
        blocks.pop(0).get_json()
        if run_qid is not None and not claim.curated
        else None
    )
    circumstance = (
        blocks.pop(0).get_json()
        if claim.circumstance_source is not None
        else None
    )
    raw = statement.get_json()
    serialized = {
        key: raw[key]
        for key in ("mainsnak", "type", "qualifiers")
        if key in raw
    }
    keys = {
        *REFERENCE_PROPERTIES,
        claim.property,
        *(q.property for q in claim.qualifiers),
    }
    # Locator properties can appear in source blocks without being claim keys.
    used = {
        pid
        for block in (primary, circumstance, process)
        if block
        for pid in block["snaks"]
    }
    keys.update(key for key, pid in writer.properties.items() if pid in used)
    return SupportPayload(
        qid=subject,
        statement=serialized,
        primary=primary,
        circumstance=circumstance,
        process=process,
        properties={key: writer.properties.get(key) for key in sorted(keys)},
    )
