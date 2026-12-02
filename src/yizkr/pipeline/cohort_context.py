"""Current graph advice plus separately recorded creation interpretations.

Approved creation context is operational evidence, not a historical graph
fact. It participates only in deterministic candidate blocking; it is never
inserted into the graph roster or passed to an adjudication prompt.

A creation choice of the same request, before its mention's assignment is
accepted, is a sibling rather than a candidate: the mentions that block
against its reviewed entity list it, whether it is proposed, authorized or
created. Its item, once a curator types it, is a candidate of each
``assign`` choice whose mention blocks against it, and of no sibling's
creation choice. ``OperationSiblings`` checks, inside an application, each
remaining creation against the siblings the operation has already made.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from yizkr.claims import EntityRecord
from yizkr.core.identity_assignments import record_digest
from yizkr.core.instance import watermark
from yizkr.core.review_records import MentionRevision
from yizkr.core.reviewed_creation import ReviewedCreationAuthorization
from yizkr.core.write_recovery import AmbiguousCreation, EntityBinding
from yizkr.pipeline.cohort_matching import (
    CandidateMatch,
    CohortMatchResult,
    MentionMatch,
    match_cohort,
)
from yizkr.pipeline.graph_projection import (
    GraphProjection,
    capture_graph_projection,
)
from yizkr.pipeline.reconcile import (
    PlaceContainment,
    RosterEntity,
    block_candidates,
)

_DISPLAY = {
    "label",
    "aliases",
    "kind_label",
    "spouses",
    "fathers",
    "mothers",
}
_KIN = (
    "spouse_qids",
    "father_qids",
    "mother_qids",
    "child_qids",
    "sibling_qids",
)


class CohortContextRefused(ValueError):
    """Graph and operational authority do not describe a coherent capture."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreationContext(_Record):
    authorization: ReviewedCreationAuthorization
    binding: EntityBinding | None = None
    ambiguity: str | None = None
    current_terms: tuple[str, ...] = ()


class CohortContext(_Record):
    projection: GraphProjection
    creations: tuple[CreationContext, ...]
    uncovered_qids: tuple[str, ...]

    @property
    def coverage_blockers(self) -> tuple[str, ...]:
        return ("uncovered_kindless_entities",) if self.uncovered_qids else ()

    @property
    def digest(self) -> str:
        return record_digest(self)


class ContextCandidate(_Record):
    qid: str
    binding: EntityBinding | None
    graph: CandidateMatch | None
    creations: tuple[CreationContext, ...]
    current_facts: tuple[dict[str, Any], ...]
    blockers: tuple[str, ...]


class ContextMention(_Record):
    match: MentionMatch
    # every candidate, as an ``assign`` choice of the mention is shown it
    candidates: tuple[ContextCandidate, ...]
    pending: tuple[CreationContext, ...]
    blockers: tuple[str, ...]
    # the creating mentions, other than this one, whose reviewed entity
    # this mention blocks against
    siblings: tuple[str, ...] = ()
    # for a creating mention, the candidates that are sibling creations'
    # items, its own included, which its creation choices are not shown
    withheld: tuple[str, ...] = ()

    def shown(self, operation: str) -> tuple[ContextCandidate, ...]:
        """The candidates a choice of ``operation`` for this mention is
        shown: every one for an ``assign`` choice, and for a creation
        choice all but the withheld sibling items."""
        if operation == "assign":
            return self.candidates
        return tuple(
            candidate
            for candidate in self.candidates
            if candidate.qid not in self.withheld
        )


class CohortCandidates(_Record):
    graph: CohortMatchResult
    mentions: tuple[ContextMention, ...]
    # the mentions whose creation choices are siblings, not candidates
    creating: tuple[str, ...] = ()


def identity_facts(projection: GraphProjection, qid: str) -> tuple[dict, ...]:
    """Current matching facts without mutable display terms or revisions.

    Asserted names remain evidence. Kin display names are excluded together
    with the item's labels; their stable related-entity QIDs remain available.
    """
    facts = []
    for row in projection.roster:
        if row.qid != qid:
            continue
        value = row.model_dump(mode="json", exclude=_DISPLAY)
        if not value["births"]:
            # Keep the durable review basis's empty-evidence encoding.
            # A richer roster schema alone must not invalidate approval or
            # change an interrupted creation's original decision receipt.
            value.pop("births")
            value["birth"] = ""
        for key, field in value.items():
            if key == "births":
                # Structured readings retain attribution and uncertainty;
                # query row order is not a change in the review basis.
                value[key] = [
                    entry
                    for _, entry in sorted(
                        {
                            record_digest(entry): entry for entry in field
                        }.items()
                    )
                ]
            elif isinstance(field, list):
                value[key] = sorted(set(field))
        facts.append(value)
    return tuple(sorted(facts, key=record_digest))


