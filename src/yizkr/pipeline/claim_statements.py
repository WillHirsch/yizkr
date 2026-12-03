"""A claim as the statement the writers send, and the claims they refuse.

Serialization (ClaimSerializer) builds a claim's statement and its
reference blocks as WikibaseIntegrator objects, in the instance's
vocabulary as the caller gives it: each manifest key's property id and
item id (WikiClient.vocabulary). Every item value, a claim's or a
qualifier's, goes through the caller's `resolve`, which gives the item a
ref names. So serialization reads and writes nothing on the instance,
finds or makes no item and needs no wiki client: how a ref becomes an
item is the caller's. The map-bound writer resolves a local ref through
its identity map, finding or making the cluster's item
(yizkr.pipeline.writer.BatchWriter); the assignment writer through the
accepted assignments of the claim's roles
(yizkr.pipeline.assigned_support.prepare_support); and the place pass
resolves a vocabulary item or a QID alone
(yizkr.pipeline.places.write_link).

A statement is the claim's value as its main snak, with its qualifiers
in their order (`statement`). Its text goes in the form the instance
keeps text in (yizkr.pipeline.text_storage); an entity's type hint, the
value of a `type hint` statement, goes in the form `hint_text` gives, or
not at all (`sent_hint`). Its reference blocks are
given by name (`references`, ReferenceBlocks): the source block, `stated
in` the artifact with the claim's locators and excerpt; the process
block, `inferred from extraction run` the run item with the claim's
judgement note, if any; and, for a claim whose source states the
circumstances of its own making (`Claim.circumstance_source`), the
circumstance block, `stated in` the same artifact with the locators and
excerpt of that statement. The map-bound writer adds them to a statement
in that order (ReferenceBlocks.references); the assignment writer keeps
each apart in its support payload (yizkr.core.exact_support).

Admission refuses before anything is written. A date the project does
not support, a claim's value or a qualifier's (unsupported_dates),
refuses the whole batch, naming each claim that holds one by its claim
id and property. Otherwise a claim is refused whole, under one of
REFUSAL_REASONS, with a warning that names it by its claim id and
property and says why, quoting none of its text: a retired or reference
property, the rules of deaths and births on the person, the subject
rules, and a text the instance cannot hold as it is (pre_plan_refusals,
with subject_refusal and unnamed_entities); and an item value that is
its subject's item (self_references). The map-bound writer counts each
claim it refuses under its reason, a claim naming an entity its side
rule blocks (`side_rule`) among them; the assignment writer refuses the
claim it is applying instead (yizkr.pipeline.assignment_writes). The
writer's module docstring (yizkr.pipeline.writer) gives what a write
does with a refused claim.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from yizkr.claims import (
    MISSING_SUBJECT_EXCERPT,
    ArtifactRef,
    Claim,
    ClaimBatch,
    CoordinateValue,
    EntityRecord,
    EntityRef,
    ExternalIdValue,
    ItemValue,
    JudgementNote,
    LocalRef,
    MonolingualValue,
    QuantityValue,
    SourceReference,
    StringValue,
    TimeValue,
    UnknownValue,
    Value,
    confirmed_kind,
    load_vocabulary,
    source_support_locators,
    subject_policy,
    vital_problems,
)
from yizkr.model.schema import load_acceptance
from yizkr.pipeline.claim_naming import claim_id
from yizkr.pipeline.text_storage import (
    TEXT_LIMIT,
    WHITESPACE_RUN,
    cleaned_up,
    unknown_characters,
)
from yizkr.pipeline.text_storage import locator_text as _locator_text
from yizkr.pipeline.text_storage import stored_string as _stored_string
from yizkr.pipeline.text_storage import text_faults as _faults
from yizkr.pipeline.text_storage import unknown_fault as _unknown_fault

if TYPE_CHECKING:
    from wikibaseintegrator.models import Reference, References

# why the writer refuses a claim whole, in the order it looks for each
# (the writer's module docstring, yizkr.pipeline.writer): its property, or
# a qualifier's, is retired or a reference property; it breaks the rules
# of deaths and births on the person (claims.vital_problems); its subject
# breaks the subject rules; a text of it is one the instance cannot hold
# as it is, its own, a locator's or a mentioned entity's label; it names
# an entity the side rule blocks; an item value of it is its subject's
# item
REFUSAL_REASONS = (
    "retired_or_reference_property",
    "vital_rule",
    "subject_rule",
    "text",
    "side_rule",
    "self_reference",
)
# an item's QID, as a ref names it (self_references)
_QID = re.compile(r"Q[1-9][0-9]*")

# the item a ref names, as a QID: the caller's, for every item value a
# claim or a qualifier holds (ClaimSerializer.snak)
Resolve = Callable[[EntityRef | ArtifactRef], str]


@functools.lru_cache(maxsize=1)
def _datatypes() -> dict[str, str]:
    """Each manifest property's datatype, by key."""
    return load_vocabulary()[0]


