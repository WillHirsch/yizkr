"""The containment links a place's mention record states, derived as claims
of its own batch (docs/PLACES.md, "Container mentions and link claims").

Chunked extraction's merge (`ChunkedClaimExtractor._merge`) calls `derive`
once the model's claims and records are validated, and before the reading's
preparation marks and the excerpt audit, so that each row derived here is
marked and audited as a model's row is. The step asks no model.

It reads the record of each place the manifest marks for extraction, in the
batch's order of entities, and ties each `within` entry to the one place
mention of the batch, other than the place itself, whose label or an alias
bears the container's name, compared by the keys clustering compares place
names by (`clustering.part_keys`). Where no mention bears it, it adds one
from the record. Each adjacent link of the chain whose ends are tied and
anchored, as the assignment path anchors a mention
(`review_mentions.observe_mentions`), and that no claim of the batch already
gives, becomes a `part_of` claim with no time, cited by the container's
evidence, where claim review's location check would locate it
(`claim_review.locate_support`). Every other link is left out and counted by
its reason. No derived row is ever a reject, so the step neither marks an
extraction incomplete nor rescues one.
"""

from __future__ import annotations

import bisect
import functools
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from yizkr.claims import (
    Claim,
    ClaimBatch,
    Container,
    EntityRecord,
    ItemValue,
    LocalRef,
    PlaceName,
    PlaceStructure,
)
from yizkr.core.verbatim import Transcript
from yizkr.pipeline.clustering import part_keys
from yizkr.pipeline.review_mentions import observe_mentions
from yizkr.pipeline.transcribe import Transcription

# The step's own reasons for leaving a link out. Every other reason it gives
# is one of review_mentions.OBSERVATION_LIMITATIONS, for an end the
# assignment path would not anchor, or claim_review.LOCATION_REFUSALS, for a
# citation claim review would not locate, so the three tuples together are
# the one vocabulary a link left out is counted by.
#
# several entities of the batch bear the container's name
NAMED_BY_SEVERAL = "container_named_by_several"
# the one entity that bears it is no place
NAMED_BY_ANOTHER_KIND = "container_named_by_another_kind"
# only the place whose record states the chain bears it
NAMED_ONLY_BY_THE_PLACE = "container_named_only_by_the_place"
# the link would join the entries on either side of one that extraction
# dropped from the record (claims.drop_containers)
ACROSS_A_DROPPED_CONTAINER = "across_a_dropped_container"
# no single source part holds its evidence (source_context
# .bind_source_support)
SOURCE_PART_UNBOUND = "source_part_unbound"
# the claim fails validation against the manifest (extract
# .salvage_valid_claims)
CLAIM_REJECTED = "claim_rejected"
REASONS = (
    NAMED_BY_SEVERAL,
    NAMED_BY_ANOTHER_KIND,
    NAMED_ONLY_BY_THE_PLACE,
    ACROSS_A_DROPPED_CONTAINER,
    SOURCE_PART_UNBOUND,
    CLAIM_REJECTED,
)

# the extraction's side output listing what the step derived and left out
SIDE_OUTPUT = "place_links.json"

# what became of a link a claim of the batch already gives (derive): a
# model's claim, or one derived from an earlier link
_CLAIMED = object()
_RESTATED = object()

# The checks a derived claim passes before it is located, as the merge puts
# a model claim through them: given the claim as a dict and the batch's
# entities with the mentions added so far, the claim as validated, or the
# reason (SOURCE_PART_UNBOUND, CLAIM_REJECTED) it is left out.
Admit = Callable[[dict, list[EntityRecord]], Claim | str]