def capture_cohort_context(registry) -> CohortContext:
    """Capture all authorizations, including unindexed and unfinished work."""
    before = registry.reviewed_creation_authorizations()
    projection = capture_graph_projection(registry)
    creations = []
    bindings = {
        qid: registered.binding
        for qid, registered in projection.bindings.items()
    }
    entities = {binding.entity_id: qid for qid, binding in bindings.items()}
    for authorization in before:
        if authorization.generation != projection.generation:
            raise CohortContextRefused(
                "creation belongs to another generation"
            )
        try:
            binding = registry.reviewed_creation_binding(authorization)
        except AmbiguousCreation as exc:
            creations.append(
                CreationContext(
                    authorization=authorization, ambiguity=str(exc)
                )
            )
            continue
        if binding is not None:
            if (
                binding.generation != projection.generation.generation
                or binding.deployment_id != projection.generation.deployment_id
                or binding.qid not in projection.entity_revisions
                or binding.revision > projection.entity_revisions[binding.qid]
                or (
                    binding.qid in bindings
                    and bindings[binding.qid].model_dump()
                    != binding.model_dump()
                )
                or entities.get(binding.entity_id, binding.qid) != binding.qid
            ):
                raise CohortContextRefused(
                    "reviewed creation differs from current graph identity"
                )
            bindings[binding.qid] = binding
            entities[binding.entity_id] = binding.qid
        creations.append(
            CreationContext(
                authorization=authorization,
                binding=binding,
                current_terms=(
                    _current_terms(registry.client, binding.qid)
                    if binding is not None
                    else ()
                ),
            )
        )
    after = registry.reviewed_creation_authorizations()
    if (
        before != after
        or registry.generation != projection.generation
        or watermark(registry.client) != projection.capture.watermark_after
    ):
        raise CohortContextRefused(
            "graph or creation context changed during capture"
        )
    _, vocabulary = registry.client.vocabulary()
    covered = (
        {row.qid for row in projection.roster}
        | set(vocabulary.values())
        | {c.binding.qid for c in creations if c.binding is not None}
    )
    uncovered = tuple(
        sorted(
            qid
            for qid in projection.entity_revisions
            if qid.startswith("Q") and qid not in covered
        )
    )
    return CohortContext(
        projection=projection,
        creations=tuple(creations),
        uncovered_qids=uncovered,
    )


def item_terms(entity: Mapping[str, Any]) -> tuple[str, ...]:
    """The label and alias values an item's JSON holds, in every language:
    what its item adds to a creation's blocking row."""
    return tuple(
        sorted(
            {term["value"] for term in entity.get("labels", {}).values()}
            | {
                term["value"]
                for aliases in entity.get("aliases", {}).values()
                for term in aliases
            }
        )
    )


def _current_terms(client, qid):
    return item_terms(client.wbi.item.get(qid).get_json())


def _kin(projection):
    """Each roster item's related-entity QIDs, by QID and kin key."""
    found: dict[str, dict[str, set[str]]] = {}
    for row in projection.roster:
        entry = found.setdefault(row.qid, {key: set() for key in _KIN})
        for key in _KIN:
            entry[key].update(getattr(row, key))
    return found


def _containment(projection):
    return PlaceContainment(
        {qid: set(parents) for qid, parents in projection.containment.items()}
    )


def _row(entity: EntityRecord, *, qid="", terms=(), kin=None) -> RosterEntity:
    """A creation's blocking row: its reviewed entity's label, aliases and
    kind, with its item's terms and the kin the graph gives its item. An
    empty QID is no entity identifier: a creation without an item is never
    exported as a candidate with a fake QID."""
    kin = kin or {}
    return RosterEntity(
        qid=qid,
        label=entity.label,
        aliases=sorted(set(entity.aliases) | set(terms)),
        kind=entity.kind,
        **{key: sorted(kin.get(key, ())) for key in _KIN},
    )


def _blocking_row(kin, creation):
    qid = creation.binding.qid if creation.binding is not None else ""
    return _row(
        creation.authorization.context,
        qid=qid,
        terms=creation.current_terms,
        kin=kin.get(qid),
    )


