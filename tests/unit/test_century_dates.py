"""Offline tests for how a century is dated (#241): centuries are counted
as Wikibase and Wikidata count them, the 19th century running from 1801 to
1900, and a claim gives a century by its first year (docs/MODELING.md,
"Uncertainty and time"). test_claims.py pins the claim schema,
test_disagreement.py the report's spans and test_staticsite.py the site's
formatter; this file follows a century from the claim through the writer,
to the value Wikibase stores and the one the query service serves, and on
to what the site shows and the span the report compares. It also pins the
rule the extraction prompts carry, and the refusal of a century given in
another count. The required lane checks the value stored and Wikibase's
own display of it (tests/fictional_integration/test_stored_shapes.py,
test_quantities_and_a_century_are_kept_as_wikibase_counts_them), and the
rest on a real query service: the report's span in
tests/fictional_integration/test_production_queries.py, and the site's
name for the value served in
tests/fictional_integration/test_static_site.py. A date before the common
era is unsupported (ADR-0034, #338), and test_unsupported_dates.py pins
its refusal.

Two helpers stand in for Wikibase here, each after its source:
MwTimeIsoFormatter names the century of a stored year ceil(year / 100),
and DateTimeValueCleaner serves a date of year precision or coarser as 1
January of its year.
"""

from __future__ import annotations

import json
import math

import pytest

from tests.fixtures.identity import write_mapped
from tests.unit.test_pipeline import (
    ARTIFACT,
    MEDIA_SHA1,
    PROPERTIES,
    RUN,
    FakeWiki,
)
from yizkr import disagreement
from yizkr.claims import ClaimBatch
from yizkr.pipeline.extract import (
    claim_schema_prompt_text,
    salvage_valid_claims,
)
from yizkr.pipeline.writer import BatchWriter
from yizkr.staticsite import format_time

CENTURY = 7


def birth(value: dict) -> dict:
    """Eugen Löbig's birth (here) as a claim citing the fictional scan."""
    return {
        "subject": {
            "kind": "local",
            "local_id": "eugen",
            "label": "Eugen Löbig",
            "instance_of": "human",
        },
        "property": "date_of_birth",
        "value": value,
        "source": {"artifact": ARTIFACT},
    }


def written(value: dict) -> dict:
    """The time datavalue the writer stores for a birth claim."""
    wiki = FakeWiki({MEDIA_SHA1: "Q23"})
    result = write_mapped(
        BatchWriter(wiki),
        ClaimBatch.model_validate(
            {"extraction_run": RUN, "claims": [birth(value)]}
        ),
    )
    person = wiki.wbi.item.get(result.created_items["eugen"])
    (statement,) = person.claims.get(PROPERTIES["date_of_birth"])
    return statement.mainsnak.datavalue["value"]


def stored_year(stored: dict) -> int:
    return int(stored["time"].lstrip("+").split("-")[0])


def wikibase_shows(stored: dict) -> str:
    """What Wikibase's English formatter shows for a stored
    century-precision time: the century ceil(year / 100)."""
    assert stored["precision"] == CENTURY
    return f"{math.ceil(stored_year(stored) / 100)}. century"


def served(stored: dict) -> str:
    """The xsd:dateTime the query service gives for a stored time of year
    precision or coarser."""
    return f"{stored_year(stored):04d}-01-01T00:00:00Z"


class TestTheRoundTrip:
    """A century from the claim to what every reader makes of it."""

    @pytest.mark.parametrize(
        ("year", "stored", "wiki", "site", "years"),
        [
            (
                1801,
                "+1801-00-00T00:00:00Z",
                "19. century",
                "19th century",
                (1801, 1900),
            ),
        ],
        ids=["19th century"],
    )
    def test_a_century_reads_alike_everywhere(
        self, year, stored, wiki, site, years
    ):
        value = written({"type": "time", "year": year, "precision": "century"})
        assert (value["time"], value["precision"]) == (stored, CENTURY)
        assert wikibase_shows(value) == wiki
        time = served(value)
        assert format_time(time, str(CENTURY)) == site
        first, last = years
        assert disagreement.period(disagreement.Time(time, CENTURY)) == (
            first * 10000,
            last * 10000 + 9999,
        )

    @pytest.mark.parametrize(
        ("year", "inside"), [(1801, True), (1900, True), (1800, False)]
    )
    def test_the_report_holds_the_years_the_wiki_counts_in_it(
        self, year, inside
    ):
        # the 19th century and a year beside it, each written, served and
        # compared: its first and last years lie inside it, 1800 does not
        def compared(value: dict) -> disagreement.Span:
            stored = written(value)
            return disagreement.period(
                disagreement.Time(served(stored), stored["precision"])
            )

        century = compared(
            {"type": "time", "year": 1801, "precision": "century"}
        )
        dated = compared({"type": "time", "year": year})
        assert disagreement.spans_nest(century, dated) is inside


class TestTheExtractionPrompts:
    """The extractor is told the count, in the schema both prompts carry."""

    def test_the_schema_gives_a_century_by_its_first_year(self):
        # the TimeValue docstring is the schema's description, which both
        # prompts embed as claim_schema_prompt_text
        schema = json.loads(claim_schema_prompt_text())
        description = " ".join(
            schema["$defs"]["TimeValue"]["description"].split()
        )
        assert (
            "Centuries are counted as Wikibase counts them: the 19th century "
            "is 1801-1900, so use its first year (19th century -> "
            "year=1801, precision=century); 1800 is in the 18th."
        ) in description
        # hundreds named by their digits are a range, never rounded to the
        # century Wikibase counts
        assert (
            "The 1800s, meaning 1800-1899, are no such century: give them as "
            "a range."
        ) in description

    def test_a_century_given_in_another_count_is_refused(self):
        # the 19th century given as 1800 names the 18th as Wikibase counts:
        # the claim is refused and reported, never written a century off
        batch, rejects = salvage_valid_claims(
            [birth({"type": "time", "year": 1800, "precision": "century"})],
            RUN,
        )
        assert batch.claims == []
        (reject,) = rejects
        assert "is not a century's first year" in reject["problems"][0]
