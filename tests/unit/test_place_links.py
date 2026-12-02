"""The containment links a place's mention record states, derived in
chunked extraction's merge as container mentions and `part_of` claims of
the document's own batch (docs/PLACES.md, "Container mentions and link
claims").

Each test runs the chunked extractor over a fictional reading with a
scripted engine, which answers the entity manifest and then the one chunk,
and reads what the extraction keeps: the batch, `coverage.json` and the
side output that lists the rows derived and the links left out. The
readings are the fictional universe's (docs/EXAMPLES.md): the 1905
marriage certificate's place of birth, written here "Fläckfeld, Kreis
Mockburg, Hesse"; the 1952 letter's sender, "Snylsjum, gemeente
Drakeradiel, Fryslân, Nederlân"; the town Rekau in the urban district of
its own name; and Mockburg-Süd, a village of Kreis Mockburg.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest

from yizkr.claims import (
    ArtifactRef,
    Claim,
    ClaimBatch,
    EntityRecord,
    SourceSupport,
)
from yizkr.pipeline import place_links
from yizkr.pipeline.anomalies import default_config, rejects_on_failure
from yizkr.pipeline.chunking import ChunkedClaimExtractor
from yizkr.pipeline.claim_review import LOCATION_REFUSALS, locate_support
from yizkr.pipeline.container_inventory import structural_id
from yizkr.pipeline.extract import ExtractionFailed
from yizkr.pipeline.review_mentions import (
    OBSERVATION_LIMITATIONS,
    observe_mentions,
)
from yizkr.pipeline.source_context import LocatedReading, SourceContext
from yizkr.pipeline.transcribe import (
    PageProvenance,
    TranscribedPage,
    Transcription,
)
from yizkr.source_structure import StructuralLocator

DOC = ArtifactRef.from_bytes(b"the 1905 marriage certificate")
CHAIN = "Fläckfeld, Kreis Mockburg, Hesse"
BORN = "geboren am 19. März 1876 zu Fläckfeld"
BIRTH = f"die Hildegard Laudler, {BORN}, Kreis Mockburg, Hesse."
CERTIFICATE = "\n".join(
    [
        "Standesamt Flörburg. Flörburg, am 15. Dezember 1905.",  # 1
        BIRTH,  # 2
    ]
)
# the bride's residence, which repeats her place of birth with its chain
RESIDENCE = f"Wohnort der Braut: {CHAIN}."
# the village of Kreis Mockburg, in a chain of its own
VILLAGE = "Mockburg-Süd, Kreis Mockburg"
CONTAINERS = (("Kreis Mockburg", CHAIN), ("Hesse", CHAIN))

# every reason a link can be left out for
VOCABULARY = {
    *place_links.REASONS,
    *OBSERVATION_LIMITATIONS,
    *LOCATION_REFUSALS,
}


class Engine:
    """A scripted engine: the entity manifest's answer, then the chunk's,
    in the order asked. It holds no conversation, so the chunk sees the
    document inline."""

    model_identifier = "fake-model"

    def __init__(self, manifest: list[dict], claims: list[dict]) -> None:
        self.answers = [
            json.dumps({"entities": manifest}),
            "\n".join([*map(json.dumps, claims), json.dumps({"done": True})]),
        ]

    def complete(self, prompt, image_paths=()):
        return self.answers.pop(0)


def ref(local_id: str) -> dict:
    return {"kind": "local", "local_id": local_id}


def claim(
    subject: str, prop: str, value: str, excerpt: str, page: str | None = None
) -> dict:
    """A claim a chunk gives, from one mention to another."""
    source = {
        "artifact": DOC.model_dump(mode="json"),
        "transcription_excerpt": {"text": excerpt, "language": "de"},
    }
    if page is not None:
        source["page_number"] = page
    return {
        "subject": ref(subject),
        "property": prop,
        "value": {"type": "item", "value": ref(value)},
        "source": source,
    }


def place(
    local_id: str,
    label: str,
    lines: list[int],
    *within: tuple[str, str],
    aliases: tuple[str, ...] = (),
) -> dict:
    """A place of the manifest, marked for extraction, with its record:
    its label as its one name, and its containers, nearest first, each a
    name and its evidence."""
    return {
        "id": local_id,
        "label": label,
        "aliases": list(aliases),
        "kind": "place",
        "mention_lines": lines,
        "structure": {
            "kind": "place",
            "names": [{"written": label}],
            "within": [
                {"name": name, "evidence": evidence}
                for name, evidence in within
            ],
        },
    }


def hildegard(line: int = 2) -> dict:
    return {
        "id": "e1",
        "label": "Hildegard Laudler",
        "kind": "human",
        "mention_lines": [line],
    }


def flackfeld(
    *within: tuple[str, str], lines=(2,), aliases: tuple[str, ...] = ()
) -> dict:
    return place("e2", "Fläckfeld", list(lines), *within, aliases=aliases)


def born(page: str | None = None) -> dict:
    """Hildegard's place of birth, Fläckfeld."""
    return claim("e1", "place_of_birth", "e2", BORN, page)