# -- admission ---------------------------------------------------------------


def unsupported_dates(batch: ClaimBatch) -> list[str]:
    """Each date of `batch` the project does not support, a claim's value
    or a qualifier's: the claim's id and property, which part holds it
    (its value, or the qualifier by its property) and the reason
    (``TimeValue.problem``). An unknown value has no date, so it has
    none."""
    found = []
    for claim in batch.claims:
        parts = [("its value", claim.value)]
        parts.extend(
            (f"its {q.property} qualifier", q.value) for q in claim.qualifiers
        )
        for part, value in parts:
            if isinstance(value, TimeValue) and (problem := value.problem()):
                found.append(
                    f"claim {claim_id(claim)} ({claim.property}), {part}: "
                    f"{problem}"
                )
    return found


def _value_text(value) -> str | None:
    """The text of a string, external-id or monolingual text value in the
    form the writer sends it in (_stored_string); None for other values."""
    if isinstance(value, StringValue | ExternalIdValue):
        return _stored_string(value.value)
    if isinstance(value, MonolingualValue):
        return _stored_string(value.value.text)
    return None


def local_refs(claim: Claim) -> list[LocalRef]:
    """The local refs of `claim`, in the order the writer resolves them:
    its subject, its value, then its qualifiers' values."""
    refs = [claim.subject]
    if isinstance(claim.value, ItemValue):
        refs.append(claim.value.value)
    refs.extend(
        qualifier.value.value
        for qualifier in claim.qualifiers
        if isinstance(qualifier.value, ItemValue)
    )
    return [ref for ref in refs if isinstance(ref, LocalRef)]


def unnamed_entities(
    batch: ClaimBatch, records: Mapping[str, EntityRecord]
) -> dict[str, list[str]]:
    """The local ids of the entities the writer can neither find nor
    mint an item for, each with the characters Python's Unicode tables
    do not know that its label holds (unknown_characters): the
    instance may keep such a label in another form, so a re-run would
    not find the item by it. A local id's label is its manifest
    record's when it has one without an approved equivalence (one
    with an equivalence names its item by QID), and otherwise that of
    each ref to the id in the batch, any of which may be the first the
    writer resolves. `records` is the batch's manifest (entity_records)."""
    unnamed: dict[str, list[str]] = {}
    for record in records.values():
        unknown = unknown_characters(record.label)
        if unknown and not record.qid:
            unnamed[record.id] = unknown
    for claim in batch.claims:
        for ref in local_refs(claim):
            if ref.local_id not in records:
                unknown = unknown_characters(ref.label or "")
                if unknown:
                    known = unnamed.setdefault(ref.local_id, [])
                    known.extend(c for c in unknown if c not in known)
    return unnamed


