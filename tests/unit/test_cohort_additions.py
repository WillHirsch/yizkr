"""Current scoped evidence, rather than saved absence, governs additions."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from wikibaseintegrator.datatypes import Item, MonolingualText

from tests.fixtures.assignment_cohort import (
    BATCHED,
    Mention,
    Scale,
    generate,
    measure,
    register,
    saved_products,
    source_workflow,
)
from tests.fixtures.fake_wikibase import (
    ApiError,
    FakeWikibase,
    config,
    serving,
)
from tests.fixtures.semantic_acceptance import review_source, ursula_source
from tests.unit.test_cohort_matching import assignment_request, source
from tests.unit.test_graph_projection import _person
from tests.unit.test_graph_projection import graph as graph
from tests.unit.test_reconcile import fictional_births
from yizkr.core.cancellation import (
    Cancellation,
    RunCancelled,
    cancellation_scope,
)
from yizkr.core.wiki import WikiClient
from yizkr.core.write_recovery import (
    AmbiguousCreation,
    CreationRegistry,
    write_existing,
)
from yizkr.pipeline import cohort_additions as additions
from yizkr.pipeline import cohort_context, cohort_provenance, reconcile
from yizkr.pipeline.assignment_stages import accept_reviewed_assignments
from yizkr.pipeline.cluster_proposals import prepare_cluster_proposals
from yizkr.pipeline.clustering import (
    DOCUMENT,
    IdentityMap,
    Manifest,
    cluster_corpus,
)
from yizkr.pipeline.graph_projection import GraphProjectionRefused
from yizkr.pipeline.identity_review import ReviewRefused, ReviewStore
from yizkr.pipeline.review_stages import (
    MentionKey,
    ReviewProposal,
    ReviewRequest,
)


def new_request(*sources):
    return ReviewRequest(
        sources=sources,
        proposals=tuple(
            ReviewProposal(
                operation="new_entity",
                mentions=(
                    MentionKey(
                        artifact_sha1=s.artifact_sha1, local_id="gustav"
                    ),
                ),
            )
            for s in sources
        ),
    )


def approve(store, prepared):
    for proposal in prepared.review.proposals:
        previous = store.get_decision(proposal.id)
        store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="fictional curator",
            time="2026-01-01T12:00:00Z",
            expected_decision_revision=previous.revision if previous else None,
        )


def refresh(wiki, service):
    service.revisions = wiki.entity_revisions(wiki.list_entity_ids())


@pytest.fixture
def previous_empty_birth_facts():
    """The saved review basis before plural birth evidence was introduced."""
    current = cohort_context.identity_facts

    def previous(projection, qid):
        assert all(
            not row.births for row in projection.roster if row.qid == qid
        )
        facts = []
        for value in current(projection, qid):
            old = dict(value)
            old.pop("births", None)
            old["birth"] = ""
            facts.append(old)
        return tuple(facts)

    return previous


@pytest.mark.parametrize("operation", ["assign", "new_entity"])
def test_empty_birth_upgrade_preserves_pending_approval_and_creation_recovery(
    graph, tmp_path, monkeypatch, previous_empty_birth_facts, operation
):
    wiki, registry, target, _, service = graph
    request = (
        assignment_request(target.binding, (source(),))
        if operation == "assign"
        else new_request(source())
    )
    monkeypatch.setattr(
        additions,
        "protected_mutation",
        lambda *args, **kwargs: nullcontext(
            SimpleNamespace(evidence={}, assert_active=lambda: None)
        ),
    )
    monkeypatch.setattr(additions, "unique_source_qids", lambda *args: {})
    monkeypatch.setattr(
        cohort_provenance,
        "publish_cohort_assignment",
        lambda *args, **kwargs: None,
    )
    apply_args = {
        "state_path": tmp_path / "guard.json",
        "operation_id": "fictional-upgrade-recovery",
        "record_dir": tmp_path / "records",
    }
    path = tmp_path / "review.sqlite"
    expected_qid = target.binding.qid
    with monkeypatch.context() as old, ReviewStore(path) as store:
        old.setattr(
            cohort_context, "identity_facts", previous_empty_birth_facts
        )
        prepared = additions.prepare_cohort_additions(store, request, registry)
        (proposal,) = prepared.review.proposals
        (candidate,) = proposal.basis["evidence"]["cohort_candidates"][
            "candidates"
        ]
        assert candidate["qid"] == target.binding.qid
        assert all(facts["birth"] == "" for facts in candidate["facts"])
        approve(store, prepared)
        decision = store.get_decision(proposal.id)
        if operation == "new_entity":

            def interrupted(*args, **kwargs):
                raise RuntimeError("fictional interruption before assignment")

            old.setattr(additions, "accept_reviewed_assignments", interrupted)
            with pytest.raises(RuntimeError, match="before assignment"):
                additions.apply_cohort_additions(
                    store, request, registry, **apply_args
                )
            (authorization,) = registry.reviewed_creation_authorizations()
            assert authorization.decision == decision
            binding = registry.reviewed_creation_binding(authorization)
            assert binding is not None
            expected_qid = binding.qid
        assert not registry.assignment_snapshot().assignments

    refresh(wiki, service)
    registry = CreationRegistry(wiki)
    entity_ids = set(wiki.list_entity_ids())
    with ReviewStore(path) as reopened:
        current = additions.prepare_cohort_additions(
            reopened, request, registry
        )
        assert current.review.proposals == (proposal,)
        assert reopened.get_decision(proposal.id) == decision
        (application,) = current.review.projection.applications
        assert (
            application.status == "applied"
            and application.decision == decision
        )
        result = additions.apply_cohort_additions(
            reopened, request, registry, **apply_args
        )
        (assignment,) = result.acceptance.snapshot.assignments.values()
        (reference,) = assignment.decision_references
        assert (reference.id, reference.revision) == (
            decision.id,
            decision.revision,
        )
        assert (
            registry.binding(assignment.entity_id).binding.qid == expected_qid
        )
        assert reopened.list_proposals() == [proposal]
    assert set(wiki.list_entity_ids()) == entity_ids


@pytest.mark.parametrize("operation", ["assign", "new_entity"])
def test_new_birth_evidence_requires_review_after_empty_birth_approval(
    graph, tmp_path, monkeypatch, previous_empty_birth_facts, operation
):
    _, registry, target, _, _ = graph
    request = (
        assignment_request(target.binding, (source(),))
        if operation == "assign"
        else new_request(source())
    )
    with ReviewStore(tmp_path / "review.sqlite") as store:
        with monkeypatch.context() as old:
            old.setattr(
                cohort_context, "identity_facts", previous_empty_birth_facts
            )
            prepared = additions.prepare_cohort_additions(
                store, request, registry
            )
            approve(store, prepared)
        monkeypatch.setattr(
            reconcile,
            "fetch_birth_evidence",
            lambda *args: {
                target.binding.qid: fictional_births(target.binding.qid)
            },
        )
        current = additions.prepare_cohort_additions(store, request, registry)
        assert (
            current.review.proposals[0].digest
            != prepared.review.proposals[0].digest
        )
        assert (
            current.review.projection.applications[0].status == "needs_review"
        )
        with pytest.raises(ReviewRefused, match="current, unblocked"):
            additions._approved_scope(current, None)
        assert not registry.assignment_snapshot().assignments
        assert registry.reviewed_creation_authorizations() == ()


def test_rename_and_unrelated_changes_preserve_candidate_review(
    graph, tmp_path
):
    wiki, registry, target, unrelated, service = graph
    request = assignment_request(target.binding, (source(),))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        entity = wiki.wbi.item.get(target.binding.qid)
        entity.labels.set("en", "Gustl")
        entity.aliases.set("en", [])
        write_existing(entity, summary="fictional display rename")
        other = wiki.wbi.item.get(unrelated.qid)
        other.descriptions.set("en", "fictional unrelated update")
        write_existing(other, summary="fictional unrelated description")
        refresh(wiki, service)
        current = additions.prepare_cohort_additions(store, request, registry)
        assert current.context.digest != prepared.context.digest
        assert current.review.proposals == prepared.review.proposals
        assert all(
            a.status == "applied"
            for a in current.review.projection.applications
        )
        additions._approved_scope(current, None)


def test_new_candidate_invalidates_old_approval_without_old_revision_change(
    graph, tmp_path
):
    wiki, registry, _, _, service = graph
    request = new_request(source())
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        old = dict(prepared.context.projection.entity_revisions)
        new = _person(registry, "Gustav Löbig")
        registry.index_binding(new)
        service.people = (*service.people, new)
        refresh(wiki, service)
        assert all(
            service.revisions[qid] == revision for qid, revision in old.items()
        )
        current = additions.prepare_cohort_additions(store, request, registry)
        assert (
            current.review.proposals[0].digest
            != prepared.review.proposals[0].digest
        )
        assert (
            current.review.projection.applications[0].status == "needs_review"
        )
        with pytest.raises(ReviewRefused, match="current, unblocked"):
            additions._approved_scope(current, None)


def test_accepted_identity_does_not_reopen_for_new_alternatives(
    graph, tmp_path
):
    wiki, registry, target, _, service = graph
    request = assignment_request(target.binding, (source(),))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        original = accept_reviewed_assignments(
            store, prepared.request, registry
        ).snapshot
        new = _person(registry, "Gustav Löbig")
        service.people = (*service.people, new)
        refresh(wiki, service)
        current = additions.prepare_cohort_additions(store, request, registry)
        assert current.review.proposals == prepared.review.proposals
        additions._approved_scope(current, None)
        assert registry.assignment_snapshot() == original


def test_uncovered_kindless_item_refuses_even_fresh_creation_approval(
    graph, tmp_path
):
    wiki, registry, _, _, service = graph
    unknown = _person(registry, "Klara Löbig")
    refresh(wiki, service)
    with ReviewStore(tmp_path / "review.sqlite") as store:
        request = new_request(source())
        prepared = additions.prepare_cohort_additions(store, request, registry)
        assert prepared.context.uncovered_qids == (unknown.qid,)
        approve(store, prepared)
        current = additions.prepare_cohort_additions(store, request, registry)
        with pytest.raises(ReviewRefused, match="coverage is incomplete"):
            additions._approved_scope(current, None)
        assert registry.reviewed_creation_authorizations() == ()


def creations(*sources):
    """A new_entity choice for the one mention of each source."""
    return ReviewRequest(
        sources=sources,
        proposals=tuple(
            ReviewProposal(
                operation="new_entity",
                mentions=(
                    MentionKey(
                        artifact_sha1=s.artifact_sha1,
                        local_id=s.batch.entities[0].id,
                    ),
                ),
            )
            for s in sources
        ),
    )


def listed(review):
    """Each choice's sibling creations, by its mention: the sibling list of
    its cohort evidence, or None where the evidence holds none."""
    return {
        proposal.mentions[0]: proposal.basis["evidence"][
            "cohort_candidates"
        ].get(additions.SIBLINGS)
        for proposal in review.proposals
    }


def statuses(review):
    proposals = {p.id: p.mentions[0] for p in review.proposals}
    return {
        proposals[app.proposal_id]: app.status
        for app in review.projection.applications
    }


class StoppingWikibase(FakeWikibase):
    """An in-memory Wikibase that interrupts an operation once it has
    created `after` more items: it then cancels `stop`, so the writer stops
    at its next cancellation check, once the item is made and before the
    registry's receipt of it. With `refuse`, that item's creation is
    refused unmade instead, with an error reply, so the writer cannot tell
    whether it was made."""

    def __init__(self):
        super().__init__()
        self.stop = Cancellation()
        self.after = None
        self.refuse = False

    def _edit_entity(self, params):
        if params.get("new") != "item" or self.after is None:
            return super()._edit_entity(params)
        self.after -= 1
        if self.after:
            return super()._edit_entity(params)
        self.after = None
        if self.refuse:
            raise ApiError("fictional-unavailable", "fictional lost creation")
        answer = super()._edit_entity(params)
        self.stop.cancel("fictional interruption after an item creation")
        return answer


@pytest.fixture
def stack():
    """A bootstrapped in-memory Wikibase with its deployment generation and
    a current query index, served to a client of it."""
    wiki = StoppingWikibase()
    with serving(wiki):
        wiki.bootstrap()
        client = WikiClient(config())
        CreationRegistry(client).ensure_generation()
        wiki.query_service.synchronize()
        yield wiki, client


def test_creations_proposed_together_are_reviewed_with_each_other(
    stack, tmp_path
):
    """The two Ursula Löbigs, proposed as new entities together, each show
    the other; a third creation, Gustav's, shows neither. A change in one
    Ursula sends back to review her choice and her namesake's, not
    Gustav's."""
    _, client = stack
    registry = CreationRegistry(client)
    daughter = ursula_source("family-tree-1984")
    widow = ursula_source("directory-1912")
    gustav = review_source("birth-extract-1938")
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(
            store, creations(daughter, widow, gustav), registry
        )
        ids = {
            name: prepared.review.mentions[
                s.artifact_sha1, s.batch.entities[0].id
            ].id
            for name, s in (
                ("daughter", daughter),
                ("widow", widow),
                ("gustav", gustav),
            )
        }
        assert listed(prepared.review) == {
            ids["daughter"]: [
                {
                    "mention": ids["widow"],
                    "label": "Ursula Löbig",
                    "aliases": ["Löbig, Ursula"],
                    "kind": "human",
                }
            ],
            ids["widow"]: [
                {
                    "mention": ids["daughter"],
                    "label": "Ursula Löbig",
                    "aliases": ["Ursula"],
                    "kind": "human",
                }
            ],
            ids["gustav"]: None,
        }
        approve(store, prepared)
        again = additions.prepare_cohort_additions(
            store, creations(daughter, widow, gustav), registry
        )
        assert again.review.proposals == prepared.review.proposals
        assert set(statuses(again.review).values()) == {"applied"}

        changed = ursula_source("family-tree-1984")
        changed.batch.entities[0].aliases.append("Ursula Löbig")
        current = additions.prepare_cohort_additions(
            store, creations(changed, widow, gustav), registry
        )
        assert listed(current.review)[ids["widow"]][0]["aliases"] == [
            "Ursula",
            "Ursula Löbig",
        ]
        assert statuses(current.review) == {
            ids["daughter"]: "needs_review",
            ids["widow"]: "needs_review",
            ids["gustav"]: "applied",
        }