def reading(text: str = CERTIFICATE, language: str = "de") -> Transcription:
    return Transcription(
        artifact=DOC, text=text, engine="test", language=language
    )


def paged(*pages: tuple[str, str]) -> Transcription:
    """A reading of pages, each its printed number and its text, opened by
    its marker."""
    text, found = "", []
    for number, (printed, body) in enumerate(pages, start=1):
        opening = ("\n" if text else "") + f"[Page {number}]\n"
        start = len(text) + len(opening)
        text += opening + body
        found.append(
            TranscribedPage(
                page=number,
                start=start,
                end=len(text),
                printed_page=printed,
                status="transcribed",
                provenance=PageProvenance(method="text-layer", engine="t"),
            )
        )
    return Transcription(
        artifact=DOC,
        text=text,
        engine="pdf-pages:test",
        language="de",
        pages=found,
    )


def line_of(transcription: Transcription, text: str) -> int:
    """The number of the reading's line that holds `text`."""
    for number, line in enumerate(transcription.text.splitlines(), 1):
        if text in line:
            return number
    raise AssertionError(f"no line holds {text!r}")


@dataclass
class Extracted:
    """What an extraction kept: its batch, its coverage, its side output
    of derived rows (None when it wrote none) and the extractor."""

    batch: ClaimBatch
    coverage: dict
    listed: dict | None
    extractor: ChunkedClaimExtractor
    reading: Transcription

    @property
    def counts(self) -> dict:
        return self.coverage["place_links"]

    @property
    def added(self) -> list[EntityRecord]:
        ids = set(self.listed["mentions_added"]) if self.listed else set()
        return [entity for entity in self.batch.entities if entity.id in ids]

    @property
    def derived(self) -> list[Claim]:
        indices = self.listed["claims_derived"] if self.listed else []
        return [self.batch.claims[index] for index in indices]

    def links(self) -> list[tuple[str, str]]:
        """The derived claims, each by the labels of its two ends."""
        return [
            (claim.subject.label, claim.value.value.label)
            for claim in self.derived
        ]

    def reasons(self) -> list[str]:
        if self.listed is None:
            return []
        return [link["reason"] for link in self.listed["links_left_out"]]


def extract(
    tmp_path: Path,
    manifest: list[dict],
    claims: list[dict],
    transcription: Transcription | None = None,
    *,
    claimed: int = 0,
    restated: int = 0,
) -> Extracted:
    """The extraction of `manifest` and the chunk's `claims` from
    `transcription`, whose coverage must count what its side output lists
    and the links a claim of the batch already gives: `claimed` by a
    model's claim, `restated` by a claim derived from an earlier link."""
    transcription = transcription or reading()
    state = tmp_path / "state"
    extractor = ChunkedClaimExtractor(
        Engine(manifest, claims), state_dir=state
    )
    batch = extractor.extract(transcription, transcription.artifact)
    side = state / place_links.SIDE_OUTPUT
    found = Extracted(
        batch,
        json.loads((state / "coverage.json").read_text()),
        json.loads(side.read_text()) if side.exists() else None,
        extractor,
        transcription,
    )
    # every reason is one of the fixed vocabulary, and the coverage counts
    # the rows and the links the side output lists
    reasons = found.reasons()
    assert set(reasons) <= VOCABULARY
    assert found.counts == {
        "mentions_added": len(found.added),
        "claims_derived": len(found.derived),
        "links_claimed": claimed,
        "links_restated": restated,
        "links_left_out": len(reasons),
        "left_out_by_reason": dict(Counter(reasons)),
    }
    return found