@dataclass(frozen=True)
class Derivation:
    """What `derive` made of a batch: the batch with the rows it derived
    (the batch it was given, unchanged, where it derived none); the local
    IDs of the mentions it added and the indices of the claims it derived in
    that batch; the links a model claim of the batch already gives
    (`claimed`), those whose pair of mentions a claim derived from an earlier
    link already gives (`restated`), and each link left out, with the place
    whose record states it, the link's container in that record (its field
    path), the names of its two ends and its reason."""

    batch: ClaimBatch
    mentions: tuple[str, ...]
    claims: tuple[int, ...]
    claimed: int
    restated: int
    left_out: tuple[dict, ...]

    def counts(self) -> dict:
        """The counts `coverage.json` gives, which quote nothing."""
        return {
            "mentions_added": len(self.mentions),
            "claims_derived": len(self.claims),
            "links_claimed": self.claimed,
            "links_restated": self.restated,
            "links_left_out": len(self.left_out),
            "left_out_by_reason": dict(
                sorted(
                    Counter(link["reason"] for link in self.left_out).items()
                )
            ),
        }

    def side_output(self) -> dict | None:
        """The local side output (SIDE_OUTPUT), which names the places and
        containers of the links left out; None where there is nothing to
        list."""
        if not (self.mentions or self.claims or self.left_out):
            return None
        return {
            "mentions_added": list(self.mentions),
            "claims_derived": list(self.claims),
            "links_left_out": list(self.left_out),
        }