def registered(cohort, directory, client, store):
    """Each register of the cohort with its workflow, its saved views made
    and its source registered."""
    exclusions = directory / "never-ingest.txt"
    exclusions.write_text("# Explicitly empty for repository fiction.\n")
    found = []
    for entry in saved_products(cohort, directory / "products"):
        workflow = source_workflow(
            entry,
            client=client,
            store=store,
            workspace=directory / "workspace",
            exclusions=exclusions,
        )
        register(workflow, entry.source)
        found.append((entry, workflow))
    return found


def homonyms():
    """One register of three new people, the third of the first one's name
    and born a year after: two homonyms on lines of their own."""
    cohort = generate(Scale(sources=1, mentions=2, shared=0, claims=0))
    (sheet,) = cohort.sources
    first = sheet.mentions[0].person
    twin = replace(first, key=f"{first.key}-homonym", born=first.born + 1)
    mentions = (*sheet.mentions, Mention("p3", twin, 4, shared=False))
    return replace(
        cohort,
        people=(*cohort.people, twin),
        sources=(replace(sheet, mentions=mentions),),
    )


def new_entities(entry, targets=None):
    """A choice for each mention of the register: assign to the person's
    entity in `targets`, or new_entity for a person it lacks."""
    targets = targets or {}
    return tuple(
        ReviewProposal(
            operation="assign"
            if mention.person.key in targets
            else ("new_entity"),
            mentions=(
                MentionKey(
                    artifact_sha1=entry.sha1, local_id=mention.local_id
                ),
            ),
            target=targets.get(mention.person.key),
        )
        for mention in entry.source.mentions
    )