def anchored(found: Extracted) -> dict[str, bool]:
    """Whether the assignment path anchors each mention of the saved
    batch, by local ID."""
    return {
        seen.local_id: seen.anchor is not None
        for seen in observe_mentions(DOC.sha1, found.batch, found.reading)
    }


def as_given(manifest: list[dict]) -> list[str]:
    """The manifest's entities as validation reads them, in JSON."""
    return [EntityRecord.model_validate(e).model_dump_json() for e in manifest]


class TestAChainWhosePlaceAloneTheModelGave:
    """The chain "Fläckfeld, Kreis Mockburg, Hesse", where the manifest
    gives Fläckfeld alone: two container mentions and two claims."""

    @pytest.fixture
    def found(self, tmp_path) -> Extracted:
        return extract(
            tmp_path, [hildegard(), flackfeld(*CONTAINERS)], [born()]
        )

    def test_each_container_becomes_a_mention(self, found):
        assert [entity.id for entity in found.added] == ["pl1", "pl2"]
        mockburg, hesse = found.added
        assert (mockburg.label, hesse.label) == ("Kreis Mockburg", "Hesse")
        for mention in found.added:
            assert mention.kind == "place" and mention.extract
            assert mention.aliases == []
            assert mention.mention_lines == [2]
            assert mention.structure.status == "toponym"
            assert [n.written for n in mention.structure.names] == [
                mention.label
            ]
        assert [c.name for c in mockburg.structure.within] == ["Hesse"]
        assert mockburg.structure.within[0].evidence == CHAIN
        assert hesse.structure.within == []

    def test_each_link_becomes_a_part_of_claim(self, found):
        assert found.links() == [
            ("Fläckfeld", "Kreis Mockburg"),
            ("Kreis Mockburg", "Hesse"),
        ]
        inner, outer = found.derived
        assert (inner.subject.local_id, inner.value.value.local_id) == (
            "e2",
            "pl1",
        )
        assert (outer.subject.local_id, outer.value.value.local_id) == (
            "pl1",
            "pl2",
        )
        for derived in found.derived:
            assert derived.property == "part_of"
            assert derived.qualifiers == []
            excerpt = derived.source.transcription_excerpt
            assert (excerpt.text, excerpt.language) == (CHAIN, "de")
            # a reading without pages: no page is cited
            assert derived.source.page_number is None
            assert derived.source.printed_page_number is None

    def test_the_assignment_path_anchors_every_place(self, found):
        assert anchored(found) == {
            "e1": True,
            "e2": True,
            "pl1": True,
            "pl2": True,
        }

    def test_claim_review_locates_each_derived_claim(self, found):
        for derived in found.derived:
            located = locate_support(derived.source, found.reading)
            assert located["physical_page"] is None

    def test_coverage_and_side_output_count_them(self, found):
        assert found.counts == {
            "mentions_added": 2,
            "claims_derived": 2,
            "links_claimed": 0,
            "links_restated": 0,
            "links_left_out": 0,
            "left_out_by_reason": {},
        }
        assert found.listed == {
            "mentions_added": ["pl1", "pl2"],
            "claims_derived": [1, 2],
            "links_left_out": [],
        }
        # the counts quote nothing
        assert "Mockburg" not in json.dumps(found.coverage)

    def test_the_rows_the_model_gave_keep_their_indices_and_bytes(
        self, found, tmp_path
    ):
        manifest = [hildegard(), flackfeld(*CONTAINERS)]
        plain = extract(
            tmp_path / "plain", [hildegard(), flackfeld()], [born()]
        )
        assert [
            entity.model_dump_json() for entity in found.batch.entities[:2]
        ] == as_given(manifest)
        assert [c.model_dump_json() for c in found.batch.claims[:1]] == [
            c.model_dump_json() for c in plain.batch.claims
        ]
        # the coverage counts the manifest's entities alone, and the
        # batch's claims, those derived among them
        assert found.coverage["entities_total"] == 2
        assert found.coverage["records"]["given"] == 1
        assert found.coverage["claims"] == 3
        assert found.coverage["entities_without_claims"] == []
        assert plain.coverage["entities_without_claims"] == ["e2"]


