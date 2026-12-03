"""A claim as the statement and reference blocks the instance receives.

The JSON yizkr.pipeline.claim_statements builds for claims of the
fictional universe (docs/EXAMPLES.md), written out: one claim of each
value type a claim or a qualifier takes, and the source, process and
circumstance blocks of a claim with a judgement note whose source states
the circumstances of its own making. The serializer is given a made-up
vocabulary and a resolver of its own; no wiki client exists here.
"""

from __future__ import annotations

import hashlib

import pytest

from yizkr.claims import Claim, LocalRef, UnknownValue, VocabRef
from yizkr.pipeline.claim_statements import ClaimSerializer

# a vocabulary of made-up ids, by manifest key
PROPERTIES = {
    "stated_in": "P1",
    "page_number": "P2",
    "printed_page_number": "P3",
    "relative_position_within_image": "P4",
    "transcription_excerpt": "P5",
    "source_part_locator": "P6",
    "inferred_from_extraction_run": "P7",
    "judgement": "P8",
    "judgement_note": "P9",
    "residence": "P10",
    "referred_to_as": "P11",
    "perspective": "P12",
    "sourcing_circumstances": "P13",
    "date_of_death": "P14",
    "age_at_death": "P15",
    "burial_place": "P16",
    "point_in_time": "P17",
    "number_of_children": "P18",
    "whg_place_id": "P19",
    "coordinate_location": "P20",
}
ITEMS = {"machine_assisted": "Q30", "judgement_other": "Q31"}
SERIALIZER = ClaimSerializer(PROPERTIES, ITEMS)
# the items the claims' local refs name, as a writer resolves them
QIDS = {
    "eugen": "Q101",
    "caecilie": "Q102",
    "sebastian": "Q103",
    "klara": "Q104",
    "floerburg": "Q105",
    "floerburg-cemetery": "Q106",
    "brunnenring-35": "Q107",
}
# the items of the sources the claims cite, and of the run that read them
BURIAL_REGISTER = "Q201"
BOOKLET = "Q202"
RUN = "Q300"
GREGORIAN = "http://www.wikidata.org/entity/Q1985727"
EARTH = "http://www.wikidata.org/entity/Q2"
# the passages of the 2011 booklet: the heading of the letter it
# translates on its physical page 6, printed page 4, and its page 2's
# word on how its translations were made
HEADING = "Flörburg, Brunnenring 35, 28 July 1939"
TRANSLATIONS = (
    "All translations in this booklet were done with translation software"
)
NOTE = "the heading's address read as where its writer lived"


def resolve(ref) -> str:
    if isinstance(ref, VocabRef):
        return ITEMS[ref.key]
    return QIDS[ref.local_id]


def local(key: str, label: str, kind: str) -> dict:
    return {
        "kind": "local",
        "local_id": key,
        "label": label,
        "instance_of": kind,
    }


EUGEN = local("eugen", "Eugen Löbig", "human")
SEBASTIAN = local("sebastian", "Sebastian Löbig", "human")
FLOERBURG = local("floerburg", "Flörburg", "place")
CEMETERY = local("floerburg-cemetery", "Friedhof Flörburg", "cemetery")
BRUNNENRING = local("brunnenring-35", "Brunnenring 35", "address")


def cited(key: str, excerpt: str, language: str = "de", **locators) -> dict:
    """A source of the universe, by its key, and the passage cited."""
    return {
        "artifact": {
            "kind": "artifact",
            "sha1": hashlib.sha1(key.encode()).hexdigest(),
        },
        "transcription_excerpt": {"text": excerpt, "language": language},
        **locators,
    }


def claim(subject: dict, prop: str, value: dict, source: dict, **more):
    return Claim.model_validate(
        {
            "subject": subject,
            "property": prop,
            "value": value,
            "source": source,
            **more,
        }
    )


def day(year: int, month: int, day: int) -> dict:
    return {"type": "time", "year": year, "month": month, "day": day}


def item(pid: str, qid: str) -> dict:
    return {
        "snaktype": "value",
        "property": pid,
        "datatype": "wikibase-item",
        "datavalue": {
            "value": {
                "entity-type": "item",
                "numeric-id": int(qid[1:]),
                "id": qid,
            },
            "type": "wikibase-entityid",
        },
    }


def dated(pid: str, stamp: str) -> dict:
    """A day of the Gregorian calendar."""
    return {
        "snaktype": "value",
        "property": pid,
        "datatype": "time",
        "datavalue": {
            "value": {
                "time": stamp,
                "before": 0,
                "after": 0,
                "precision": 11,
                "timezone": 0,
                "calendarmodel": GREGORIAN,
            },
            "type": "time",
        },
    }