def decide_open(store, review):
    """Approve every proposal that needs review."""
    open_ = {
        app.proposal_id
        for app in review.projection.applications
        if app.status == "needs_review"
    }
    for proposal in review.proposals:
        if proposal.id not in open_:
            continue
        previous = store.get_decision(proposal.id)
        store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="fictional curator",
            time="2026-01-01T12:00:00Z",
            expected_decision_revision=previous.revision if previous else None,
        )


def mention_ids(prepared, entry):
    return {
        mention.local_id: prepared.review.mentions[
            entry.sha1, mention.local_id
        ].id
        for mention in entry.source.mentions
    }


def shown(decision):
    """The sibling creations a decision's reviewed basis shows."""
    return {
        sibling["mention"]
        for sibling in decision.proposal.basis["evidence"][
            "cohort_candidates"
        ].get(additions.SIBLINGS, ())
    }


@pytest.mark.parametrize("interrupted", [1, 2, 3])
def test_one_operation_makes_every_creation_and_resumes_after_any_of_them(
    stack, tmp_path, interrupted
):
    """A register's three creations, two of them homonyms that each show
    the other, are made by one protected operation without waiting for the
    query service. An operation stopped after its `interrupted`th item is
    written resumes through that creation's intent: no basis changes while
    a sibling is authorized or made, no creation is made twice, and a
    repeat changes nothing."""
    wiki, client = stack
    cohort = homonyms()
    names = ("p1", "p2", "p3")
    with ReviewStore(tmp_path / "review.sqlite") as store:
        ((entry, workflow),) = registered(cohort, tmp_path, client, store)
        wiki.query_service.synchronize()
        prepared = workflow.prepare_identities(new_entities(entry))
        ids = mention_ids(prepared, entry)
        assert {
            mention: [s["mention"] for s in siblings or ()]
            for mention, siblings in listed(prepared.review).items()
        } == {ids["p1"]: [ids["p3"]], ids["p2"]: [], ids["p3"]: [ids["p1"]]}
        decide_open(store, prepared.review)
        before = set(wiki.entities)
        epoch = wiki.guard["epoch"]

        wiki.after = interrupted
        with cancellation_scope(wiki.stop), pytest.raises(RunCancelled):
            workflow.apply_identities(names)
        made = sorted(set(wiki.entities) - before, key=lambda q: int(q[1:]))
        assert len(made) == interrupted
        registry = CreationRegistry(client)
        assert not registry.assignment_snapshot().assignments
        assert len(registry.reviewed_creation_authorizations()) == interrupted

        wiki.query_service.synchronize()
        again = workflow.prepare_identities()
        assert set(statuses(again.review).values()) == {"applied"}
        applied = workflow.apply_identities(names)
        assert wiki.guard["epoch"] == epoch + 2
        assert applied.deferred == ()
        assignments = applied.acceptance.snapshot.assignments
        assert set(assignments) == set(ids.values())
        entities = {
            name: registry.binding(assignments[ids[name]].entity_id).binding
            for name in names
        }
        assert len({binding.qid for binding in entities.values()}) == 3
        # the items the interrupted operation made are the entities of its
        # first creations, in the order of their mentions' local IDs
        assert [entities[name].qid for name in names[:interrupted]] == made
        authorizations = {
            a.mention.id: a
            for a in registry.reviewed_creation_authorizations()
        }
        # Each creation was authorized by a decision that showed every
        # other creation of the operation its mention blocks against.
        assert {
            name: shown(authorizations[ids[name]].decision) for name in names
        } == {"p1": {ids["p3"]}, "p2": set(), "p3": {ids["p1"]}}

        wiki.query_service.synchronize()
        revisions = len(wiki.revisions)
        assert workflow.apply_identities(names).acceptance.snapshot == (
            applied.acceptance.snapshot
        )
        assert len(wiki.revisions) == revisions