class TestALinkAClaimAlreadyGives:
    @pytest.mark.parametrize("prop", ["part_of", "location"])
    def test_a_model_claim_of_either_relation_gives_it(self, tmp_path, prop):
        """The model gave Fläckfeld `part_of` or `location` Kreis Mockburg:
        only the link to Hesse is derived."""
        mockburg = place("e3", "Kreis Mockburg", [2])
        found = extract(
            tmp_path,
            [hildegard(), flackfeld(*CONTAINERS), mockburg],
            [born(), claim("e2", prop, "e3", CHAIN)],
            claimed=1,
        )
        assert found.links() == [("Kreis Mockburg", "Hesse")]
        assert found.derived[0].subject.local_id == "e3"
        assert [entity.label for entity in found.added] == ["Hesse"]
        assert found.reasons() == []

    def test_two_records_that_state_one_pair_give_one_claim(self, tmp_path):
        """Fläckfeld's record and Kreis Mockburg's both put Kreis Mockburg
        in Hesse: one claim, cited by Fläckfeld's, the first."""
        own = "Kreis Mockburg, Hesse"
        found = extract(
            tmp_path,
            [
                hildegard(),
                flackfeld(*CONTAINERS),
                place("e3", "Kreis Mockburg", [2], ("Hesse", own)),
            ],
            [born()],
            restated=1,
        )
        assert found.links() == [
            ("Fläckfeld", "Kreis Mockburg"),
            ("Kreis Mockburg", "Hesse"),
        ]
        assert found.derived[1].source.transcription_excerpt.text == CHAIN
        assert [entity.label for entity in found.added] == ["Hesse"]


class TestNoBridge:
    def test_no_link_joins_the_entries_beside_one_extraction_dropped(
        self, tmp_path
    ):
        """Kreis Mockburg's evidence is not in the reading, so extraction
        drops it from the record: no link joins Fläckfeld to Hesse."""
        manifest = [
            hildegard(),
            flackfeld(
                ("Kreis Mockburg", "Fläckfeld im Kreis Mockburg"),
                ("Hesse", CHAIN),
            ),
        ]
        found = extract(tmp_path, manifest, [born()])
        assert [c.name for c in found.batch.entities[1].structure.within] == [
            "Hesse"
        ]
        assert found.derived == [] and found.added == []
        assert found.listed["links_left_out"] == [
            {
                "place": "e2",
                "field": "structure.place.within.0",
                "inner": "Fläckfeld",
                "container": "Hesse",
                "reason": place_links.ACROSS_A_DROPPED_CONTAINER,
            }
        ]
        assert len(found.batch.claims) == 1