def derive(
    batch: ClaimBatch,
    transcription: Transcription,
    containers: Sequence[Mapping],
    admit: Admit,
    *,
    reserved: Collection[str] = (),
) -> Derivation:
    """The links the records of `batch` state, derived as its claims, with
    the container mentions they name, from `transcription`, the reading the
    batch was extracted from. `containers` is the merge's container audit
    (claims.drop_containers), which places each entry extraction dropped in
    its chain as stated; `admit` puts a derived claim through the checks a
    model claim passes (Admit); `reserved` holds local IDs no added mention
    may take beside the batch's own.

    The places the manifest marks for extraction are read in the batch's
    order of entities. Each `within` entry of a place's record is tied:

    - to the entity of the batch, other than the place itself, whose label
      or an alias shares a key of `clustering.part_keys` with the
      container's name, when exactly one does and it is a place. Where
      several do (NAMED_BY_SEVERAL), where the one that does is no place
      (NAMED_BY_ANOTHER_KIND), or where only the place itself does
      (NAMED_ONLY_BY_THE_PLACE), the entry is left out;
    - where no entity bears the name, to a place mention the step adds:
      labelled by the container's name as written, marked for extraction,
      with a `toponym` record whose one written name is that name and
      whose `within` is the rest of the chain, and with the lines of the
      entry's evidence at its occurrence nearest the place's mention lines
      (_Reading.mention_lines). It is added only where `observe_mentions`
      anchors it and still anchors every mention it anchored without it;
      otherwise the entry is left out under the limitation
      `observe_mentions` gives the mention, or a mention it no longer
      anchors. An added mention bears its name for every later entry of
      the batch.

    Each adjacent link of the chain (the place and its first container,
    each container and the next), nearest first, is then:

    - left out where it would join the entries on either side of one the
      audit records as dropped (ACROSS_A_DROPPED_CONTAINER), and where an
      end was left out, under that end's reason, so that no link bridges
      a container left out;
    - counted as claimed where a model claim of the batch already puts its
      inner mention `part_of` or `location` its container's, whatever time
      that claim gives, and as restated where a claim derived from an
      earlier link gives that pair;
    - left out where `observe_mentions` does not anchor an end, under that
      end's limitation;
    - otherwise derived as a `part_of` claim from the inner mention to the
      container's, with no qualifier, its excerpt the container's evidence
      in the reading's language, and, in a reading with pages, the page of
      the evidence's literal occurrence nearest the place's mention lines,
      where `admit` passes it and `claim_review.locate_support` locates it;
      else left out under the reason either gives.

    A derived claim follows the batch's claims, in the order derived. An
    added mention that no derived claim names is not added; those that are
    follow the batch's entities, in the order added, with fresh local IDs
    in that order (`pl1`, `pl2`...). The batch's own entities and claims keep
    their order and bytes."""
    # claim_review imports this module's importer, chunking, through
    # assignment_stages, review_stages and text_stages
    from yizkr.pipeline.claim_review import ClaimRefused, locate_support

    stating = [
        place
        for place in batch.entities
        if place.extract
        and place.kind == "place"
        and isinstance(place.structure, PlaceStructure)
        and place.structure.within
    ]
    if not stating:
        return Derivation(batch, (), (), 0, 0, ())
    reading = _Reading(transcription)
    entities = list(batch.entities)
    by_id = {entity.id: entity for entity in entities}
    taken = set(by_id) | set(reserved)
    limits = _limitations(batch, entities, transcription)
    given = {pair for claim in batch.claims if (pair := _pair(claim))}
    added: list[EntityRecord] = []
    derived: list[tuple[Claim, str, str]] = []
    pairs: set[tuple[str, str]] = set()
    claimed = restated = 0
    left_out: list[dict] = []

    def tie(
        place: EntityRecord, record: PlaceStructure, index: int
    ) -> tuple[str | None, str | None]:
        """(the mention the record's entry `index` is tied to, or None; the
        reason it is left out, or None)."""
        entry = record.within[index]
        keys = part_keys(entry.name)
        bearing = [
            entity
            for entity in entities
            if entity.id != place.id and _bears(entity, keys)
        ]
        if len(bearing) > 1:
            return None, NAMED_BY_SEVERAL
        if bearing:
            if bearing[0].kind != "place":
                return None, NAMED_BY_ANOTHER_KIND
            return bearing[0].id, None
        if _bears(place, keys):
            return None, NAMED_ONLY_BY_THE_PLACE
        mention = EntityRecord(
            id=_fresh(f"pl{len(added) + 1}", taken),
            label=entry.name,
            kind="place",
            mention_lines=reading.mention_lines(
                entry.evidence, place.mention_lines
            ),
            structure=PlaceStructure(
                status="toponym",
                names=[PlaceName(written=entry.name)],
                within=record.within[index + 1 :],
            ),
        )
        # whether a mention anchors in its own lines does not depend on the
        # others, and only one whose lines meet the added one's can share
        # its occurrence, so the trial observes those alone beside it
        lines = set(mention.mention_lines)
        nearby = [e for e in entities if lines & set(e.mention_lines)]
        trial = _limitations(batch, [*nearby, mention], transcription)
        lost = [
            trial[entity.id]
            for entity in nearby
            if limits[entity.id] is None and trial[entity.id] is not None
        ]
        if trial[mention.id] is not None or lost:
            return None, trial[mention.id] or lost[0]
        entities.append(mention)
        by_id[mention.id] = mention
        taken.add(mention.id)
        added.append(mention)
        limits[mention.id] = None
        return mention.id, None

    def link(
        place: EntityRecord, entry: Container, inner: str, outer: str
    ) -> Claim | str | object:
        """The claim derived for the link of `place`'s record from the
        tied mention `inner` to the entry's tied mention `outer`; or
        _CLAIMED, _RESTATED, or the reason it is left out."""
        if (inner, outer) in given:
            return _CLAIMED
        if (inner, outer) in pairs:
            return _RESTATED
        if limit := limits[inner] or limits[outer]:
            return limit
        claim = _claim(
            by_id[inner],
            by_id[outer],
            entry,
            reading,
            place.mention_lines,
            transcription,
        )
        admitted = admit(claim, list(entities))
        if isinstance(admitted, str):
            return admitted
        try:
            locate_support(admitted.source, transcription)
        except ClaimRefused as exc:
            return exc.code
        return admitted

    for place in stating:
        record = place.structure
        across = _across_dropped(place.id, len(record.within), containers)
        ends = [(place.id, None)] + [
            tie(place, record, index) for index in range(len(record.within))
        ]
        names = [place.label, *record.containers()]
        for index, entry in enumerate(record.within):
            (inner, inner_why), (outer, outer_why) = ends[index : index + 2]
            reason = (
                ACROSS_A_DROPPED_CONTAINER
                if across[index]
                else inner_why or outer_why
            )
            if reason is None:
                found = link(place, entry, inner, outer)
                if found is _CLAIMED:
                    claimed += 1
                    continue
                if found is _RESTATED:
                    restated += 1
                    continue
                if isinstance(found, Claim):
                    derived.append((found, inner, outer))
                    pairs.add((inner, outer))
                    continue
                reason = found
            left_out.append(
                {
                    "place": place.id,
                    "field": f"structure.place.within.{index}",
                    "inner": names[index],
                    "container": entry.name,
                    "reason": reason,
                }
            )

    if not derived:
        return Derivation(batch, (), (), claimed, restated, tuple(left_out))
    named = {end for _, inner, outer in derived for end in (inner, outer)}
    final = {entity.id for entity in batch.entities} | set(reserved)
    renamed: dict[str, str] = {}
    for mention in added:
        if mention.id in named:
            renamed[mention.id] = _fresh(f"pl{len(renamed) + 1}", final)
            final.add(renamed[mention.id])
    mentions = [
        mention.model_copy(update={"id": renamed[mention.id]})
        for mention in added
        if mention.id in renamed
    ]
    claims = [_renamed(claim, renamed) for claim, _, _ in derived]
    first = len(batch.claims)
    return Derivation(
        batch.model_copy(
            update={
                "entities": [*batch.entities, *mentions],
                "claims": [*batch.claims, *claims],
            }
        ),
        tuple(renamed.values()),
        tuple(range(first, first + len(claims))),
        claimed,
        restated,
        tuple(left_out),
    )