def test_an_operation_needs_a_current_query_index_only_at_its_start(
    stack, tmp_path
):
    """Two registers: the first's creations leave the query index behind,
    which refuses the next operation until it catches up; the second
    register's assignment and creations are then made by one operation."""
    wiki, client = stack
    cohort = generate(Scale(sources=2, mentions=3, shared=1 / 3, claims=0))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        (first, one), (second, two) = registered(
            cohort, tmp_path, client, store
        )
        wiki.query_service.synchronize()
        prepared = one.prepare_identities(new_entities(first))
        decide_open(store, prepared.review)
        local = tuple(m.local_id for m in first.source.mentions)
        made = one.apply_identities(local)
        targets = {
            binding.entity_id: binding
            for binding in made.request.current_targets
        }
        ids = mention_ids(prepared, first)
        entities = {
            mention.person.key: targets[
                made.acceptance.snapshot.assignments[
                    ids[mention.local_id]
                ].entity_id
            ]
            for mention in first.source.mentions
        }
        with pytest.raises(GraphProjectionRefused):
            two.prepare_identities(new_entities(second, entities))
        wiki.query_service.synchronize()
        prepared = two.prepare_identities(new_entities(second, entities))
        decide_open(store, prepared.review)
        (shared,) = (m for m in second.source.mentions if m.shared)
        local = tuple(m.local_id for m in second.source.mentions)
        epoch = wiki.guard["epoch"]
        before = set(wiki.entities)
        applied = two.apply_identities(local)
        assert wiki.guard["epoch"] == epoch + 1
        ids = mention_ids(prepared, second)
        assignments = applied.acceptance.snapshot.assignments
        assert assignments[ids[shared.local_id]].entity_id == (
            entities[shared.person.key].entity_id
        )
        created = {
            assignments[ids[m.local_id]].entity_id
            for m in second.source.mentions
            if not m.shared
        }
        assert len(created) == 2
        assert created.isdisjoint(b.entity_id for b in entities.values())
        # two entities and an identity record for each of the three mentions
        assert len(set(wiki.entities) - before) == 5


def test_an_ambiguous_creation_stops_the_operation_and_is_never_resent(
    stack, tmp_path
):
    wiki, client = stack
    cohort = generate(Scale(sources=1, mentions=3, shared=0, claims=0))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        ((entry, workflow),) = registered(cohort, tmp_path, client, store)
        wiki.query_service.synchronize()
        prepared = workflow.prepare_identities(new_entities(entry))
        ids = mention_ids(prepared, entry)
        decide_open(store, prepared.review)
        before = set(wiki.entities)
        wiki.after, wiki.refuse = 2, True
        names = ("p1", "p2", "p3")
        with pytest.raises(AmbiguousCreation):
            workflow.apply_identities(names)
        registry = CreationRegistry(client)
        authorized = {
            a.mention.id for a in registry.reviewed_creation_authorizations()
        }
        assert authorized == {ids["p1"], ids["p2"]}
        assert len(set(wiki.entities) - before) == 1
        wiki.query_service.synchronize()
        sent = wiki.log.totals()[0]["item-create"]
        with pytest.raises(AmbiguousCreation):
            workflow.apply_identities(names)
        assert wiki.log.totals()[0]["item-create"] == sent
        assert {
            a.mention.id for a in registry.reviewed_creation_authorizations()
        } == authorized
        assert not registry.assignment_snapshot().assignments


def curator_alias(client, item, name):
    item.aliases.set("en", [name])


def curator_official_name(client, item, name):
    """Make the item a human, so it joins the graph's roster, with the
    name as an official name: a name the roster's row of it holds and its
    terms do not."""
    properties, items = client.vocabulary()
    item.claims.add(
        Item(prop_nr=properties["instance_of"], value=items["human"])
    )
    item.claims.add(
        MonolingualText(
            text=name, language="en", prop_nr=properties["official_name"]
        )
    )


@pytest.mark.parametrize("edit", [curator_alias, curator_official_name])
def test_a_sibling_changed_between_attempts_defers_the_creation_it_blocks(
    stack, tmp_path, edit
):
    """The first of two creations is made and the operation stopped; a
    curator then gives that item the second person's name, as an alias or
    as the official name of an item typed as a human, so the second
    mention now blocks against it, which its basis does not show. The
    retry accepts the first and defers the second, leaving it no
    authorization; its choice then needs review with the first's entity
    among its candidates, and once approved is made."""
    wiki, client = stack
    cohort = generate(Scale(sources=1, mentions=2, shared=0, claims=0))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        ((entry, workflow),) = registered(cohort, tmp_path, client, store)
        wiki.query_service.synchronize()
        prepared = workflow.prepare_identities(new_entities(entry))
        ids = mention_ids(prepared, entry)
        assert set(map(bool, listed(prepared.review).values())) == {False}
        decide_open(store, prepared.review)
        before = set(wiki.entities)
        wiki.after = 1
        names = ("p1", "p2")
        with cancellation_scope(wiki.stop), pytest.raises(RunCancelled):
            workflow.apply_identities(names)
        (made,) = set(wiki.entities) - before
        item = client.wbi.item.get(made)
        edit(client, item, entry.source.mentions[1].person.name)
        write_existing(item, summary="fictional curator edit")
        wiki.query_service.synchronize()

        applied = workflow.apply_identities(names)
        assert applied.deferred == (
            additions.DeferredCreation(
                ids["p2"], additions.UNREVIEWED_SIBLING, (ids["p1"],)
            ),
        )
        assert applied.acceptance.awaiting_creation == ((ids["p2"],),)
        assert set(applied.acceptance.snapshot.assignments) == {ids["p1"]}
        registry = CreationRegistry(client)
        assert [
            a.mention.id for a in registry.reviewed_creation_authorizations()
        ] == [ids["p1"]]
        (publication,) = applied.publications
        assert set(wiki.entities) - before == {made, publication.record_qid}

        # The same scope again refuses with no effect: the deferred choice
        # now has the first person's entity as an ordinary candidate.
        wiki.query_service.synchronize()
        revisions = len(wiki.revisions)
        with pytest.raises(ReviewRefused):
            workflow.apply_identities(names)
        assert len(wiki.revisions) == revisions
        current = workflow.prepare_identities()
        assert statuses(current.review) == {
            ids["p1"]: "applied",
            ids["p2"]: "needs_review",
        }
        (proposal,) = (
            p for p in current.review.proposals if p.mentions == (ids["p2"],)
        )
        evidence = proposal.basis["evidence"]["cohort_candidates"]
        assert [c["qid"] for c in evidence["candidates"]] == [made]
        assert additions.SIBLINGS not in evidence
        decide_open(store, current.review)
        finished = workflow.apply_identities(names)
        assert finished.deferred == ()
        assert set(finished.acceptance.snapshot.assignments) == set(
            ids.values()
        )