class TestTheTie:
    def test_a_container_ties_to_the_one_place_that_bears_its_name(
        self, tmp_path
    ):
        """The 1952 letter's sender: the manifest gives Drakeradiel, with
        the alias "gemeente Drakeradiel", so the first link ends at it and
        only Fryslân and Nederlân become mentions."""
        sender = "Snylsjum, gemeente Drakeradiel, Fryslân, Nederlân"
        letter = "\n".join(["Bêste Sipkje,", "Sybren van 't Nijks", sender])
        manifest = [
            {
                "id": "e1",
                "label": "Sybren van 't Nijks",
                "kind": "human",
                "mention_lines": [2],
            },
            place(
                "e2",
                "Snylsjum",
                [3],
                ("gemeente Drakeradiel", sender),
                ("Fryslân", sender),
                ("Nederlân", sender),
            ),
            place("e3", "Drakeradiel", [3], aliases=("gemeente Drakeradiel",)),
        ]
        found = extract(
            tmp_path,
            manifest,
            [claim("e1", "residence", "e2", sender)],
            reading(letter, language="fy"),
        )
        assert [
            (c.subject.local_id, c.value.value.local_id) for c in found.derived
        ] == [("e2", "e3"), ("e3", "pl1"), ("pl1", "pl2")]
        assert [entity.label for entity in found.added] == [
            "Fryslân",
            "Nederlân",
        ]
        assert all(anchored(found).values())

    def test_a_container_only_the_place_bears_is_left_out(self, tmp_path):
        """The town Rekau within a container written "Rekau", in a batch
        that gives the urban district no entity: the only place that bears
        the name is the town itself."""
        judgment = "\n".join(
            [
                "Landgericht Rekau",
                "Das Landgericht in Rekau, Stadtkreis Rekau, hat entschieden.",
            ]
        )
        manifest = [
            {
                "id": "e1",
                "label": "Landgericht Rekau",
                "kind": "organization",
                "mention_lines": [1],
            },
            place("e2", "Rekau", [2], ("Rekau", "Rekau, Stadtkreis Rekau")),
        ]
        located = claim("e1", "location", "e2", "Das Landgericht in Rekau")
        found = extract(tmp_path, manifest, [located], reading(judgment))
        assert found.reasons() == [place_links.NAMED_ONLY_BY_THE_PLACE]
        assert found.counts["mentions_added"] == 0
        assert found.counts["claims_derived"] == 0
        # the saved batch is exactly what the merge gives without the step
        assert [e.model_dump_json() for e in found.batch.entities] == (
            as_given(manifest)
        )
        plain = extract(
            tmp_path / "plain",
            [manifest[0], place("e2", "Rekau", [2])],
            [located],
            reading(judgment),
        )
        assert [c.model_dump_json() for c in found.batch.claims] == [
            c.model_dump_json() for c in plain.batch.claims
        ]

    @pytest.mark.parametrize(
        ("bearing", "reason"),
        [
            (
                [
                    place("e3", "Kreis Mockburg", [2]),
                    place("e4", "Mockburg", [2], aliases=("Kreis Mockburg",)),
                ],
                place_links.NAMED_BY_SEVERAL,
            ),
            (
                [
                    {
                        "id": "e3",
                        "label": "Kreis Mockburg",
                        "kind": "organization",
                        "mention_lines": [2],
                    }
                ],
                place_links.NAMED_BY_ANOTHER_KIND,
            ),
        ],
        ids=["several", "another-kind"],
    )
    def test_a_container_no_one_place_bears_is_left_out(
        self, tmp_path, bearing, reason
    ):
        """No link touches it, and none bridges it."""
        found = extract(
            tmp_path, [hildegard(), flackfeld(*CONTAINERS), *bearing], [born()]
        )
        assert found.derived == [] and found.added == []
        assert found.reasons() == [reason, reason]
        assert found.counts["left_out_by_reason"] == {reason: 2}