class _Reading:
    """Where a passage lies in a reading: its occurrences, each with its
    lines, numbered as `text.splitlines` numbers them, and its page."""

    def __init__(self, transcription: Transcription) -> None:
        self.text = transcription.text
        self.pages = transcription.pages or ()
        self.starts: list[int] = []
        offset = 0
        for line in self.text.splitlines(keepends=True):
            self.starts.append(offset)
            offset += len(line)

    def nearest(
        self, passage: str | None, lines: Iterable[int]
    ) -> tuple[int, int] | None:
        """The literal occurrence of `passage` nearest `lines`, as its
        offsets, the first of those equally near; None where the reading
        holds none."""
        found: list[tuple[int, int]] = []
        start = self.text.find(passage) if passage else -1
        while start >= 0:
            found.append((start, start + len(passage)))
            start = self.text.find(passage, start + 1)
        numbers = list(lines)
        return min(
            found,
            key=lambda occurrence: _distance(self._lines(occurrence), numbers),
            default=None,
        )

    def mention_lines(
        self, passage: str | None, lines: Iterable[int]
    ) -> list[int]:
        """The lines of `passage` at its literal occurrence nearest `lines`
        (`nearest`), which a claim citing it cites; where the reading holds
        it only as core.verbatim compares an excerpt with it (another case
        or accent, a line break for a space), at that occurrence nearest
        them; none where it holds it neither way."""
        numbers = list(lines)
        occurrence = self.nearest(passage, numbers)
        if occurrence is not None:
            return self._lines(occurrence)
        spans = self._transcript.spans(passage) if passage else []
        if not spans:
            return []
        first, last = min(
            spans,
            key=lambda span: _distance(range(span[0], span[1] + 1), numbers),
        )
        return list(range(first, last + 1))

    def page(self, occurrence: tuple[int, int] | None) -> int | None:
        """The physical number of the page an occurrence lies on, or
        None."""
        if occurrence is None:
            return None
        start, end = occurrence
        return next(
            (
                page.page
                for page in self.pages
                if page.start <= start and end <= page.end
            ),
            None,
        )

    @functools.cached_property
    def _transcript(self) -> Transcript:
        return Transcript(self.text)

    def _lines(self, occurrence: tuple[int, int]) -> list[int]:
        first = bisect.bisect_right(self.starts, occurrence[0])
        last = bisect.bisect_right(self.starts, occurrence[1] - 1)
        return list(range(first, last + 1))