@pytest.mark.parametrize("scope", [("p1", "p2"), ("p2",)])
def test_a_creation_authorized_before_a_sibling_changed_resumes_unchecked(
    stack, tmp_path, scope
):
    """Both of two creations are authorized and their items written
    before the operation stops; a curator then gives the first item the
    second person's name, so the second mention blocks against it, which
    its basis does not show. The second creation resumes through its
    intent without the check whether the same scope is applied again or
    another scope holding it is, under another operation: it is not
    deferred, no item is written again, and its mention is accepted with
    the item the interrupted operation made."""
    wiki, client = stack
    cohort = generate(Scale(sources=1, mentions=2, shared=0, claims=0))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        ((entry, workflow),) = registered(cohort, tmp_path, client, store)
        wiki.query_service.synchronize()
        prepared = workflow.prepare_identities(new_entities(entry))
        ids = mention_ids(prepared, entry)
        assert set(map(bool, listed(prepared.review).values())) == {False}
        decide_open(store, prepared.review)
        before = set(wiki.entities)
        wiki.after = 2
        with cancellation_scope(wiki.stop), pytest.raises(RunCancelled):
            workflow.apply_identities(("p1", "p2"))
        first, second = sorted(
            set(wiki.entities) - before, key=lambda q: int(q[1:])
        )
        registry = CreationRegistry(client)
        assert {
            a.mention.id for a in registry.reviewed_creation_authorizations()
        } == set(ids.values())
        item = client.wbi.item.get(first)
        curator_alias(client, item, entry.source.mentions[1].person.name)
        write_existing(item, summary="fictional curator edit")
        wiki.query_service.synchronize()
        current = workflow.prepare_identities()
        assert set(statuses(current.review).values()) == {"applied"}

        written = set(wiki.entities)
        applied = workflow.apply_identities(scope)
        assert applied.deferred == ()
        # the only items written are the accepted mentions' identity records
        assert set(wiki.entities) - written == {
            publication.record_qid for publication in applied.publications
        }
        assignments = applied.acceptance.snapshot.assignments
        assert set(assignments) == {ids[name] for name in scope}
        assert registry.binding(
            assignments[ids["p2"]].entity_id
        ).binding.qid == (second)


def test_a_curator_typing_an_interrupted_creation_keeps_every_approval(
    stack, tmp_path
):
    """The first of a register's homonyms is made and the operation
    stopped; a curator then makes that item a human, so it joins the
    graph's roster, where both homonyms' mentions block against it. It is
    still shown only as the second's sibling, never as a candidate of
    either: every approval stands, and the retry makes the other two
    creations and accepts all three."""
    wiki, client = stack
    cohort = homonyms()
    names = ("p1", "p2", "p3")
    with ReviewStore(tmp_path / "review.sqlite") as store:
        ((entry, workflow),) = registered(cohort, tmp_path, client, store)
        wiki.query_service.synchronize()
        prepared = workflow.prepare_identities(new_entities(entry))
        ids = mention_ids(prepared, entry)
        decide_open(store, prepared.review)
        before = set(wiki.entities)
        wiki.after = 1
        with cancellation_scope(wiki.stop), pytest.raises(RunCancelled):
            workflow.apply_identities(names)
        (made,) = set(wiki.entities) - before
        properties, items = client.vocabulary()
        item = client.wbi.item.get(made)
        item.claims.add(
            Item(prop_nr=properties["instance_of"], value=items["human"])
        )
        write_existing(item, summary="fictional curator type")
        wiki.query_service.synchronize()

        again = workflow.prepare_identities()
        assert again.review.proposals == prepared.review.proposals
        assert set(statuses(again.review).values()) == {"applied"}
        applied = workflow.apply_identities(names)
        assert applied.deferred == ()
        assignments = applied.acceptance.snapshot.assignments
        assert set(assignments) == set(ids.values())
        registry = CreationRegistry(client)
        assert registry.binding(
            assignments[ids["p1"]].entity_id
        ).binding.qid == (made)


def choice_statuses(review):
    """Each choice's application status, by its mention and operation."""
    proposals = {p.id: p for p in review.proposals}
    return {
        (
            proposals[app.proposal_id].mentions[0],
            proposals[app.proposal_id].operation,
        ): app.status
        for app in review.projection.applications
    }