def string(pid: str, text: str) -> dict:
    return {
        "snaktype": "value",
        "property": pid,
        "datatype": "string",
        "datavalue": {"value": text, "type": "string"},
    }


def monolingual(pid: str, text: str, language: str) -> dict:
    return {
        "snaktype": "value",
        "property": pid,
        "datatype": "monolingualtext",
        "datavalue": {
            "value": {"text": text, "language": language},
            "type": "monolingualtext",
        },
    }


def statement(mainsnak: dict, *qualifiers: dict) -> dict:
    found: dict[str, list] = {}
    for snak in qualifiers:
        found.setdefault(snak["property"], []).append(snak)
    shown = {"qualifiers": found, "qualifiers-order": []} if found else {}
    return {
        "mainsnak": mainsnak,
        "type": "statement",
        "rank": "normal",
        **shown,
    }


def block(*snaks: dict) -> dict:
    found: dict[str, list] = {}
    for snak in snaks:
        found.setdefault(snak["property"], []).append(snak)
    return {"snaks": found, "snaks-order": []}


BURIED = cited("burial-register-1909", "Beerdigt: 20. März 1909")

# each value type, a claim's and a qualifier's, and the statement it is
CASES = {
    # the cemetery, with the day of the burial as a time qualifier
    "item": (
        claim(
            EUGEN,
            "burial_place",
            {"type": "item", "value": CEMETERY},
            BURIED,
            qualifiers=[
                {"property": "point_in_time", "value": day(1909, 3, 20)}
            ],
        ),
        statement(item("P16", "Q106"), dated("P17", "+1909-03-20T00:00:00Z")),
    ),
    "string": (
        claim(
            EUGEN,
            "age_at_death",
            {"type": "string", "value": "73 Jahre"},
            cited("burial-register-1909", "Alter: 73 Jahre"),
        ),
        statement(string("P15", "73 Jahre")),
    ),
    # a gazetteer that keys the town by its name: the universe gives none
    "external id": (
        claim(
            FLOERBURG,
            "whg_place_id",
            {"type": "external-id", "value": "flörburg"},
            cited("gazetteer", "Flörburg"),
        ),
        statement(
            {
                "snaktype": "value",
                "property": "P19",
                "datatype": "external-id",
                "datavalue": {"value": "flörburg", "type": "string"},
            }
        ),
    ),
    # her father's pet name for her, given decomposed and sent in NFC,
    # from his view: an item qualifier
    "monolingual text": (
        claim(
            local("klara", "Klara Löbig", "human"),
            "referred_to_as",
            {
                "type": "monolingual",
                "value": {"text": "Pünktchen", "language": "de"},
            },
            cited("postcard-1938", "Liebes Pünktchen!"),
            qualifiers=[
                {
                    "property": "perspective",
                    "value": {"type": "item", "value": SEBASTIAN},
                }
            ],
        ),
        statement(monolingual("P11", "Pünktchen", "de"), item("P12", "Q103")),
    ),
    "time": (
        claim(
            EUGEN,
            "date_of_death",
            day(1909, 3, 16),
            cited("burial-register-1909", "Gestorben: 16. März 1909"),
        ),
        statement(dated("P14", "+1909-03-16T00:00:00Z")),
    ),
    # arbitrary round values: the universe gives no coordinates
    "coordinate": (
        claim(
            FLOERBURG,
            "coordinate_location",
            {"type": "coordinate", "latitude": 50.0, "longitude": 9.0},
            cited("gazetteer", "Flörburg"),
        ),
        statement(
            {
                "snaktype": "value",
                "property": "P20",
                "datatype": "globe-coordinate",
                "datavalue": {
                    "value": {
                        "latitude": 50.0,
                        "longitude": 9.0,
                        "altitude": None,
                        "precision": 0.0001,
                        "globe": EARTH,
                    },
                    "type": "globecoordinate",
                },
            }
        ),
    ),
    "quantity": (
        claim(
            EUGEN,
            "number_of_children",
            {"type": "quantity", "amount": 3},
            cited("family-tree-1984", "Their children", "en"),
        ),
        statement(
            {
                "snaktype": "value",
                "property": "P18",
                "datatype": "quantity",
                "datavalue": {
                    "value": {"amount": "+3", "unit": "1"},
                    "type": "quantity",
                },
            }
        ),
    ),
    # his late wife, whose death the certificate states without its date
    "unknown time": (
        claim(
            local("caecilie", "Cäcilie Löbig", "human"),
            "date_of_death",
            {"type": "unknown"},
            cited(
                "marriage-cert-1905",
                "dessen verstorbener Ehefrau Cäcilie geborene Tarle",
            ),
        ),
        statement(
            {"snaktype": "somevalue", "property": "P14", "datatype": "time"}
        ),
    ),
    "unknown item": (
        claim(EUGEN, "burial_place", {"type": "unknown"}, BURIED),
        statement(
            {
                "snaktype": "somevalue",
                "property": "P16",
                "datatype": "wikibase-item",
            }
        ),
    ),
}