def _distance(spanned: Sequence[int], lines: Sequence[int]) -> int:
    """How many lines lie between the lines an occurrence spans and the
    nearest of `lines`: 0 where they meet, and for no `lines`."""
    first, last = spanned[0], spanned[-1]
    return min(
        (max(first - number, number - last, 0) for number in lines),
        default=0,
    )


def _limitations(
    batch: ClaimBatch,
    entities: list[EntityRecord],
    transcription: Transcription,
) -> dict[str, str | None]:
    """Each mention's limitation as `observe_mentions` observes `entities`
    as the batch's, by local ID: None for a mention it anchors. Anchoring
    reads the mentions alone, not the claims."""
    observed = observe_mentions(
        transcription.artifact.sha1,
        batch.model_copy(update={"entities": entities, "claims": []}),
        transcription,
    )
    return {
        found.local_id: None
        if found.anchor is not None
        else found.limitations[0]
        for found in observed
    }


def _bears(entity: EntityRecord, keys: frozenset[str]) -> bool:
    """Whether the entity's label or an alias shares one of `keys`."""
    return any(
        keys & part_keys(name) for name in (entity.label, *entity.aliases)
    )


def _pair(claim: Claim) -> tuple[str, str] | None:
    """(inner, container) of a claim that puts one mention `part_of` or
    `location` another, or None."""
    if (
        claim.property in ("part_of", "location")
        and isinstance(claim.subject, LocalRef)
        and isinstance(claim.value, ItemValue)
        and isinstance(claim.value.value, LocalRef)
    ):
        return claim.subject.local_id, claim.value.value.local_id
    return None


def _across_dropped(
    place: str, count: int, containers: Sequence[Mapping]
) -> list[bool]:
    """For each of the `count` entries a place's record keeps, whether an
    entry the container audit records as dropped stood between it and the
    entry, or the place, before it in the chain as stated. The audit holds
    each place's entries in their order in that chain."""
    across = [False] * count
    kept = 0
    dropped = False
    for found in containers:
        if found.get("entity") != place:
            continue
        if found.get("reason") is not None:
            dropped = True
            continue
        if kept < count:
            across[kept] = dropped
        kept += 1
        dropped = False
    return across


def _fresh(candidate: str, taken: Collection[str]) -> str:
    """`candidate`, or, where it is taken, the first of `candidate-2`,
    `candidate-3`... that is not."""
    local_id, number = candidate, 1
    while local_id in taken:
        number += 1
        local_id = f"{candidate}-{number}"
    return local_id


def _ref(entity: EntityRecord) -> dict:
    return {
        "kind": "local",
        "local_id": entity.id,
        "label": entity.label,
        "instance_of": entity.kind,
    }


def _claim(
    inner: EntityRecord,
    outer: EntityRecord,
    entry: Container,
    reading: _Reading,
    lines: Iterable[int],
    transcription: Transcription,
) -> dict:
    """The `part_of` claim from `inner` to `outer`, cited by the entry's
    evidence in the reading's language and, in a reading with pages, by the
    page of its literal occurrence nearest `lines`."""
    source: dict = {
        "artifact": transcription.artifact.model_dump(mode="json"),
        "transcription_excerpt": {
            "text": entry.evidence,
            "language": transcription.language,
        },
    }
    page = reading.page(reading.nearest(entry.evidence, lines))
    if page is not None:
        source["page_number"] = str(page)
    return {
        "subject": _ref(inner),
        "property": "part_of",
        "value": {"type": "item", "value": _ref(outer)},
        "source": source,
    }


def _renamed(claim: Claim, ids: Mapping[str, str]) -> Claim:
    """A derived claim, whose subject and value are local refs (_claim),
    with their local IDs renamed by `ids`."""
    subject, value = claim.subject, claim.value
    ref = value.value
    return claim.model_copy(
        update={
            "subject": subject.model_copy(
                update={
                    "local_id": ids.get(subject.local_id, subject.local_id)
                }
            ),
            "value": value.model_copy(
                update={
                    "value": ref.model_copy(
                        update={
                            "local_id": ids.get(ref.local_id, ref.local_id)
                        }
                    )
                }
            ),
        }
    )