@pytest.mark.parametrize("rejected_creation", [False, True])
def test_an_assignment_returns_to_review_for_a_typed_sibling_item(
    stack, tmp_path, rejected_creation
):
    """A register's assignment and two creations: the operation is stopped
    once the first creation's item is written, and a curator then makes
    that item a human with the assigned person's name as its official
    name. The assignment's mention now blocks against that item, which its
    reviewer has not seen: its choice returns to review with the item, a
    bound candidate, beside its target, while both creation approvals
    stand. The same scope refuses with no effect until the assignment is
    decided again, then accepts it to its target and the interrupted
    creation with its item. With ``rejected_creation``, the assigned
    mention was first proposed as a new entity too, a choice the curator
    rejected, so that its mention is creating: its creation choice is
    shown no sibling's item and its rejection stands, while its
    assignment is shown the typed item all the same."""
    wiki, client = stack
    cohort = generate(Scale(sources=2, mentions=3, shared=1 / 3, claims=0))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        (first, one), (second, two) = registered(
            cohort, tmp_path, client, store
        )
        wiki.query_service.synchronize()
        prepared = one.prepare_identities(new_entities(first))
        decide_open(store, prepared.review)
        made = one.apply_identities(
            tuple(m.local_id for m in first.source.mentions)
        )
        targets = {b.entity_id: b for b in made.request.current_targets}
        ids = mention_ids(prepared, first)
        entities = {
            m.person.key: targets[
                made.acceptance.snapshot.assignments[ids[m.local_id]].entity_id
            ]
            for m in first.source.mentions
        }
        wiki.query_service.synchronize()
        (shared,) = (m for m in second.source.mentions if m.shared)
        if rejected_creation:
            initial = two.prepare_identities(new_entities(second))
            ids = mention_ids(initial, second)
            for proposal in initial.review.proposals:
                store.decide(
                    proposal.id,
                    proposal.revision,
                    expected_digest=proposal.digest,
                    outcome="reject"
                    if proposal.mentions == (ids[shared.local_id],)
                    else "approve",
                    actor="fictional curator",
                    time="2026-01-01T12:00:00Z",
                )
        prepared = two.prepare_identities(new_entities(second, entities))
        ids = mention_ids(prepared, second)
        decide_open(store, prepared.review)
        target = entities[shared.person.key]
        local = tuple(m.local_id for m in second.source.mentions)
        before = set(wiki.entities)
        wiki.after = 1
        with cancellation_scope(wiki.stop), pytest.raises(RunCancelled):
            two.apply_identities(local)
        (typed,) = set(wiki.entities) - before
        item = client.wbi.item.get(typed)
        curator_official_name(client, item, shared.person.name)
        write_existing(item, summary="fictional curator edit")
        wiki.query_service.synchronize()

        current = two.prepare_identities()
        expected = {
            (ids[m.local_id], "new_entity"): "applied"
            for m in second.source.mentions
            if rejected_creation or not m.shared
        }
        expected[ids[shared.local_id], "assign"] = "needs_review"
        assert choice_statuses(current.review) == expected
        (assign,) = (
            p
            for p in current.review.proposals
            if p.mentions == (ids[shared.local_id],)
            and p.operation == "assign"
        )
        candidates = assign.basis["evidence"]["cohort_candidates"][
            "candidates"
        ]
        assert {c["qid"] for c in candidates} == {target.qid, typed}
        assert all(c.get("binding") for c in candidates)
        revisions = len(wiki.revisions)
        with pytest.raises(ReviewRefused):
            two.apply_identities(local)
        assert len(wiki.revisions) == revisions

        decide_open(store, current.review)
        applied = two.apply_identities(local)
        assert applied.deferred == ()
        assignments = applied.acceptance.snapshot.assignments
        assert set(ids.values()) <= set(assignments)
        assert assignments[ids[shared.local_id]].entity_id == (
            target.entity_id
        )
        registry = CreationRegistry(client)
        # the interrupted creation, first in its mention's order, has the
        # item the curator typed
        first_new, second_new = (
            registry.binding(assignments[ids[name]].entity_id).binding.qid
            for name in sorted(
                m.local_id for m in second.source.mentions if not m.shared
            )
        )
        assert first_new == typed
        assert second_new not in {typed, target.qid}


def test_the_batched_benchmark_applies_each_register_by_one_acceptance(
    tmp_path,
):
    """The benchmark's batched mode at the scale the lane measures it: a
    register's assignment and creations are applied by one operation,
    which authorizes, makes and indexes each creation and commits one
    assignment revision for all of them."""
    found = measure(BATCHED, tmp_path, batched=True)
    assert found["batched"]
    cohort = generate(BATCHED)
    applications = [
        op for op in found["operations"] if op["operation"] == "identity-apply"
    ]
    assert [op["source"] for op in applications] == [
        sheet.number for sheet in cohort.sources
    ]
    for operation, sheet in zip(applications, cohort.sources, strict=True):
        new = sum(not mention.shared for mention in sheet.mentions)
        writes = operation["writes"]
        assert writes["page:authorization"] == new
        assert writes["page:binding-index"] == new
        assert writes["page:assignment-commit"] == 1
        assert writes["item-create"] == new + len(sheet.mentions)


def test_source_change_stales_review_and_omitted_proposal_is_refreshed(
    graph, tmp_path
):
    wiki, registry, _, _, service = graph
    request = new_request(source())
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        source_now = source()
        source_now.batch.entities[0].aliases.append("Gustl")
        current = additions.prepare_cohort_additions(
            store,
            replace(request, sources=(source_now,), proposals=()),
            registry,
        )
        assert (
            current.review.projection.applications[0].status == "needs_review"
        )
        assert len(current.request.proposals) == 1


def test_creation_retry_keeps_original_approval_receipt_and_assignment(
    graph, tmp_path, monkeypatch
):
    from yizkr.pipeline import cohort_provenance

    wiki, registry, _, _, service = graph
    events = []

    @contextmanager
    def guard(*args, **kwargs):
        class Fence:
            evidence = {
                "protocol": "fictional-guard",
                "epoch": 1,
                "operation_id": "fictional",
            }

            def assert_active(self):
                events.append("check")

        events.append("begin")
        yield Fence()
        events.append("end")

    monkeypatch.setattr(additions, "protected_mutation", guard)
    monkeypatch.setattr(additions, "unique_source_qids", lambda *args: {})
    monkeypatch.setattr(
        cohort_provenance,
        "publish_cohort_assignment",
        lambda *args, **kwargs: None,
    )
    with ReviewStore(tmp_path / "review.sqlite") as store:
        request = new_request(source())
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        original = store.get_decision(prepared.review.proposals[0].id)
        apply_args = {
            "state_path": tmp_path / "guard.json",
            "operation_id": "fictional",
            "record_dir": tmp_path / "records",
        }
        result = additions.apply_cohort_additions(
            store, request, registry, **apply_args
        )
        (assignment,) = result.acceptance.snapshot.assignments.values()
        assert assignment.decision_references[0].id == original.id
        assert [p.operation for p in store.list_proposals()] == ["new_entity"]
        qid = registry.binding(assignment.entity_id).binding.qid
        entity = wiki.wbi.item.get(qid)
        entity.labels.set("en", "Gustl")
        write_existing(entity, summary="fictional rename after creation")
        refresh(wiki, service)
        writes = wiki.wbi.item.writes
        retry = additions.apply_cohort_additions(
            store, request, registry, **apply_args
        )
        assert retry.acceptance.snapshot == result.acceptance.snapshot
        assert wiki.wbi.item.writes == writes
        assert wiki.wbi.item.get(qid).labels.get("en") == "Gustl"
        assert events[0] == "begin" and events[-1] == "end"