def _blocked(sources, rows, containment):
    """What each source mention blocks against, by artifact and local ID:
    the owners of ``rows``, (owner, row) pairs, whose rows block_candidates
    pairs with it, in their given order. One call per source; each match
    is mapped back to its owner by identity, since rows without a QID can
    be equal."""
    found: dict[tuple[str, str], list] = {}
    if not rows:
        return found
    owners = {id(row): owner for owner, row in rows}
    roster = [row for _, row in rows]
    for source in sources:
        matched = block_candidates(
            source.batch.entities,
            roster,
            batch=source.batch,
            containment=containment,
        )
        for local_id, matches in matched.items():
            found[source.artifact_sha1, local_id] = [
                owners[id(row)] for row in matches
            ]
    return found


def matching_candidates(
    context,
    sources,
    prepared_review,
    *,
    previous_qids=None,
    creating: Mapping[str, EntityRecord] | None = None,
) -> CohortCandidates:
    """Union ordinary advice and approved creation context by verified QID.

    This does not authorize an assignment or creation. An unfinished matching
    authorization blocks that mention's creation; unknown untyped items make
    creation coverage incomplete for every mention, conservatively.

    ``creating`` gives, by mention ID, the reviewed entity
    (``reviewed_creation.reviewed_entity``) of each creation choice of the
    request whose mention has no accepted assignment. Such a mention's
    authorization, bound or not, is neither a candidate nor a pending
    creation of any mention. Each mention lists instead, as its siblings,
    the other creating mentions whose reviewed entity, as a row without an
    item, its own entity blocks against: the row an authorization of that
    review gives before its item exists, so the list stays the same as a
    sibling is authorized and created. A sibling's item that the graph's
    roster holds, once a curator types it, is a candidate, bound through
    the creation's recovered binding, of each mention whose entity blocks
    against that row, so every ``assign`` choice's reviewer sees it, that
    of a creating mention included. A creating mention lists such items,
    its own included, as ``withheld``: its creation choices are not shown
    them (``ContextMention.shown``), since ``OperationSiblings`` blocks
    each remaining creation against that row before authorizing it. Once
    a sibling's assignment is accepted, its creation is an ordinary
    candidate.
    """
    creating = dict(creating or {})
    graph = match_cohort(
        context.projection, sources, prepared_review=prepared_review
    )
    containment = _containment(context.projection)
    kin = _kin(context.projection)
    ordinary = tuple(
        creation
        for creation in context.creations
        if creation.authorization.mention.id not in creating
    )
    sibling_items = {
        creation.binding.qid: creation.binding
        for creation in context.creations
        if creation.binding is not None
        and creation.authorization.mention.id in creating
    }
    operational = _blocked(
        sources,
        [(creation, _blocking_row(kin, creation)) for creation in ordinary],
        containment,
    )
    siblings = _blocked(
        sources,
        [(mention, _row(entity)) for mention, entity in creating.items()],
        containment,
    )
    mentions = []
    for match in graph.mentions:
        key = (match.artifact_sha1, match.local_id)
        selected = operational.get(key, ())
        pending = tuple(c for c in selected if c.binding is None)
        by_qid = {candidate.qid: [] for candidate in match.candidates}
        for creation in selected:
            if creation.binding is not None:
                by_qid.setdefault(creation.binding.qid, []).append(creation)
        graph_candidates = {
            candidate.qid: candidate for candidate in match.candidates
        }
        previous = (previous_qids or {}).get(
            (match.artifact_sha1, match.local_id), ()
        )
        for qid in sorted(set(previous)):
            by_qid.setdefault(qid, [])
            for creation in ordinary:
                if (
                    creation.binding is not None
                    and creation.binding.qid == qid
                    and creation not in by_qid[qid]
                ):
                    by_qid[qid].append(creation)
            if qid not in graph_candidates:
                row = next(
                    (
                        row
                        for row in context.projection.roster
                        if row.qid == qid
                    ),
                    None,
                )
                if row is not None:
                    graph_candidates[qid] = CandidateMatch(
                        qid=qid,
                        label=row.label,
                        kind=row.kind,
                        facts=row.facts(),
                        binding=context.projection.bindings.get(qid),
                        entity_revision=context.projection.entity_revisions[
                            qid
                        ],
                    )
        candidates = []
        for qid, creations in sorted(by_qid.items()):
            candidate = graph_candidates.get(qid)
            registered = context.projection.bindings.get(qid)
            binding = (
                registered.binding
                if registered is not None
                else creations[0].binding
                if creations
                else sibling_items.get(qid)
            )
            blockers = set(candidate.blockers if candidate is not None else ())
            if qid not in context.projection.entity_revisions:
                blockers.add("candidate_unavailable")
            if binding is None:
                blockers.add("durable_binding_unavailable")
            else:
                blockers.discard("durable_binding_unavailable")
                for target, reason in (
                    (
                        match.accepted_binding.binding
                        if match.accepted_binding
                        else None,
                        "reassignment_unsupported",
                    ),
                    (match.reviewed_target, "reviewed_target_conflict"),
                    (
                        match.same_component_target.binding
                        if match.same_component_target
                        else None,
                        "same_component_target_conflict",
                    ),
                ):
                    if (
                        target is not None
                        and target.entity_id != binding.entity_id
                    ):
                        blockers.add(reason)
                rejected = prepared_review.projection.rejected_targets.get(
                    match.mention_id, ()
                )
                constraints = context.projection.assignments.constraints
                if any(
                    target.entity_id == binding.entity_id
                    for target in rejected
                ) or any(
                    constraint.kind == "rejected_target"
                    and match.mention_id in constraint.mentions
                    and constraint.entity_id == binding.entity_id
                    for constraint in constraints
                ):
                    blockers.add("retained_negative_decision")
            candidates.append(
                ContextCandidate(
                    qid=qid,
                    binding=binding,
                    graph=candidate,
                    creations=tuple(creations),
                    current_facts=identity_facts(context.projection, qid),
                    blockers=tuple(sorted(blockers)),
                )
            )
        blockers = {*match.issues, *context.coverage_blockers}
        for creation in pending:
            blockers.add(
                "ambiguous_reviewed_creation"
                if creation.ambiguity is not None
                else "pending_reviewed_creation"
            )
        mentions.append(
            ContextMention(
                match=match,
                candidates=tuple(candidates),
                pending=pending,
                blockers=tuple(sorted(blockers)),
                siblings=tuple(
                    sorted(
                        mention
                        for mention in siblings.get(key, ())
                        if mention != match.mention_id
                    )
                ),
                withheld=tuple(sorted(sibling_items.keys() & by_qid.keys()))
                if match.mention_id in creating
                else (),
            )
        )
    return CohortCandidates(
        graph=graph, mentions=tuple(mentions), creating=tuple(sorted(creating))
    )