def subject_refusal(
    claim: Claim,
    placed: Mapping[str, Collection[str]],
    resolved: Collection[str] = (),
    subject_kind: str | None = None,
    confirmed: str | None = None,
) -> tuple[str, str] | None:
    """Apply shared semantic policy, then explicit writer boundary checks.

    Only an eligible placed subject needs a registered artifact here. Check
    that before its excerpt, retaining the useful first refusal when both are
    missing. Required excerpts must remain nonblank after the writer's storage
    normalization; captions need no excerpt and source self-claims need none.
    """
    decision = subject_policy(
        claim, load_acceptance(), placed, subject_kind, confirmed
    )
    if decision.registration_rule and claim.subject.sha1 not in resolved:
        return (
            "no item carries its subject's media SHA-1",
            decision.registration_rule,
        )
    problem = decision.problem
    # Raw presence was checked by the shared policy. Only the writer knows
    # whether that text survives the instance's normalization.
    if (
        problem is None
        and decision.requires_excerpt
        and not _locator_text(claim.source.transcription_excerpt.text)
    ):
        problem = MISSING_SUBJECT_EXCERPT
    return (problem.message, problem.rule) if problem is not None else None


def pre_plan_refusals(
    batch: ClaimBatch,
    unnamed: Mapping[str, list[str]],
    placed: Mapping[str, Collection[str]] | None = None,
    resolved: Collection[str] = (),
) -> dict[int, tuple[str, str]]:
    """The claims of `batch` the writer refuses, by their place in the
    batch, each with its reason (REFUSAL_REASONS) and the warning that
    names it by its claim id and property and says why (the writer's
    module docstring, yizkr.pipeline.writer):

    * a claim of a property the manifest marks retired (`spouse`), which
      takes no new claim, or of a reference property (`stated_in`, the
      judgement note's), which is written only in a statement's
      references, as the claim's property or a qualifier's: validation
      refuses both, and `yizkr write` takes a batch without validating it
      (`retired_or_reference_property`);
    * a claim the rules of deaths and births on the person refuse
      (claims.vital_problems): a reference to a `birth` or
      `death` entity, which only a curator makes; an unknown value where
      it is not taken, with a bound, or with no excerpt; a death or birth
      property on a subject that is no person; `parentage` on a property
      that is no parent's or child's; a union `ended_by_death_of` someone
      who is neither of its couple; a value
      naming a person the entity manifest leaves out (`vital_rule`);
    * a subject the subject rules refuse (subject_refusal, with `placed`,
      the artifacts given as each source's placed media, and
      `resolved`, the artifact SHA-1s an item carries): an artifact
      subject on a property that takes none, a caption whose subject is
      no artifact this write is given as placed by its source, a claim of a
      placed-subject property with any other subject, a claim of a
      document-subject property whose subject is of no form it takes, and
      one about an artifact other than its source with no excerpt: the
      statement would go on the wrong item, or stand on no passage
      (`subject_rule`);
    * a claim whose own text the instance cannot hold as it is: for
      each of its texts, its value or a qualifier's, what keeps the
      instance from holding it in the form the writer sends it in
      (_faults): its length, a line break or a tab, whitespace at
      either end, a control character or a noncharacter the instance
      changes into U+FFFD, a character Python's Unicode tables do not
      know (unknown_characters);
    * a claim whose source block's page number, printed page
      number, region or excerpt holds a character Python's Unicode
      tables do not know: the instance may keep the block in another
      form, and a re-run would add it again beside the first; or one
      whose source part locator, its source's or its circumstance's,
      has any fault _faults finds, as a locator is never cut or
      cleaned up (claims.source_support_locators);
    * a claim that mentions an entity whose label keeps the writer
      from finding or minting its item (`unnamed`, from unnamed_entities).

    The last three are each a `text` refusal.

    The warning quotes none of the texts."""
    acceptance = load_acceptance()
    kinds = {entity.id: entity.kind for entity in batch.entities}
    records = {entity.id: entity for entity in batch.entities}
    vital = vital_problems(batch, acceptance)
    refusals = {}
    for index, claim in enumerate(batch.claims):
        uses = [
            ("its property", claim.property),
            *(
                (f"its {qualifier.property} qualifier", qualifier.property)
                for qualifier in claim.qualifiers
            ),
        ]
        misused = [
            f"{where} is retired and takes no claim (ADR-0036)"
            if prop in acceptance.retired
            else f"{where} is a reference property, written only in a "
            f"statement's references (ADR-0035 §4)"
            for where, prop in uses
            if prop in acceptance.retired or prop in acceptance.references
        ]
        if misused:
            refusals[index] = (
                "retired_or_reference_property",
                f"claim {claim_id(claim)} ({claim.property}) is "
                f"refused, and nothing of it is written: "
                f"{'; '.join(misused)}",
            )
            continue
        if index in vital:
            refusals[index] = (
                "vital_rule",
                f"claim {claim_id(claim)} ({claim.property}) is refused, "
                f"and nothing of it is written: "
                f"{'; '.join(p.split(': ', 1)[-1] for p in vital[index])}",
            )
            continue
        subject = claim.subject
        refusal = subject_refusal(
            claim,
            placed or {},
            resolved,
            kinds.get(subject.local_id, subject.instance_of)
            if isinstance(subject, LocalRef)
            else None,
            confirmed_kind(claim, records),
        )
        if refusal is not None:
            reason, rule = refusal
            refusals[index] = (
                "subject_rule",
                f"claim {claim_id(claim)} ({claim.property}) is "
                f"refused, and nothing of it is written: {reason} ({rule})",
            )
            continue
        texts = [("its value", claim.value)]
        texts.extend(
            (f"its {qualifier.property} qualifier", qualifier.value)
            for qualifier in claim.qualifiers
        )
        faults = [
            f"{where} {fault}"
            for where, value in texts
            for fault in _faults(_value_text(value) or "")
        ]
        source = claim.source
        locators = [
            ("its page number", source.page_number),
            ("its printed page number", source.printed_page_number),
            (
                "its region",
                source.region.as_wikibase_string() if source.region else None,
            ),
            (
                "its excerpt",
                source.transcription_excerpt.text
                if source.transcription_excerpt
                else None,
            ),
        ]
        stated = claim.circumstance_source
        if stated is not None:
            locators += [
                ("its circumstance's page number", stated.page_number),
                (
                    "its circumstance's printed page number",
                    stated.printed_page_number,
                ),
                (
                    "its circumstance's excerpt",
                    stated.transcription_excerpt.text
                    if stated.transcription_excerpt
                    else None,
                ),
            ]
        faults.extend(
            f"{where} {_unknown_fault(unknown)}"
            for where, text in locators
            if (unknown := unknown_characters(text or ""))
        )
        for supported in (source, stated):
            if supported is not None and supported.support is not None:
                faults.extend(
                    f"its source-part locator {fault}"
                    for text in source_support_locators(supported.support)
                    for fault in _faults(text)
                )
        faults.extend(
            f"it mentions entity {local_id!r}, whose label "
            f"{_unknown_fault(unnamed[local_id])}, so that no item is "
            f"found or made by it"
            for local_id in dict.fromkeys(
                ref.local_id
                for ref in local_refs(claim)
                if ref.local_id in unnamed
            )
        )
        if faults:
            refusals[index] = (
                "text",
                f"claim {claim_id(claim)} ({claim.property}) is "
                f"refused, and nothing of it is written: "
                f"{'; '.join(faults)}. A cut or any other change would "
                f"alter what the source says",
            )
    return refusals