class TestTheCitation:
    @pytest.mark.parametrize(
        ("transcription", "within", "reason"),
        [
            # another accent: the reading holds it only folded
            (
                reading(),
                ("Flackfeld, Kreis Mockburg, Hesse",) * 2,
                "excerpt_absent",
            ),
            # twice on its page
            (
                paged(("1", f"{BIRTH}\n{RESIDENCE}")),
                (CHAIN, CHAIN),
                "excerpt_repeated",
            ),
        ],
        ids=["folded", "twice-on-its-page"],
    )
    def test_evidence_claim_review_cannot_locate_is_left_out(
        self, tmp_path, transcription, within, reason
    ):
        """And the mentions it would have named are not added."""
        line = line_of(transcription, BIRTH)
        found = extract(
            tmp_path,
            [
                hildegard(line),
                flackfeld(
                    ("Kreis Mockburg", within[0]),
                    ("Hesse", within[1]),
                    lines=(line,),
                ),
            ],
            [born()],
            transcription,
        )
        assert found.derived == [] and found.added == []
        assert found.reasons() == [reason, reason]

    def test_a_reading_with_pages_cites_the_page_nearest_the_place(
        self, tmp_path
    ):
        """The chain recurs on the page before the place of birth's: each
        claim cites the place of birth's page, with its printed number,
        and claim review locates it there."""
        transcription = paged(("2", RESIDENCE), ("3", BIRTH))
        line = line_of(transcription, BIRTH)
        found = extract(
            tmp_path,
            [hildegard(line), flackfeld(*CONTAINERS, lines=(line,))],
            [born(page="2")],
            transcription,
        )
        assert len(found.derived) == 2
        for derived in found.derived:
            assert derived.source.page_number == "2"
            assert derived.source.printed_page_number == "3"
            assert (
                locate_support(derived.source, transcription)["physical_page"]
                == 2
            )
        assert [entity.mention_lines for entity in found.added] == [[line]] * 2

    def test_evidence_no_single_part_holds_leaves_the_link_out(self, tmp_path):
        """A reading whose source context attributes its first and last
        lines to two parts, and the line between them, which holds the
        chain, to none: the link is left out and the extraction is
        complete."""
        text = "\n".join(
            [f"die Hildegard Laudler, {BORN}.", CHAIN, "Kreis Mockburg"]
        )
        first, last = len(text.splitlines()[0]), text.rindex("\n") + 1

        def part(position: int) -> SourceSupport:
            locator = StructuralLocator(
                kind="page", position=position, path=f"/pages/{position}"
            )
            return SourceSupport(
                container=DOC,
                part_id=structural_id(DOC, locator),
                locator=locator,
            )

        transcription = reading(text).model_copy(
            update={
                "source_context": SourceContext(
                    container=DOC,
                    readings=[
                        LocatedReading(
                            start=0, end=first, owner=DOC, support=part(1)
                        ),
                        LocatedReading(
                            start=last,
                            end=len(text),
                            owner=DOC,
                            support=part(2),
                        ),
                    ],
                )
            }
        )
        found = extract(
            tmp_path,
            [
                hildegard(1),
                flackfeld(*CONTAINERS, lines=(1,)),
                place("e3", "Kreis Mockburg", [3]),
            ],
            [born()],
            transcription,
        )
        assert found.derived == [] and found.added == []
        assert found.reasons()[0] == place_links.SOURCE_PART_UNBOUND
        assert found.extractor.incomplete_reasons == []
        assert not (tmp_path / "state" / "rejects.json").exists()
        assert len(found.batch.claims) == 1


class TestAnchoring:
    def test_an_inner_alias_holding_the_container_adds_no_mention(
        self, tmp_path
    ):
        """Fläckfeld's alias "Fläckfeld, Kreis Mockburg" holds the
        container's name where its chain names it, so a mention there would
        share its occurrence: none is added, and Fläckfeld keeps its anchor.
        Mockburg-Süd's chain, on the next line, gains its own."""
        transcription = reading(f"{CERTIFICATE}\n{VILLAGE}.")
        found = extract(
            tmp_path,
            [
                hildegard(),
                flackfeld(*CONTAINERS, aliases=("Fläckfeld, Kreis Mockburg",)),
                place("e3", "Mockburg-Süd", [3], ("Kreis Mockburg", VILLAGE)),
            ],
            [born()],
            transcription,
        )
        assert found.reasons() == ["shared_source_occurrence"] * 2
        assert found.links() == [("Mockburg-Süd", "Kreis Mockburg")]
        assert [entity.mention_lines for entity in found.added] == [[3]]
        assert all(anchored(found).values())

    def test_an_inner_place_the_check_does_not_anchor_gives_no_claim(
        self, tmp_path
    ):
        """Fläckfeld has no mention lines: its link is left out, and the
        link further up, between two mentions anchored, is still derived."""
        found = extract(
            tmp_path, [hildegard(), flackfeld(*CONTAINERS, lines=())], [born()]
        )
        assert found.reasons() == ["missing_or_noncontiguous_mention_lines"]
        assert found.links() == [("Kreis Mockburg", "Hesse")]

    def test_a_container_mention_whose_every_link_is_left_out_is_not_added(
        self, tmp_path
    ):
        manifest = [
            hildegard(),
            flackfeld(("Kreis Mockburg", CHAIN), lines=()),
        ]
        found = extract(tmp_path, manifest, [born()])
        assert found.reasons() == ["missing_or_noncontiguous_mention_lines"]
        assert found.counts["mentions_added"] == 0
        assert found.listed["mentions_added"] == []
        assert [e.model_dump_json() for e in found.batch.entities] == (
            as_given(manifest)
        )