class OperationSiblings:
    """The sibling creations an application has bound, for its check of
    each remaining creation before that creation is authorized.

    It starts from the sibling creations (``CohortCandidates.creating``)
    bound in the context the operation captured, an earlier attempt's
    included, with the terms their items hold then and the graph's row of
    an item a curator has typed, which preparation shows to no sibling's
    creation choice, and takes each creation the operation makes as it is
    made. Within the operation no other writer changes an item, so a
    creation's terms are those of its initial payload, and its candidacy
    comes from its own authorization rather than from the query service."""

    def __init__(
        self,
        context: CohortContext,
        sources: Iterable,
        creating: Collection[str],
    ) -> None:
        self._kin = _kin(context.projection)
        self._typed: dict[str, list[RosterEntity]] = {}
        for row in context.projection.roster:
            self._typed.setdefault(row.qid, []).append(row)
        self._containment = _containment(context.projection)
        self._sources = {source.artifact_sha1: source for source in sources}
        self._creating = frozenset(creating)
        self._rows: dict[str, tuple[RosterEntity, ...]] = {}
        for creation in context.creations:
            if creation.binding is not None:
                self.add(creation)

    def add(self, creation: CreationContext) -> None:
        """Hold a bound creation's actual rows, if it is a sibling: its
        reviewed entity with its item's QID and terms and the graph's kin
        of that item, and the graph's own row of that item, if it has one.
        A creation already held keeps its first rows."""
        mention = creation.authorization.mention.id
        if (
            creation.binding is None
            or mention not in self._creating
            or mention in self._rows
        ):
            return
        qid = creation.binding.qid
        self._rows[mention] = (
            _blocking_row(self._kin, creation),
            *self._typed.get(qid, ()),
        )

    def blocked(self, mention: MentionRevision) -> tuple[str, ...]:
        """The held siblings, other than the mention's own creation, any of
        whose actual rows the mention blocks against, by mention ID."""
        observation = mention.observation
        source = self._sources[observation.artifact]
        entities = [
            entity
            for entity in source.batch.entities
            if entity.id == observation.local_id
        ]
        others = [
            (sibling, row)
            for sibling, rows in self._rows.items()
            if sibling != mention.id
            for row in rows
        ]
        if not entities or not others:
            return ()
        matched = block_candidates(
            entities,
            [row for _, row in others],
            batch=source.batch,
            containment=self._containment,
        ).get(observation.local_id, ())
        owners = {id(row): sibling for sibling, row in others}
        return tuple(sorted({owners[id(row)] for row in matched}))