def self_references(
    batch: ClaimBatch,
    item_of: Callable[[EntityRef | ArtifactRef], str | None],
    skip: Collection[int] = (),
) -> dict[int, str]:
    """The claims of `batch` whose item value, the claim's own or a
    qualifier's, is the item its subject resolves to, by their place in
    the batch, each with the warning that names it by its claim id and
    property and says which of its values names that item (the writer's
    module docstring, yizkr.pipeline.writer). `item_of` gives the item a
    ref resolves to, as a QID or, for a cluster of the identity map whose
    item is not found, a key of the cluster; None when it cannot tell,
    which matches nothing. The claims at the places `skip`, refused
    already, are not read."""
    found = {}
    for index, claim in enumerate(batch.claims):
        if index in skip:
            continue
        subject = item_of(claim.subject)
        if subject is None:
            continue
        values = [("its value", claim.value)]
        values.extend(
            (f"its {qualifier.property} qualifier", qualifier.value)
            for qualifier in claim.qualifiers
        )
        named = [
            where
            for where, value in values
            if isinstance(value, ItemValue) and item_of(value.value) == subject
        ]
        if named:
            shown = (
                subject
                if _QID.fullmatch(subject)
                else "its cluster's item in the identity map"
            )
            found[index] = (
                f"claim {claim_id(claim)} ({claim.property}) is refused, "
                f"and nothing of it is written: {' and '.join(named)} "
                f"{'names' if len(named) == 1 else 'name'} its subject's "
                f"item ({shown}), and no statement has its own subject as "
                f"its value (ADR-0035 §3.5)"
            )
    return found