def test_external_admission_refuses_before_creation_or_assignment_effects(
    graph, tmp_path, monkeypatch
):
    wiki, registry, _, _, _ = graph
    events = []
    guarded = False

    @contextmanager
    def guard(*args, **kwargs):
        nonlocal guarded
        guarded = True
        events.append("guard")
        try:
            yield None
        finally:
            guarded = False
            events.append("released")

    def source_check(*args):
        assert guarded
        events.append("source-check")
        return {}

    def admission():
        assert guarded
        assert events == ["guard", "source-check"]
        raise ReviewRefused("source became excluded during preparation")

    with ReviewStore(tmp_path / "review.sqlite") as store:
        request = new_request(source())
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        before = dict(wiki._recovery_pages)
        writes = wiki.wbi.item.writes
        assignments = registry.assignment_snapshot()
        monkeypatch.setattr(additions, "protected_mutation", guard)
        monkeypatch.setattr(additions, "unique_source_qids", source_check)
        with pytest.raises(ReviewRefused, match="source became excluded"):
            additions.apply_cohort_additions(
                store,
                request,
                registry,
                state_path=tmp_path / "guard.json",
                operation_id="fictional-admission",
                record_dir=tmp_path / "records",
                admit=admission,
            )
        assert events == ["guard", "source-check", "released"]
        assert not guarded
        assert wiki.wbi.item.writes == writes
        assert wiki._recovery_pages == before
        assert registry.assignment_snapshot() == assignments
        assert registry.reviewed_creation_authorizations() == ()
        assert not (tmp_path / "records").exists()


def test_refresh_preserves_original_proposal_producer(graph, tmp_path):
    _, registry, target, _, _ = graph
    from yizkr.core.provenance import ProcessRecord, StageProvenance

    producer = ProcessRecord(
        kind="fictional-cohort-adjudication",
        stages=(StageProvenance(stage="adjudicate", process="manual"),),
    )
    origin = {
        "method": "adjudicated",
        "process": "authored-fictional-decision",
        "provenance": producer.model_dump(mode="json"),
    }
    base = assignment_request(target.binding, (source(),))
    request = replace(
        base,
        proposals=(base.proposals[0].model_copy(update={"origin": origin}),),
    )
    with ReviewStore(tmp_path / "review.sqlite") as store:
        first = additions.prepare_cohort_additions(store, request, registry)
        approve(store, first)
        again = additions.prepare_cohort_additions(
            store, first.request, registry
        )
        assert again.review.proposals == first.review.proposals
        assert again.review.proposals[0].origin["proposal_origin"] == origin
        assert (
            again.review.proposals[0].origin["provenance"]
            == origin["provenance"]
        )


def test_missing_reading_cannot_accept_an_assignment(
    graph, tmp_path, monkeypatch
):
    wiki, registry, target, _, _ = graph
    request = assignment_request(
        target.binding, (replace(source(), reading=None),)
    )
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = additions.prepare_cohort_additions(store, request, registry)
        approve(store, prepared)
        current = additions.prepare_cohort_additions(store, request, registry)
        before = dict(wiki._recovery_pages)
        with pytest.raises(
            ReviewRefused, match="complete source correspondence"
        ):
            additions._approved_scope(current, None)
        assert registry.assignment_snapshot().assignments == {}
        assert wiki._recovery_pages == before


def test_creation_cannot_replace_an_accepted_identity(graph, tmp_path):
    _, registry, target, _, _ = graph
    request = assignment_request(target.binding, (source(),))
    with ReviewStore(tmp_path / "review.sqlite") as store:
        first = additions.prepare_cohort_additions(store, request, registry)
        approve(store, first)
        accepted = accept_reviewed_assignments(
            store, first.request, registry
        ).snapshot
        old = store.get_decision(first.review.proposals[0].id)
        store.decide(
            old.proposal.id,
            old.proposal.revision,
            expected_digest=old.proposal.digest,
            outcome="reject",
            actor="fictional curator",
            time="2026-01-02T12:00:00Z",
            expected_decision_revision=old.revision,
        )
        new = additions.prepare_cohort_additions(
            store, new_request(source()), registry
        )
        proposal = next(
            p for p in new.review.proposals if p.operation == "new_entity"
        )
        store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="fictional curator",
            time="2026-01-02T12:00:00Z",
        )
        current = additions.prepare_cohort_additions(
            store, new_request(source()), registry
        )
        with pytest.raises(ReviewRefused, match="cannot be reassigned"):
            additions._approved_scope(current, None)
        assert registry.assignment_snapshot() == accepted
        assert registry.reviewed_creation_authorizations() == ()