class TestOneMentionForAName:
    def test_a_document_naming_a_container_in_two_chains_gains_one_mention(
        self, tmp_path
    ):
        transcription = reading(f"{CERTIFICATE}\n{VILLAGE}.")
        found = extract(
            tmp_path,
            [
                hildegard(),
                flackfeld(*CONTAINERS),
                place("e3", "Mockburg-Süd", [3], ("Kreis Mockburg", VILLAGE)),
            ],
            [born()],
            transcription,
        )
        assert [entity.label for entity in found.added] == [
            "Kreis Mockburg",
            "Hesse",
        ]
        assert found.links() == [
            ("Fläckfeld", "Kreis Mockburg"),
            ("Kreis Mockburg", "Hesse"),
            ("Mockburg-Süd", "Kreis Mockburg"),
        ]
        assert found.derived[2].value.value.local_id == "pl1"
        assert found.derived[2].source.transcription_excerpt.text == VILLAGE


class TestAFailedOrEmptyExtraction:
    """The step derives nothing that decides whether an extraction failed
    or held no claim: that is the model's answers' alone."""

    MANIFEST = [hildegard(), flackfeld(*CONTAINERS)]

    def test_every_chunk_claim_rejected_still_fails(self, tmp_path):
        """And the anomaly checks count its claims as unusable, as they
        do for the same document whose record states no container."""
        # places of birth given as bare strings: schema rejects
        rejected = [
            born() | {"value": {"type": "item", "value": name}}
            for name in ("Fläckfeld", "Kreis Mockburg", "Hesse", "Flörburg")
        ]
        failures, findings = [], []
        for manifest in (self.MANIFEST, [hildegard(), flackfeld()]):
            state = tmp_path / str(len(failures))
            extractor = ChunkedClaimExtractor(
                Engine(manifest, rejected), state_dir=state
            )
            with pytest.raises(ExtractionFailed) as failed:
                extractor.extract(reading(), DOC)
            failures.append(str(failed.value))
            findings.append(
                rejects_on_failure(
                    default_config(), f"ExtractionFailed: {failed.value}"
                )
            )
            # no view: none of the extraction's side outputs is written
            assert not (state / "coverage.json").exists()
            assert not (state / place_links.SIDE_OUTPUT).exists()
        assert failures[0] == failures[1]
        assert findings[0] is not None
        assert findings[0] == findings[1]

    def test_a_chunk_that_answered_with_no_claim_keeps_its_reason(
        self, tmp_path
    ):
        found = extract(tmp_path, self.MANIFEST, [])
        assert found.links() == [
            ("Fläckfeld", "Kreis Mockburg"),
            ("Kreis Mockburg", "Hesse"),
        ]
        assert len(found.batch.claims) == 2
        plain = extract(tmp_path / "plain", [hildegard(), flackfeld()], [])
        assert plain.batch.claims == []
        assert found.extractor.attention == plain.extractor.attention != []


class TestTheTiers:
    def test_every_manifest_coverage_gives_the_counts(self, tmp_path):
        found = extract(tmp_path, [hildegard()], [])
        assert found.counts == {
            "mentions_added": 0,
            "claims_derived": 0,
            "links_claimed": 0,
            "links_restated": 0,
            "links_left_out": 0,
            "left_out_by_reason": {},
        }
        assert found.listed is None

    def test_the_line_range_tier_gives_none(self, tmp_path):
        """A manifest refused twice: the line-range tier makes no records."""
        # on this tier a chunk names each mention by its label
        labelled = born()
        labelled["subject"]["label"] = "Hildegard Laudler"
        labelled["value"]["value"]["label"] = "Fläckfeld"
        engine = Engine([], [labelled])
        engine.answers = [
            "{}",
            "{}",
            json.dumps(
                {
                    "units": [
                        {
                            "id": "u1",
                            "label": "the certificate",
                            "first_line": 1,
                            "last_line": 2,
                        }
                    ]
                }
            ),
            *engine.answers[1:],
        ]
        state = tmp_path / "state"
        extractor = ChunkedClaimExtractor(engine, state_dir=state)
        extractor.extract(reading(), DOC)
        coverage = json.loads((state / "coverage.json").read_text())
        assert extractor.used_fallback_manifest
        assert "place_links" not in coverage
        assert not (state / place_links.SIDE_OUTPUT).exists()