# -- serialization -----------------------------------------------------------


def sent_note(note: JudgementNote | None) -> str:
    """A judgement note's sentence as the writer sends it in its run
    block (_locator_text), or "" when it sends no note: none is given, or
    the sentence holds nothing the instance keeps, or a character Python's
    Unicode tables do not know (unknown_characters), which the instance
    may keep in another form, so that a re-run would add the block again.
    A note left out never refuses its claim or its entity's kind; the
    map-bound writer warns of each before its first write."""
    if note is None or unknown_characters(note.text):
        return ""
    return _locator_text(note.text)


def hint_text(text: str) -> str:
    """An entity's type hint as the writers send it: in the form the
    instance keeps text in (_stored_string), each run of whitespace in it
    (WHITESPACE, a line break or a tab among them) made one space, none at
    either end, and then cleaned up as the instance cleans up a string
    value (cleaned_up). A type hint is free text, which the map-bound
    writer compares ignoring its spacing (normalized_type_hint in
    yizkr.pipeline.writer), so its spacing says nothing a writer keeps,
    and its words go as they are. The hint a writer compares with an
    item's is the one it sends, so it is the one the instance gives back,
    and a re-run finds the statement written for it. Empty when the hint
    is whitespace alone, which gives no hint."""
    return cleaned_up(WHITESPACE_RUN.sub(" ", _stored_string(text)).strip(" "))


def sent_hint(text: str) -> str:
    """An entity's type hint as the writers record it (hint_text), or ""
    when they leave the hint out: one over TEXT_LIMIT, or holding a
    character Python's Unicode tables do not know (unknown_characters),
    which the instance may keep in another form. The map-bound writer
    warns of each before its first write; claim review refuses to propose
    one (yizkr.pipeline.claim_review)."""
    hint = hint_text(text)
    if len(hint) > TEXT_LIMIT or unknown_characters(hint):
        return ""
    return hint


@dataclass(frozen=True)
class ReferenceBlocks:
    """A statement's reference blocks, by name (ClaimSerializer.references):
    its source block, its process block, which a statement written with
    no run item lacks, and its circumstance block, which only a claim
    with a `circumstance_source` has."""

    source: Reference
    process: Reference | None = None
    circumstance: Reference | None = None

    def references(self) -> References:
        """The blocks as a statement's references, in the order the
        map-bound writer adds them: source, process, circumstance, each
        that there is."""
        from wikibaseintegrator.models import References

        references = References()
        for block in (self.source, self.process, self.circumstance):
            if block is not None:
                references.add(block)
        return references