def test_existing_plain_assignment_keeps_its_origin_in_mixed_cohort(
    graph, tmp_path, monkeypatch
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from tests.unit.test_cohort_matching import decide
    from yizkr.pipeline import cohort_provenance

    _, registry, target, _, _ = graph
    first, second = source(), source("naturalisation-1952")
    with ReviewStore(tmp_path / "review.sqlite") as store:
        plain = assignment_request(target.binding, (first,))
        decide(store, plain)
        before = accept_reviewed_assignments(store, plain, registry).snapshot
        old_id, old_assignment = next(iter(before.assignments.items()))
        current = assignment_request(target.binding, (second,))
        request = replace(current, sources=(first, second))
        prepared = additions.prepare_cohort_additions(store, request, registry)
        proposal = next(
            p for p in prepared.review.proposals if p.mentions != (old_id,)
        )
        store.decide(
            proposal.id,
            proposal.revision,
            expected_digest=proposal.digest,
            outcome="approve",
            actor="fictional curator",
            time="2026-01-02T12:00:00Z",
        )
        published = []
        monkeypatch.setattr(
            additions,
            "protected_mutation",
            lambda *args, **kwargs: nullcontext(
                SimpleNamespace(evidence={}, assert_active=lambda: None)
            ),
        )
        monkeypatch.setattr(additions, "unique_source_qids", lambda *args: {})
        monkeypatch.setattr(
            cohort_provenance,
            "publish_cohort_assignment",
            lambda client, mention, **kwargs: published.append(mention),
        )
        result = additions.apply_cohort_additions(
            store,
            request,
            registry,
            state_path=tmp_path / "guard.json",
            operation_id="fictional",
            record_dir=tmp_path / "records",
        )
        assert result.acceptance.snapshot.assignments[old_id] == old_assignment
        assert published == [proposal.mentions[0]]
        assert len(result.acceptance.snapshot.assignments) == 2


def marks(prepared):
    """Each candidate of the prepared creation, by QID: whether it says that
    an assigned clustered mention represents it, or that it carries no such
    mark (absent)."""
    (proposal,) = (
        p for p in prepared.review.proposals if p.operation == "new_entity"
    )
    return {
        candidate["qid"]: candidate.get(additions.REPRESENTED, "absent")
        for candidate in proposal.basis["evidence"]["cohort_candidates"][
            "candidates"
        ]
    }


def identity(*sources):
    return IdentityMap(
        cluster_corpus(
            [Manifest(s.artifact_sha1, s.batch, DOCUMENT) for s in sources]
        )
    )


def test_map_derived_choices_mark_whether_clustering_saw_each_candidate(
    graph, tmp_path
):
    wiki, registry, target, _, service = graph
    first, second = source(), source("naturalisation-1952")
    qid = target.binding.qid

    with ReviewStore(tmp_path / "plain.sqlite") as store:
        plain = additions.prepare_cohort_additions(
            store, new_request(first), registry
        )
        assert marks(plain) == {qid: "absent"}
    with ReviewStore(tmp_path / "review.sqlite") as store:
        # The naturalisation certificate's mention is accepted as the
        # target; a map that holds it represents the target, one made
        # without that source does not.
        accepted = additions.prepare_cohort_additions(
            store, assignment_request(target.binding, (second,)), registry
        )
        approve(store, accepted)
        accept_reviewed_assignments(store, accepted.request, registry)
        unseen = prepare_cluster_proposals(
            store,
            identity(first),
            (first,),
            registry,
            increment=[first.artifact_sha1],
        )
        assert marks(unseen.prepared) == {qid: False}
        derived = prepare_cluster_proposals(
            store,
            identity(first, second),
            (first, second),
            registry,
            increment=[first.artifact_sha1],
        )
        assert [p.operation for p in derived.request.proposals] == [
            "new_entity"
        ]
        assert marks(derived.prepared) == {qid: True}
        (proposal,) = (
            p
            for p in derived.prepared.review.proposals
            if p.operation == "new_entity"
        )
        approve(store, derived.prepared)

        # Neither preparing the same choices again, as application does,
        # nor deriving them again from unchanged inputs reopens the
        # decided choice.
        for again in (
            additions.prepare_cohort_additions(
                store, derived.request, registry
            ),
            prepare_cluster_proposals(
                store,
                identity(first, second),
                (first, second),
                registry,
                increment=[first.artifact_sha1],
            ).prepared,
        ):
            assert proposal in again.review.proposals
            (application,) = (
                a
                for a in again.review.projection.applications
                if a.proposal_id == proposal.id
            )
            assert application.status == "applied"

        # A candidate that appears since is not marked until the choices
        # are derived again; the changed basis needs review either way.
        new = _person(registry, "Gustav")
        registry.index_binding(new)
        service.people = (*service.people, new)
        refresh(wiki, service)
        current = additions.prepare_cohort_additions(
            store, derived.request, registry
        )
        assert marks(current) == {qid: True, new.qid: None}
        assert proposal not in current.review.proposals


def noted_request(first):
    """The explicit creation for the source's mention, with evidence its
    caller gives."""
    (creation,) = new_request(first).proposals
    return ReviewRequest(
        sources=(first,),
        proposals=(
            creation.model_copy(
                update={
                    "evidence": {
                        "curator_note": "Gustav's birth register extract "
                        "names no existing person."
                    }
                }
            ),
        ),
    )


def derived_creation(store, registry, first):
    return prepare_cluster_proposals(
        store,
        identity(first),
        (first,),
        registry,
        increment=[first.artifact_sha1],
    ).prepared


@pytest.mark.parametrize(
    ("decided", "other"),
    [
        ("explicit", "derived"),
        ("explicit with evidence", "derived"),
        ("derived", "explicit"),
    ],
)
def test_a_decided_choice_supplied_by_the_other_route_stays_decided(
    graph, tmp_path, decided, other
):
    _, registry, target, _, _ = graph
    first = source()
    noted = noted_request(first)
    routes = {
        "explicit": lambda store: additions.prepare_cohort_additions(
            store, new_request(first), registry
        ),
        "explicit with evidence": lambda store: (
            additions.prepare_cohort_additions(store, noted, registry)
        ),
        "derived": lambda store: derived_creation(store, registry, first),
    }
    with ReviewStore(tmp_path / "review.sqlite") as store:
        prepared = routes[decided](store)
        (proposal,) = prepared.review.proposals
        # Gustav's existing item is a candidate, which a derived choice
        # marks and an explicit one does not.
        assert set(marks(prepared)) == {target.binding.qid}
        approve(store, prepared)
        # The same creation, explicit or derived from a map, keeps the
        # stored choice, its origin, the evidence its caller gave and its
        # decision.
        again = routes[other](store)
        assert again.review.proposals == (proposal,)
        (application,) = again.review.projection.applications
        assert application.status == "applied"


def test_caller_evidence_returns_a_decided_derived_choice_to_review(
    graph, tmp_path
):
    _, registry, target, _, _ = graph
    first = source()
    noted = noted_request(first)
    with ReviewStore(tmp_path / "review.sqlite") as store:
        derived = derived_creation(store, registry, first)
        (proposal,) = derived.review.proposals
        approve(store, derived)
        # A caller supplies the derived creation explicitly, with evidence
        # of its own: the choice stays derived, marks and all, and its new
        # material needs review.
        again = additions.prepare_cohort_additions(store, noted, registry)
        (revised,) = again.review.proposals
        assert revised.id == proposal.id
        assert revised.revision > proposal.revision
        (given,) = noted.proposals
        assert {
            key: revised.basis["evidence"][key] for key in given.evidence
        } == given.evidence
        assert additions.map_origin(revised.origin) == (
            additions.map_origin(proposal.origin)
        )
        assert marks(again) == marks(derived)
        assert set(marks(again)) == {target.binding.qid}
        (application,) = again.review.projection.applications
        assert application.status == "needs_review"
