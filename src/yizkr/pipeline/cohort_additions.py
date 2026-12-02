"""Review and apply bounded later-cohort identities under server exclusion.

A saved graph or matching product is advice. Application reacquires current
source correspondence and candidate evidence while the server excludes other
writers. Historical claims retain their separate review and support receipts.

A choice may come from an identity map (``cluster_proposals``): its
``proposal_origin`` then names ``MAP_PROPOSAL`` and records the map's method
and cluster for the mention, and its candidates say whether an assigned
mention among the clustered sources represents their entity.

One application applies every approved creation in its scope. Each
choice's basis shows, as siblings, the request's other creations that the
blocker offers for its mention, so creations proposed together are
reviewed with each other, and a creation that blocks against one the
operation has made without its basis showing it is deferred.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from yizkr.core.mutation_guard import protected_mutation
from yizkr.core.reviewed_creation import (
    creation_review_evidence,
    reviewed_entity,
)
from yizkr.core.write_recovery import CreationRegistry
from yizkr.pipeline.assignment_aliases import AssignmentPublication
from yizkr.pipeline.assignment_stages import (
    AssignmentAcceptance,
    accept_reviewed_assignments,
    assignment_review_scope,
)
from yizkr.pipeline.clustering import (
    ADJUDICATED,
    AMBIGUOUS,
    CONFIDENT,
    CONFIDENT_COMPONENT,
    CONFLICTING,
    SINGLETON,
    UNCLUSTERED,
)
from yizkr.pipeline.cohort_context import (
    CohortCandidates,
    CohortContext,
    CreationContext,
    OperationSiblings,
    capture_cohort_context,
    item_terms,
    matching_candidates,
)
from yizkr.pipeline.identity_review import ReviewRefused, ReviewStore
from yizkr.pipeline.review_mentions import canonical_basis
from yizkr.pipeline.review_stages import (
    MentionKey,
    PreparedReview,
    ReviewProposal,
    ReviewRequest,
    prepare_review,
)
from yizkr.pipeline.source_bindings import unique_source_qids

_EVIDENCE = "cohort_candidates"
_METHODS = {"assign": "reviewed_assignment", "new_entity": "reviewed_creation"}
# the cohort evidence's list of a choice's sibling creations, present only
# when it has one: each the creating mention and the label, aliases and
# kind of the entity its review shows
SIBLINGS = "sibling_creations"
# why an application defers a creation: its mention blocks against a
# sibling the operation has made that its reviewed basis does not show
UNREVIEWED_SIBLING = "unreviewed_sibling_creation"
# the operation a choice derived from an identity map names in its origin
MAP_PROPOSAL = "identity-map-proposal"
# the methods an identity map gives a mention (clustering), which a derived
# choice's origin records
MAP_METHODS = frozenset(
    {
        CONFIDENT,
        CONFIDENT_COMPONENT,
        ADJUDICATED,
        AMBIGUOUS,
        CONFLICTING,
        SINGLETON,
        UNCLUSTERED,
    }
)
# whether an assigned mention among the clustered sources represents a
# derived choice's candidate; null where the candidate was not compared
# with the map
REPRESENTED = "represented_in_map"


def map_origin(origin: dict[str, Any]) -> dict[str, Any] | None:
    """The identity-map origin a choice was derived from, if any: the
    origin its caller gave, which preparation keeps as ``proposal_origin``."""
    proposal = origin.get("proposal_origin", origin)
    if isinstance(proposal, dict) and proposal.get("operation") == (
        MAP_PROPOSAL
    ):
        return proposal
    return None


@dataclass(frozen=True)
class PreparedCohort:
    request: ReviewRequest
    review: PreparedReview
    context: CohortContext
    candidates: CohortCandidates


@dataclass(frozen=True)
class DeferredCreation:
    """An approved creation an application did not make: its mention, why
    (``UNREVIEWED_SIBLING``), and the sibling creations, by mention, that
    its mention blocks against and its reviewed basis does not show."""

    mention: str
    reason: str
    siblings: tuple[str, ...]


@dataclass(frozen=True)
class CohortApplication:
    acceptance: AssignmentAcceptance
    publications: tuple[AssignmentPublication, ...]
    request: ReviewRequest
    protection: dict
    # approved creations left unmade, whose mentions acceptance also
    # returns as awaiting creation
    deferred: tuple[DeferredCreation, ...] = ()


def _scope(proposal, mentions):
    return (
        proposal.operation,
        tuple(sorted(mentions)),
        proposal.target.entity_id if proposal.target else None,
        # The review store separately includes before in its scope key.
        json.dumps(proposal.before, sort_keys=True),
    )


def _creation_payload(client, label, mention_id):
    item = client.wbi.item.new()
    item.labels.set("en", label)
    item.descriptions.set("en", f"Reviewed source identity {mention_id}")
    return item.get_json()


def _reviewed_entities(observed, sources, choices, accepted):
    """The entity a creation review shows (``reviewed_entity``), from the
    current products, for the mention of each creation choice whose
    mention has no accepted assignment, by mention ID. A mention with no
    entity record, which no creation can take, has none."""
    stable: dict[str, dict[str, str]] = {}
    for (artifact, local), mention in observed.mentions.items():
        stable.setdefault(artifact, {})[local] = mention.id
    found = {}
    for proposal in choices:
        if proposal.operation != "new_entity":
            continue
        mention = observed.mentions[proposal.mentions[0].key]
        if mention.id in accepted or mention.id in found:
            continue
        artifact, local = mention.key
        interpretation = canonical_basis(
            sources[artifact].batch, local, stable[artifact]
        )
        if interpretation["interpretation"] is not None:
            found[mention.id] = reviewed_entity(
                interpretation, local, observed.labels[mention.id]
            )
    return found


def _sibling(mention, entity):
    return {
        "mention": mention,
        "label": entity.label,
        "aliases": sorted(set(entity.aliases)),
        "kind": entity.kind,
    }


def _candidate_basis(context, match, creating, operation, represented=None):
    """The cohort evidence of a choice of ``operation`` for a mention. The
    candidates leave out the request's unaccepted creations, the choice's
    own among them: an interrupted retry expects the exact creation's own
    result, whose source interpretation and original payload are reviewed
    separately, and each other one the blocker offers is listed as a
    sibling, by its mention and reviewed entity. A creating mention's
    creation choice is not shown a sibling's item even once a curator
    types it; an ``assign`` choice is shown every candidate
    (``ContextMention.shown``)."""
    candidates = []
    for candidate in match.shown(operation):
        entry = {
            "qid": candidate.qid,
            "binding": (
                candidate.binding.model_dump(mode="json")
                if candidate.binding
                else None
            ),
            "facts": list(candidate.current_facts),
            "creation_contexts": sorted(
                c.authorization.digest for c in candidate.creations
            ),
        }
        if represented is not None:
            entry[REPRESENTED] = represented(candidate)
        candidates.append(entry)
    basis = {
        "format": 1,
        "generation": context.projection.generation.model_dump(mode="json"),
        "candidates": candidates,
        "pending_creations": sorted(
            c.authorization.digest for c in match.pending
        ),
        "uncovered_qids": list(context.uncovered_qids),
    }
    # Absent when empty, so a basis without siblings keeps its encoding
    # and its decision.
    if match.siblings:
        basis[SIBLINGS] = [
            _sibling(mention, creating[mention]) for mention in match.siblings
        ]
    return basis


def _marks(origin, prior, represented):
    """How the candidates of a choice derived from an identity map are
    marked (REPRESENTED): against ``represented`` when given, or else as
    the stored basis marks the same candidate. None for any other choice,
    whose candidates carry no mark."""
    if map_origin(origin) is None:
        return None
    if represented is not None:
        return lambda candidate: (
            candidate.binding is not None
            and candidate.binding.entity_id in represented
        )
    stored = {
        (entry["qid"], (entry["binding"] or {}).get("entity_id")): entry.get(
            REPRESENTED
        )
        for entry in (
            prior.basis.get("evidence", {})
            .get(_EVIDENCE, {})
            .get("candidates", ())
            if prior is not None
            else ()
        )
    }
    return lambda candidate: stored.get(
        (
            candidate.qid,
            candidate.binding.entity_id if candidate.binding else None,
        )
    )


def prepare_cohort_additions(
    store: ReviewStore,
    request: ReviewRequest,
    registry: CreationRegistry,
    *,
    represented: Collection[str] | None = None,
) -> PreparedCohort:
    """Refresh explicit choices with current, scoped graph decision material.

    ``assign`` and ``new_entity`` are explicit choices, never inferred from
    an empty matcher result: a caller or an identity map supplies them.
    Existing same/different review context is preserved. Display renames,
    unrelated graph edits and previously accepted identities do not revoke
    unchanged source decisions. This read-only graph capture is repeated
    inside the enforced application boundary.

    The request's ``new_entity`` choices, stored or supplied and whatever
    their decisions, whose mentions have no accepted assignment, are
    creating. Each ``assign`` or ``new_entity`` choice's basis lists, under
    ``SIBLINGS``, the other creating mentions whose reviewed entity the
    blocker offers for its mention, and leaves every creating mention's
    authorization, its own included, out of its candidates and pending
    creations. A creating mention's item is no candidate of any creating
    mention's ``new_entity`` choice, even once a curator types the item;
    every ``assign`` choice whose mention blocks against the typed item's
    row, one whose mention also holds a ``new_entity`` choice included,
    has it as a candidate, bound through the creation's recovered binding.
    A sibling is named by mention, never by proposal or authorization, and
    shown by the label, aliases and kind its review shows, so its entry
    does not change while it is proposed, approved, authorized or created,
    and a change in that entity returns to review only the choices that
    list it. Once a sibling's assignment is accepted, its creation is an
    ordinary candidate, and a choice still unassigned that listed it needs
    review again.

    ``represented`` names the entities that an assigned mention among the
    clustered sources represents. Given, each candidate of a choice derived
    from an identity map (``map_origin``) is marked with whether its entity
    is among them. Without it, such a candidate keeps the mark its choice's
    stored basis gives it, so a repeated preparation, including the one
    inside application, leaves an unchanged basis unchanged; a candidate
    the stored basis lacks is marked null. Other choices are not marked. A
    stored choice that the request supplies by the other route keeps its
    stored origin and so its marks: an explicit choice an identity map
    also gives is kept as stored, with the evidence its caller gave, and a
    derived choice supplied explicitly takes the caller's evidence.
    """
    if represented is not None:
        represented = frozenset(represented)
    context = capture_cohort_context(registry)
    targets = {b.entity_id: b for b in request.current_targets}
    for registered in context.projection.bindings.values():
        targets.setdefault(registered.binding.entity_id, registered.binding)
    # Observe first without resetting an existing enriched proposal to the
    # caller's original, unrefreshed evidence on every invocation.
    observed = prepare_review(
        store,
        replace(
            request, proposals=(), current_targets=tuple(targets.values())
        ),
    )
    keys = {
        mention.id: MentionKey(artifact_sha1=key[0], local_id=key[1])
        for key, mention in observed.mentions.items()
    }
    old = {
        _scope(p, p.mentions): p
        for p in observed.proposals
        if set(p.mentions) <= keys.keys()
    }
    choices = {}
    previous = {}
    for key, proposal in old.items():
        if proposal.origin.get("method") not in _METHODS.values():
            continue
        choices[key] = ReviewProposal(
            operation=proposal.operation,
            mentions=tuple(keys[m] for m in proposal.mentions),
            target=proposal.target,
            evidence=proposal.basis.get("evidence", {}),
            origin=proposal.origin,
            before=proposal.before,
        )
        for mention in proposal.mentions:
            previous.setdefault(keys[mention].key, set()).update(
                candidate["qid"]
                for candidate in proposal.basis.get("evidence", {})
                .get(_EVIDENCE, {})
                .get("candidates", ())
            )
    for proposal in request.proposals:
        scope = [observed.mentions[key.key].id for key in proposal.mentions]
        key = _scope(proposal, scope)
        stored = old.get(key)
        if (
            stored is not None
            and stored.origin.get("method") in _METHODS.values()
            and (map_origin(stored.origin) is None)
            != (map_origin(proposal.origin) is None)
        ):
            # A stored choice supplied again by the other route keeps its
            # stored origin and with it whether its candidates are marked,
            # so an unchanged basis and its decision stay current. A
            # derivation adds nothing to a stored explicit choice, which is
            # kept whole with the evidence its caller gave; an explicit
            # choice brings its caller's evidence to a stored derived one.
            proposal = (
                choices[key]
                if map_origin(proposal.origin) is not None
                else proposal.model_copy(update={"origin": stored.origin})
            )
        choices[key] = proposal
        if proposal.target is not None:
            previous.setdefault(proposal.mentions[0].key, set()).add(
                proposal.target.qid
            )
    creating = _reviewed_entities(
        observed,
        {source.artifact_sha1: source for source in request.sources},
        choices.values(),
        context.projection.assignments.assignments,
    )
    candidates = matching_candidates(
        context,
        request.sources,
        observed,
        previous_qids=previous,
        creating=creating,
    )
    by_mention = {m.match.mention_id: m for m in candidates.mentions}
    proposals = []
    for key, proposal in choices.items():
        if proposal.operation not in _METHODS:
            proposals.append(proposal)
            continue
        mention = observed.mentions[proposal.mentions[0].key]
        prior = old.get(key)
        evidence = dict(proposal.evidence)
        if (
            mention.id in context.projection.assignments.assignments
            and prior is not None
            and _EVIDENCE in prior.basis.get("evidence", {})
        ):
            # The server assignment remains authority. New alternatives cannot
            # silently reopen or move an already accepted identity.
            graph_basis = prior.basis["evidence"][_EVIDENCE]
        else:
            graph_basis = _candidate_basis(
                context,
                by_mention[mention.id],
                creating,
                proposal.operation,
                _marks(proposal.origin, prior, represented),
            )
        evidence[_EVIDENCE] = graph_basis
        if proposal.operation == "new_entity":
            original = (
                prior.basis.get("evidence", {}).get("reviewed_creation")
                if prior
                else None
            )
            evidence["reviewed_creation"] = (
                original
                or creation_review_evidence(
                    _creation_payload(
                        registry.client,
                        observed.labels[mention.id],
                        mention.id,
                    )
                )
            )
        proposals.append(
            proposal.model_copy(
                update={
                    "evidence": evidence,
                    "origin": proposal.origin
                    | {
                        "proposal_origin": proposal.origin.get(
                            "proposal_origin", proposal.origin
                        ),
                        "method": _METHODS[proposal.operation],
                        "process": "deterministic",
                        "cohort_context_sha256": context.digest,
                    },
                }
            )
        )
    refreshed = replace(
        request,
        proposals=tuple(proposals),
        current_targets=tuple(targets.values()),
    )
    return PreparedCohort(
        refreshed, prepare_review(store, refreshed), context, candidates
    )


def _approved_scope(prepared, scope):
    review = prepared.review
    snapshot = prepared.context.projection.assignments
    selected = (
        {m.id for m in review.mentions.values()}
        if scope is None
        else set(scope)
    )
    relevant = assignment_review_scope(review, snapshot, selected)
    proposals = {p.id: p for p in review.proposals}
    applications = [
        app
        for app in review.projection.applications
        if set(proposals[app.proposal_id].mentions) & relevant
    ]
    if any(app.status != "applied" for app in applications):
        raise ReviewRefused(
            "cohort application needs current, unblocked review"
        )
    approved = [
        app.decision
        for app in applications
        if app.decision is not None
        and app.decision.outcome == "approve"
        and app.decision.proposal.operation in _METHODS
        and set(app.decision.proposal.mentions) & selected
    ]
    observed = {m.id: m for m in review.mentions.values()}
    matches = {
        m.match.mention_id: m.match for m in prepared.candidates.mentions
    }
    for decision in approved:
        proposal = decision.proposal
        mention = proposal.mentions[0]
        retained = snapshot.assignments.get(mention)
        if retained is not None:
            if proposal.operation == "assign":
                valid = proposal.target.entity_id == retained.entity_id
            else:
                valid = any(
                    creation.authorization.decision == decision
                    and creation.binding is not None
                    and creation.binding.entity_id == retained.entity_id
                    for creation in prepared.context.creations
                )
            if not valid:
                raise ReviewRefused("accepted identities cannot be reassigned")
        elif (
            proposal.operation == "new_entity"
            and matches[mention].same_component_target is not None
        ):
            raise ReviewRefused(
                "creation conflicts with an accepted same target"
            )
    for mention in selected - snapshot.assignments.keys():
        observation = observed[mention].observation
        if (
            observation.anchor is None
            or observation.source_scope is None
            or observation.limitations
            or matches[mention].issues
        ):
            raise ReviewRefused(
                "cohort addition lacks complete source correspondence "
                "or matching context"
            )
        matching = [d for d in approved if mention in d.proposal.mentions]
        if len(matching) != 1:
            raise ReviewRefused(
                "each new assignment needs one explicit cohort choice"
            )
        decision = matching[0]
        proposal = decision.proposal
        evidence = proposal.basis.get("evidence", {}).get(_EVIDENCE)
        if (
            proposal.origin.get("method") != _METHODS[proposal.operation]
            or evidence is None
        ):
            raise ReviewRefused(
                "assignment lacks current cohort candidate review"
            )
        if (
            evidence["uncovered_qids"]
            or evidence["pending_creations"]
            or any(c["binding"] is None for c in evidence["candidates"])
        ):
            raise ReviewRefused("cohort candidate coverage is incomplete")
        if proposal.operation == "assign" and not any(
            c["binding"]["entity_id"] == proposal.target.entity_id
            for c in evidence["candidates"]
        ):
            raise ReviewRefused(
                "chosen target is absent from current candidates"
            )
    return selected, approved


def apply_cohort_additions(
    store: ReviewStore,
    request: ReviewRequest,
    registry: CreationRegistry,
    *,
    state_path: Path,
    operation_id: str,
    record_dir: Path,
    scope: Collection[str] | None = None,
    admit: Callable[[], None] | None = None,
) -> CohortApplication:
    """Accept identities, publish origins and aliases; do not approve claims.

    The configured server guard is mandatory, and held once for the whole
    operation. Every approved creation in scope is made, in the order of
    its mention's artifact SHA-1 and local ID, and every selected mention
    is then accepted by one acceptance. Before a creation is authorized,
    its mention is blocked against the actual row of each sibling creation
    bound so far, one bound before the operation included
    (``OperationSiblings``): one its reviewed basis does not show defers
    the creation, which leaves no authorization, is returned in
    ``deferred`` with the siblings it blocks against, and awaits creation
    in the acceptance. The other creations proceed. A creation already
    authorized, by an earlier attempt or by an unfinished application of
    another scope, resumes through its intent without that check. The
    capture's query-index precondition holds at the start only: each
    creation the operation makes is then checked as a sibling, from its
    own authorization and payload, not through the query service.

    Retry with the same review store, source products, capability path and
    operation ID. No saved projection, local lock or caller-supplied
    evidence substitutes for capture. A caller may recheck external inputs
    through ``admit`` after guarded preparation, before any creation,
    assignment or provenance publication.
    """
    from yizkr.pipeline.cohort_provenance import publish_cohort_assignment

    with protected_mutation(
        registry.client, state_path=state_path, operation_id=operation_id
    ) as guard:
        current = prepare_cohort_additions(store, request, registry)
        selected, approved = _approved_scope(current, scope)
        mentions = {m.id: m for m in current.review.mentions.values()}
        properties, _ = registry.client.vocabulary()
        unique_source_qids(
            registry.client,
            properties["media_sha1"],
            {mentions[m].observation.artifact for m in selected},
        )
        if admit is not None:
            admit()
        creations = sorted(
            (d for d in approved if d.proposal.operation == "new_entity"),
            key=lambda d: mentions[d.proposal.mentions[0]].key,
        )
        context = current.context
        accepted = context.projection.assignments.assignments
        authorized = {c.authorization.mention.id for c in context.creations}
        made = OperationSiblings(
            context, current.request.sources, current.candidates.creating
        )
        deferred = []
        with store.pin_projection(
            current.review.projection, list(mentions.values())
        ):
            targets = {b.entity_id: b for b in current.request.current_targets}
            for decision in creations:
                mention = mentions[decision.proposal.mentions[0]]
                if mention.id not in accepted and mention.id not in authorized:
                    shown = {
                        sibling["mention"]
                        for sibling in decision.proposal.basis["evidence"][
                            _EVIDENCE
                        ].get(SIBLINGS, ())
                    }
                    unshown = tuple(
                        sibling
                        for sibling in made.blocked(mention)
                        if sibling not in shown
                    )
                    if unshown:
                        deferred.append(
                            DeferredCreation(
                                mention.id, UNREVIEWED_SIBLING, unshown
                            )
                        )
                        continue
                guard.assert_active()
                payload = decision.proposal.basis["evidence"][
                    "reviewed_creation"
                ]["initial_payload"]
                authorization = registry.authorize_reviewed_creation(
                    decision,
                    mention,
                    initial_payload=payload,
                    origin={"protection": guard.evidence},
                )
                item = registry.client.wbi.item.new()
                for field in ("labels", "descriptions"):
                    for language, term in payload.get(field, {}).items():
                        getattr(item, field).set(language, term["value"])
                if item.get_json() != payload:
                    raise ReviewRefused(
                        "creation payload cannot be reproduced"
                    )
                binding = registry.create(
                    authorization.operation,
                    item,
                    summary="identity: explicit reviewed creation",
                )
                registry.index_binding(binding)
                targets[binding.entity_id] = binding
                made.add(
                    CreationContext(
                        authorization=authorization,
                        binding=binding,
                        current_terms=item_terms(payload),
                    )
                )
        # Acceptance opens its own pinned transaction and proves the exact
        # creation receipt. No invented assign proposal is inserted here.
        guarded_request = replace(
            current.request, current_targets=tuple(targets.values())
        )
        guard.assert_active()
        acceptance = accept_reviewed_assignments(
            store, guarded_request, registry, scope=selected
        )
        publication_mentions = set()
        for mention in selected:
            assignment = acceptance.snapshot.assignments.get(mention)
            if assignment is None:
                continue
            references = {
                (ref.id, ref.revision)
                for ref in assignment.decision_references
            }
            for commit in acceptance.snapshot.history:
                for raw in commit.delta.evidence.decisions.values():
                    proposal = raw["proposal"]
                    if (
                        (raw["id"], raw["revision"]) in references
                        and proposal["mentions"] == [mention]
                        and proposal["operation"] in _METHODS
                        and proposal["origin"].get("method")
                        == _METHODS[proposal["operation"]]
                    ):
                        publication_mentions.add(mention)
        publications = tuple(
            publish_cohort_assignment(
                registry.client, mention, record_dir=record_dir
            )
            for mention in sorted(publication_mentions)
        )
        guard.assert_active()
        return CohortApplication(
            acceptance,
            publications,
            guarded_request,
            guard.evidence,
            tuple(deferred),
        )