@dataclass(frozen=True)
class ClaimSerializer:
    """A claim's statement and reference blocks in the instance's
    vocabulary: `properties` and `items` give the property id and the
    item id of each manifest key, as WikiClient.vocabulary gives them."""

    properties: Mapping[str, str]
    items: Mapping[str, str]

    def snak(self, prop_key: str, value: Value, resolve: Resolve):
        """The value `value` of the property `prop_key`, a claim's or a
        qualifier's, as the WikibaseIntegrator datatype a statement takes
        as its main snak and a statement's qualifiers take as a qualifier.
        An item value is the QID `resolve` gives its ref. An unknown value
        is Wikibase's "some value", taken only on a `time` or
        `wikibase-item` property of the manifest; on any other it raises
        TypeError, as a value of no type it knows does."""
        from wikibaseintegrator.datatypes import (
            ExternalID,
            GlobeCoordinate,
            Item,
            MonolingualText,
            Quantity,
            String,
            Time,
        )

        pid = self.properties[prop_key]
        if isinstance(value, ItemValue):
            return Item(prop_nr=pid, value=resolve(value.value))
        # text, a claim's value or a qualifier's, goes in the form the
        # instance keeps it in, the form a statement is compared in
        # (_stored_string)
        if isinstance(value, StringValue):
            return String(prop_nr=pid, value=_stored_string(value.value))
        if isinstance(value, ExternalIdValue):
            return ExternalID(prop_nr=pid, value=_stored_string(value.value))
        if isinstance(value, MonolingualValue):
            return MonolingualText(
                prop_nr=pid,
                text=_stored_string(value.value.text),
                language=value.value.language,
            )
        if isinstance(value, TimeValue):
            wikibase = value.to_wikibase()
            return Time(
                prop_nr=pid,
                time=wikibase["time"],
                precision=wikibase["precision"],
                calendarmodel=wikibase["calendarmodel"],
            )
        if isinstance(value, CoordinateValue):
            return GlobeCoordinate(
                prop_nr=pid,
                latitude=value.latitude,
                longitude=value.longitude,
                precision=value.precision or 0.0001,
            )
        if isinstance(value, QuantityValue):
            return Quantity(prop_nr=pid, amount=value.to_wikibase()["amount"])
        if isinstance(value, UnknownValue):
            # Wikibase's "some value": the source states one, not which;
            # validation lets only an item or a time property
            # (burial_place, date_of_death) take it
            from wikibaseintegrator.wbi_enums import WikibaseSnakType

            unknown = {"time": Time, "wikibase-item": Item}.get(
                _datatypes().get(prop_key)
            )
            if unknown is None:
                raise TypeError(
                    f"property {prop_key!r} takes no unknown value"
                )
            return unknown(
                prop_nr=pid, snaktype=WikibaseSnakType.UNKNOWN_VALUE
            )
        raise TypeError(f"unhandled value {value!r}")

    def statement(self, claim: Claim, resolve: Resolve):
        """`claim`'s statement: its value as the main snak (snak), with
        each of its qualifiers in their order. `resolve` gives each item
        value's item, the claim's own first, then its qualifiers'. Its
        references are the caller's (references)."""
        statement = self.snak(claim.property, claim.value, resolve)
        for qualifier in claim.qualifiers:
            statement.qualifiers.add(
                self.snak(qualifier.property, qualifier.value, resolve)
            )
        return statement

    def references(
        self,
        artifact_qid: str,
        run_qid: str | None = None,
        claim: Claim | None = None,
        note: JudgementNote | None = None,
    ) -> ReferenceBlocks:
        """A statement's reference blocks (ADR-0003): its source block,
        `stated in` the artifact with the claim's locators and excerpt
        (source_block); its process block, `inferred from extraction run`
        the run item `run_qid` with the judgement note `note`, if any
        (note_snaks), only when `run_qid` is an item's QID, so a dry run's
        placeholder run item gives none; and, for a claim whose sourcing
        circumstance its source states of its own making
        (`Claim.circumstance_source`), its circumstance block, a second
        source block, `stated in` the same artifact with the locators and
        excerpt of that statement."""
        from wikibaseintegrator.datatypes import Item
        from wikibaseintegrator.models import Reference

        source = self.source_block(
            artifact_qid, claim.source if claim is not None else None
        )
        process = None
        # dry-run mints no run item; its placeholder cannot be referenced
        if run_qid is not None and re.fullmatch(r"Q[1-9]\d*", run_qid):
            process = Reference()
            process.add(
                Item(
                    prop_nr=self.properties["inferred_from_extraction_run"],
                    value=run_qid,
                )
            )
            for snak in self.note_snaks(note):
                process.add(snak)
        circumstance = None
        if claim is not None and claim.circumstance_source is not None:
            circumstance = self.source_block(
                artifact_qid, claim.circumstance_source
            )
        return ReferenceBlocks(source, process, circumstance)

    def source_block(
        self, artifact_qid: str, source: SourceReference | None = None
    ) -> Reference:
        """A statement's source block (ADR-0003): `stated in` the artifact
        with the page number, printed page number, region and excerpt
        `source` gives, if any, and a `source part locator` for each record
        of its support (claims.source_support_locators), never cut: one
        over TEXT_LIMIT raises ValueError."""
        from wikibaseintegrator.datatypes import Item, MonolingualText, String
        from wikibaseintegrator.models import Reference

        source_ref = Reference()
        source_ref.add(
            Item(prop_nr=self.properties["stated_in"], value=artifact_qid)
        )
        # the page numbers, the region and the excerpt only place the claim
        # in its source and help a reader check it there: each goes in NFC,
        # on one line, cleaned up as the instance gives it back and cut to
        # what the instance holds, never failing the write (one holding a
        # character Python's Unicode tables do not know has refused its
        # claim before: pre_plan_refusals), and one of whitespace alone is
        # left out (_locator_text)
        page = _locator_text(source.page_number or "") if source else ""
        if page:
            source_ref.add(
                String(prop_nr=self.properties["page_number"], value=page)
            )
        # the page number printed on that page, beside the physical one,
        # where the extractor read it from the transcription's record
        printed = (
            _locator_text(source.printed_page_number or "") if source else ""
        )
        if printed:
            source_ref.add(
                String(
                    prop_nr=self.properties["printed_page_number"],
                    value=printed,
                )
            )
        if source is not None and source.region:
            source_ref.add(
                String(
                    prop_nr=self.properties["relative_position_within_image"],
                    value=_locator_text(source.region.as_wikibase_string()),
                )
            )
        excerpt = source.transcription_excerpt if source else None
        text = _locator_text(excerpt.text) if excerpt else ""
        if excerpt and text:
            source_ref.add(
                MonolingualText(
                    prop_nr=self.properties["transcription_excerpt"],
                    text=text,
                    language=excerpt.language,
                )
            )
        if source is not None and source.support is not None:
            for locator in source_support_locators(source.support):
                if len(locator) > TEXT_LIMIT:
                    raise ValueError("source-part locator cannot be truncated")
                source_ref.add(
                    String(
                        prop_nr=self.properties["source_part_locator"],
                        value=locator,
                    )
                )
        return source_ref

    def note_snaks(self, note: JudgementNote | None) -> list:
        """The snaks of a judgement note in its run block: `judgement`,
        the item of its category, and `judgement_note`, its sentence as
        the writer sends a locator (_locator_text: in NFC, on one line,
        cleaned up, and cut to TEXT_LIMIT with the digest of the whole).
        None for no note, for one the writer leaves out (sent_note), and
        for one whose terms the vocabulary lacks (note_terms_missing)."""
        from wikibaseintegrator.datatypes import Item, String

        text = sent_note(note)
        if not text or self.note_terms_missing(note):
            return []
        return [
            Item(
                prop_nr=self.properties["judgement"],
                value=self.items[f"judgement_{note.category}"],
            ),
            String(prop_nr=self.properties["judgement_note"], value=text),
        ]

    def note_terms_missing(self, note: JudgementNote) -> list[str]:
        """The keys a judgement note is written with that the instance's
        vocabulary lacks: `judgement`, `judgement_note` and the item of
        its category. A note with one is left out, as a kind the
        vocabulary lacks is (the map-bound writer warns once before its
        first write)."""
        return [
            key
            for key, terms in (
                ("judgement", self.properties),
                ("judgement_note", self.properties),
                (f"judgement_{note.category}", self.items),
            )
            if key not in terms
        ]