@pytest.mark.parametrize("value", list(CASES))
def test_each_value_type_is_the_statement_written_out(value):
    given, expected = CASES[value]
    assert SERIALIZER.statement(given, resolve).get_json() == expected


def test_an_unknown_value_of_a_property_that_takes_none_is_refused():
    with pytest.raises(TypeError):
        SERIALIZER.snak("age_at_death", UnknownValue(), resolve)


# where Sebastian lived, read from the heading of his letter, which the
# booklet translates with software, with the extractor's note on that
# reading
RESIDENCE = claim(
    SEBASTIAN,
    "residence",
    {"type": "item", "value": BRUNNENRING},
    cited(
        "family-booklet-2011",
        HEADING,
        "en",
        page_number="6",
        printed_page_number="4",
    ),
    qualifiers=[
        {"property": "point_in_time", "value": day(1939, 7, 28)},
        {
            "property": "sourcing_circumstances",
            "value": {
                "type": "item",
                "value": {"kind": "vocab", "key": "machine_assisted"},
            },
        },
    ],
    circumstance_source=cited(
        "family-booklet-2011", TRANSLATIONS, "en", page_number="2"
    ),
    note={"category": "other", "text": NOTE},
)
SOURCE = block(
    item("P1", BOOKLET),
    string("P2", "6"),
    string("P3", "4"),
    monolingual("P5", HEADING, "en"),
)
PROCESS = block(item("P7", RUN), item("P8", "Q31"), string("P9", NOTE))
CIRCUMSTANCE = block(
    item("P1", BOOKLET),
    string("P2", "2"),
    monolingual("P5", TRANSLATIONS, "en"),
)


def test_only_the_callers_resolver_gives_an_item_value_its_item():
    """Its item values, the claim's then its qualifiers', in their order,
    and nothing else, go to the resolver."""
    asked = []

    def recording(ref):
        asked.append(ref)
        return "Q999"

    written = SERIALIZER.statement(RESIDENCE, recording).get_json()
    assert asked == [LocalRef(**BRUNNENRING), VocabRef(key="machine_assisted")]
    assert written == statement(
        item("P10", "Q999"),
        dated("P17", "+1939-07-28T00:00:00Z"),
        item("P13", "Q999"),
    )


def test_a_claim_s_blocks_are_given_by_name():
    blocks = SERIALIZER.references(
        BOOKLET, RUN, claim=RESIDENCE, note=RESIDENCE.note
    )
    assert blocks.source.get_json() == SOURCE
    assert blocks.process.get_json() == PROCESS
    assert blocks.circumstance.get_json() == CIRCUMSTANCE


def test_a_statement_s_references_are_source_process_circumstance():
    blocks = SERIALIZER.references(
        BOOKLET, RUN, claim=RESIDENCE, note=RESIDENCE.note
    )
    assert blocks.references().get_json() == [SOURCE, PROCESS, CIRCUMSTANCE]


@pytest.mark.parametrize("run", [None, "(dry run)"])
def test_no_run_item_gives_no_process_block(run):
    """A curated claim is written with no run item, and a dry run's
    placeholder is no item."""
    blocks = SERIALIZER.references(
        BOOKLET, run, claim=RESIDENCE, note=RESIDENCE.note
    )
    assert blocks.process is None
    assert blocks.references().get_json() == [SOURCE, CIRCUMSTANCE]


def test_a_claim_without_a_circumstance_has_no_circumstance_block():
    given, _ = CASES["item"]
    blocks = SERIALIZER.references(BURIAL_REGISTER, RUN, claim=given)
    assert blocks.circumstance is None
    assert blocks.references().get_json() == [
        block(
            item("P1", BURIAL_REGISTER),
            monolingual("P5", "Beerdigt: 20. März 1909", "de"),
        ),
        block(item("P7", RUN)),
    ]


def test_a_note_whose_terms_the_vocabulary_lacks_is_left_out():
    lacking = ClaimSerializer(PROPERTIES, {})
    blocks = lacking.references(
        BOOKLET, RUN, claim=RESIDENCE, note=RESIDENCE.note
    )
    assert blocks.process.get_json() == block(item("P7", RUN))
    assert lacking.note_terms_missing(RESIDENCE.note) == ["judgement_other"]
