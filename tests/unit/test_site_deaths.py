"""The site's deaths on the person (ADR-0040 §6): a date of death of
unknown value, the "died by" dates the shared derivation gives, each
union's stated or derived end, a death's place on the timeline, the
sources of a curator's dated death event that none of its
non-deprecated, time-valued dates cites, and an unknown value on an
artifact's page.

Every example comes from the fictional universe (docs/EXAMPLES.md): the
1909 burial register's "Witwer der Cäcilie Löbig geb. Tarle", a
hypothetical "der selige Felix", and a hypothetical register that states
his death with no date.
"""

from __future__ import annotations

import re

import pytest
import yaml

from tests.unit.site_cells import source_cell
from tests.unit.test_staticsite import (
    ARTIFACTS,
    RESPONSES,
    TIMELINE,
    build,
    literal,
    property_id,
    qualifier_cells,
    time_literal,
    uri,
)
from yizkr.model.schema import read_manifest_data
from yizkr.staticsite import DATED_DEATHS_QUERY, UNDATED_DEATH, visible

E = "http://wikibase.example/entity/"


@pytest.fixture(scope="module")
def vocabulary():
    """The vocabulary as the site's tests number it from the manifest."""
    raw = yaml.safe_load(read_manifest_data())
    properties = {key: f"P{n}" for n, key in enumerate(raw["properties"], 1)}
    items = {key: f"Q{n}" for n, key in enumerate(raw["items"], 1)}
    return properties, items


GENID = {
    "type": "uri",
    "value": "http://wikibase.example/.well-known/genid/0f3c",
}

PEOPLE = [
    {
        "person": uri("Q7"),
        "personLabel": literal("Eugen Löbig"),
        "deceased": literal("true"),
        "aliases": literal(""),
    },
    {
        "person": uri("Q9"),
        "personLabel": literal("Cäcilie Löbig"),
        "deceased": literal("false"),
        "aliases": literal(""),
    },
    {
        "person": uri("Q11"),
        "personLabel": literal("Felix Löbig"),
        "deceased": literal("true"),
        "aliases": literal(""),
    },
]

# Eugen's dated death, and a death of Felix the burial register states
# without its date (hypothetically, "der selige Felix")
STATEMENTS = [
    {
        "person": uri("Q7"),
        "prop": uri(property_id("date_of_death")),
        "propLabel": literal("date of death"),
        "st": uri("s1"),
        "value": time_literal("+1909-03-16T00:00:00Z"),
        "precision": literal("11"),
        "sourceCells": literal(source_cell("r1", "Q23", "burial register")),
        "qualifierCells": literal(""),
    },
    {
        "person": uri("Q11"),
        "prop": uri(property_id("date_of_death")),
        "propLabel": literal("date of death"),
        "st": uri("s2"),
        "value": GENID,
        "sourceCells": literal(source_cell("r1", "Q23", "burial register")),
        "qualifierCells": literal(""),
    },
]


def row(kind: str, subject: str, statement: str, **cells) -> dict:
    """A row of died-by.rq, stated in the burial register (Q23)."""
    found = {
        "kind": literal(kind),
        "subject": uri(subject),
        "statement": uri(statement),
        "rank": {
            "type": "uri",
            "value": "http://wikiba.se/ontology#NormalRank",
        },
        "artifact": uri("Q23"),
    }
    for name, value in cells.items():
        found[name] = value if isinstance(value, dict) else literal(value)
    return found


# "Witwer der Cäcilie": the marriage Q40 ended by Cäcilie's death, Eugen
# widowed at his own death; the register dated by its own entry; and
# Felix's death of unknown value
DIED_BY = [
    row("end", "Q40", "d1", value=uri("Q9"), partner=uri("Q7")),
    row("end", "Q40", "d1", value=uri("Q9"), partner=uri("Q9")),
    row(
        "widowed",
        "Q7",
        "d2",
        pointInTime="1909-03-16T00:00:00Z",
        pointInTimePrecision="11",
    ),
    row(
        "inception",
        "Q23",
        "d3",
        time="1909-03-20T00:00:00Z",
        timePrecision="11",
    ),
    row("death", "Q11", "d4", value=GENID),
    row(
        "death",
        "Q7",
        "d5",
        value=time_literal("+1909-03-16T00:00:00Z"),
        time="1909-03-16T00:00:00Z",
        timePrecision="11",
    ),
]

UNIONS = [
    {
        "union": uri("Q40"),
        "unionLabel": literal("marriage of Eugen and Cäcilie Löbig"),
        "partner": uri(partner),
        "partnerLabel": literal(label),
        "endProp": uri(property_id("ended_by_death_of")),
        "end": uri("Q9"),
        "endLabel": literal("Cäcilie Löbig"),
        "endStatement": uri("d1"),
        "source": uri("Q23"),
        "sourceLabel": literal("burial register"),
    }
    for partner, label in (("Q7", "Eugen Löbig"), ("Q9", "Cäcilie Löbig"))
]


def responses(died_by=DIED_BY, unions=UNIONS, statements=STATEMENTS) -> dict:
    return {
        'BIND("death" AS ?kind)': died_by,
        "?endStatement": unions,
        **RESPONSES,
        "GROUP_CONCAT(DISTINCT ?alias": PEOPLE,
        "GROUP_CONCAT(DISTINCT ?sourceCell": statements,
        "?kind wdt:": ARTIFACTS,
    }


def page(site, qid: str) -> str:
    return (site / f"people/{qid}.html").read_text()


class TestThePersonPage:
    def test_an_unknown_value_shows_as_a_death_with_no_date(
        self, tmp_path, vocabulary
    ):
        site, summary = build(tmp_path, vocabulary, responses())
        text = page(site, "Q11")
        assert (
            "<dt>date of death</dt><dd>died (date not stated)"
            '<span class="source"><a href="../artifacts/Q23.html">'
            "burial register</a>, the artifact as a whole</span>"
            '<span class="process">curator</span></dd>' in text
        )
        # never its blank node
        assert "genid" not in text and "0f3c" not in text
        assert summary["unknown_deaths"] == 1

    def test_a_derived_date_is_labelled_as_derived(self, tmp_path, vocabulary):
        # Cäcilie, by Eugen's widowhood on 16 March 1909 (ADR-0040 §2.4)
        site, summary = build(tmp_path, vocabulary, responses())
        text = page(site, "Q9")
        assert "<dt>date of death</dt>" in text
        assert "died by 1909-03-16 (derived)" in text
        assert (
            "the date it presents the survivor as widowed, or else its own"
            in text
        )
        assert '<a href="../artifacts/Q23.html">burial register</a>' in text
        # an undated death gets its document's own date
        assert "died by 1909-03-20 (derived)" in page(site, "Q11")
        assert summary["derived_died_by"] == {
            "undated death": 1,
            "union end": 1,
        }

    def test_a_stated_end_shows_with_its_source(self, tmp_path, vocabulary):
        site, summary = build(tmp_path, vocabulary, responses())
        text = page(site, "Q7")
        assert "<h2>Unions</h2>" in text
        assert (
            "marriage of Eugen and Cäcilie Löbig with "
            '<a href="../people/Q9.html">Cäcilie Löbig</a>' in text
        )
        assert (
            'ended by the death of <a href="../people/Q9.html">Cäcilie '
            "Löbig</a>" in text
        )
        assert summary["unions"] == 1

    def test_an_unstated_end_is_derived_from_the_deaths(
        self, tmp_path, vocabulary
    ):
        # no source states how it ended: Eugen died on 16 March 1909, and
        # Cäcilie's only death is the derived one, so only "no later than"
        unstated = [
            {
                k: v
                for k, v in each.items()
                if not k.startswith(("end", "source"))
            }
            for each in UNIONS
        ]
        rows = [r for r in DIED_BY if r["kind"]["value"] != "end"]
        site, _ = build(tmp_path, vocabulary, responses(rows, unstated))
        text = page(site, "Q7")
        assert "no source states how it ended" in text
        assert "ended no later than Eugen Löbig&#x27;s death (derived)" in text


class TestTheTimeline:
    def test_an_unknown_value_with_no_dated_death_has_no_date_stated(
        self, tmp_path, vocabulary
    ):
        site, _ = build(tmp_path, vocabulary, responses())
        timeline = (site / "timeline.html").read_text()
        foot = timeline[timeline.index("<h2>No date stated</h2>") :]
        assert (
            '<a href="people/Q11.html">Felix Löbig</a>, died (date not stated)'
            in foot
        )

    def test_it_stands_beside_the_dated_death_of_the_same_person(
        self, tmp_path, vocabulary
    ):
        # a GEDCOM `1 DEAT Y` beside the register's dated death (§6)
        rows = [*DIED_BY, row("death", "Q7", "d6", value=GENID)]
        site, _ = build(tmp_path, vocabulary, responses(rows))
        timeline = (site / "timeline.html").read_text()
        dated = timeline.index("1909-03-16")
        beside = timeline.index(
            '<a href="people/Q7.html">Eugen Löbig</a>, died (date not stated)'
        )
        assert dated < beside
        assert "<h2>No date stated</h2>" in timeline
        foot = timeline[timeline.index("<h2>No date stated</h2>") :]
        assert "Q7.html" not in foot


def timeline(site) -> str:
    return (site / "timeline.html").read_text()


def entries(text: str) -> list[str]:
    return re.findall(r'<div class="entry">(.*?)</div>', text)


class TestTheTimelinesDerivedDates:
    """ADR-0040 §2.4, §2.6, §6: the timeline shows the derived "died by"
    dates, labelled as derived, with their sources, and each union's end
    by a death, stated or derived."""

    def test_a_derived_date_stands_among_its_persons_rows(
        self, tmp_path, vocabulary
    ):
        site, _ = build(tmp_path, vocabulary, responses())
        (caecilie,) = [
            e
            for e in entries(timeline(site))
            if e.startswith("1909-03-16 — ") and "people/Q9.html" in e
        ]
        assert "died by 1909-03-16 (derived)" in caecilie
        assert '<a href="artifacts/Q23.html">burial register</a>' in caecilie
        felix = [
            e for e in entries(timeline(site)) if "died by 1909-03-20" in e
        ]
        assert felix and felix[0].startswith("1909-03-20 — ")

    def test_a_stated_union_end_stands_beside_the_death(
        self, tmp_path, vocabulary
    ):
        # Cäcilie's death dated 13 December 1902 by her register
        dated = {
            **TIMELINE[0],
            "person": uri("Q9"),
            "personLabel": literal("Cäcilie Löbig"),
            "date": time_literal("+1902-12-13T00:00:00Z"),
        }
        site, _ = build(
            tmp_path,
            vocabulary,
            {**responses(), 'date of birth"@en': [dated, *TIMELINE]},
        )
        found = entries(timeline(site))
        death = next(
            i for i, e in enumerate(found) if e.startswith("1902-12-13 — ")
        )
        assert found[death + 1].startswith(
            "marriage of Eugen and Cäcilie Löbig, ended by the death of "
            '<a href="people/Q9.html">Cäcilie Löbig</a>'
        )
        assert "burial register" in found[death + 1]

    def test_a_stated_end_with_no_dated_death_has_no_date_stated(
        self, tmp_path, vocabulary
    ):
        site, _ = build(tmp_path, vocabulary, responses())
        text = timeline(site)
        foot = text[text.index("<h2>No date stated</h2>") :]
        assert "ended by the death of" in foot
        assert "ended by the death of" not in text[: text.index("<h2>No")]

    def test_a_derived_end_stands_beside_the_partners_death(
        self, tmp_path, vocabulary
    ):
        unstated = [
            {
                k: v
                for k, v in each.items()
                if not k.startswith(("end", "source"))
            }
            for each in UNIONS
        ]
        rows = [r for r in DIED_BY if r["kind"]["value"] != "end"]
        site, _ = build(tmp_path, vocabulary, responses(rows, unstated))
        found = entries(timeline(site))
        death = next(
            i
            for i, e in enumerate(found)
            if e.startswith("1909-03-16 — ") and "people/Q7.html" in e
        )
        assert found[death + 1] == (
            "marriage of Eugen and Cäcilie Löbig, ended no later than "
            '<a href="people/Q7.html">Eugen Löbig</a>&#x27;s death (derived)'
        )

    def test_a_curators_dated_death_event_is_a_death_entry(
        self, tmp_path, vocabulary
    ):
        # Felix's death a curator makes, dated by its point in time: his
        # date of death of unknown value stands beside it
        event = {
            "person": uri("Q11"),
            "personLabel": literal("Felix Löbig"),
            "eventTypes": literal("death"),
            "date": time_literal("+1931-06-01T00:00:00Z"),
            "source": uri("Q23"),
            "sourceLabel": literal("burial register"),
        }
        site, _ = build(
            tmp_path,
            vocabulary,
            {**responses(), 'date of birth"@en': [*TIMELINE, event]},
        )
        text = timeline(site)
        found = entries(text)
        dated = next(
            i for i, e in enumerate(found) if e.startswith("1931-06-01 — ")
        )
        assert "died (date not stated)" in found[dated + 1]
        assert "people/Q11.html" in found[dated + 1]
        assert (
            "No date stated" not in text
            or "Q11.html" not in text[text.index("<h2>No date stated</h2>") :]
        )

    def divorce(self, tmp_path, vocabulary, dates=None, site_of=False):
        # the Landgericht Rekau's 1957 judgment: Leopold and Agnes's
        # marriage ended by their divorce, each of whose date statements
        # (`dates`, by default one of 2 January 1957 in the court's
        # register, Q24) gives a row for each partner
        people = [
            *PEOPLE,
            *(
                {
                    "person": uri(qid),
                    "personLabel": literal(label),
                    "deceased": literal("false"),
                    "aliases": literal(""),
                }
                for qid, label in (
                    ("Q12", "Leopold Löbig"),
                    ("Q13", "Agnes Löbig"),
                )
            ),
        ]
        unions = [
            {
                "union": uri("Q41"),
                "unionLabel": literal("marriage of Leopold and Agnes Löbig"),
                "partner": uri(partner),
                "partnerLabel": literal(label),
                "endProp": uri(property_id("ended_by")),
                "end": uri("Q42"),
                "endLabel": literal("divorce of Leopold and Agnes Löbig"),
                "endStatement": uri("d9"),
                "source": uri("Q23"),
                "sourceLabel": literal("divorce judgment"),
            }
            for partner, label in (
                ("Q12", "Leopold Löbig"),
                ("Q13", "Agnes Löbig"),
            )
        ]
        if dates is None:
            dates = [("t1", "+1957-01-02T00:00:00Z", {}, "Q24")]
        date_rows = [
            {
                "union": uri("Q41"),
                "end": uri("Q42"),
                "dateStatement": uri(statement),
                "person": uri(partner),
                "personLabel": literal(label),
                "date": time_literal(stamp),
                "precision": literal(cells.pop("precision", "11")),
                "low": uri(property_id("earliest_date")),
                "high": uri(property_id("latest_date")),
                "source": uri(source),
                "sourceLabel": literal(f"court register {source}"),
                **{name: literal(value) for name, value in cells.items()},
            }
            for statement, stamp, given, source in dates
            for partner, label in (
                ("Q12", "Leopold Löbig"),
                ("Q13", "Agnes Löbig"),
            )
            for cells in [dict(given)]
        ]
        site, _ = build(
            tmp_path,
            vocabulary,
            {
                "?dateStatement": date_rows,
                **responses(unions=unions),
                "GROUP_CONCAT(DISTINCT ?alias": people,
            },
        )
        return site if site_of else timeline(site)

    def test_a_divorce_stands_at_its_date(self, tmp_path, vocabulary):
        found = entries(self.divorce(tmp_path, vocabulary))
        dated = [e for e in found if e.startswith("1957-01-02 — ")]
        assert {"Q12" if "people/Q12.html" in e else "Q13" for e in dated} == {
            "Q12",
            "Q13",
        }
        for entry in dated:
            # the union's end with its own source, then the date's
            assert (
                "marriage of Leopold and Agnes Löbig, ended by divorce of "
                'Leopold and Agnes Löbig<span class="source">'
                '<a href="artifacts/Q23.html">' in entry
            )
            assert entry.endswith(
                '; its date<span class="source">'
                '<a href="artifacts/Q24.html">court register Q24</a>'
                "</span>"
            )

    def test_every_date_statement_shows_with_its_own_uncertainty(
        self, tmp_path, vocabulary
    ):
        # two sources date the divorce, one of them twice: the court's
        # register on 2 January 1957, and a letter (Q25) "about 1957" and
        # "between 1956 and 1958"; none is picked, whatever its rank
        dates = [
            ("t1", "+1957-01-02T00:00:00Z", {}, "Q24"),
            (
                "t2",
                "+1957-01-02T00:00:00Z",
                {"circumstances": "circa"},
                "Q25",
            ),
            (
                "t3",
                "+1957-01-02T00:00:00Z",
                {
                    "earliest": "1956-01-01T00:00:00Z",
                    "earliestPrecision": "9",
                    "latest": "1958-01-01T00:00:00Z",
                    "latestPrecision": "9",
                },
                "Q25",
            ),
        ]
        found = entries(self.divorce(tmp_path, vocabulary, dates))
        dated = [e for e in found if "ended by divorce" in e]
        assert len(dated) == 6
        leopold = [e for e in dated if "people/Q12.html" in e]
        assert sum("court register Q24" in e for e in leopold) == 1
        assert sum("court register Q25" in e for e in leopold) == 2
        assert any("sourcing circumstances: circa" in e for e in leopold)
        assert any("1956" in e and "1958" in e for e in leopold)

    THREE = [
        ("t1", "+1957-01-02T00:00:00Z", {}, "Q24"),
        ("t2", "+1957-01-02T00:00:00Z", {"circumstances": "circa"}, "Q25"),
        (
            "t3",
            "+1957-01-02T00:00:00Z",
            {
                "earliest": "1956-01-01T00:00:00Z",
                "earliestPrecision": "9",
                "latest": "1958-01-01T00:00:00Z",
                "latestPrecision": "9",
            },
            "Q25",
        ),
    ]

    def test_each_bound_is_named_by_its_qualifier(self, tmp_path, vocabulary):
        found = entries(self.divorce(tmp_path, vocabulary, self.THREE))
        (ranged,) = [
            e for e in found if "people/Q12.html" in e and "1956" in e
        ]
        assert "earliest date: 1956" in ranged
        assert "latest date: 1958" in ranged

    def test_a_date_shows_at_its_stated_precision(self, tmp_path, vocabulary):
        # a source that dates the divorce to 1957 alone
        dates = [("t4", "+1957-01-01T00:00:00Z", {"precision": "9"}, "Q24")]
        found = entries(self.divorce(tmp_path, vocabulary, dates))
        dated = [e for e in found if "ended by divorce" in e]
        assert dated and all(e.startswith("1957 — ") for e in dated)
        assert not any("1957-01-01" in e for e in dated)

    def test_identical_assertions_stay_apart(self, tmp_path, vocabulary):
        # two statements of one source giving the same date
        dates = [
            ("t1", "+1957-01-02T00:00:00Z", {}, "Q24"),
            ("t5", "+1957-01-02T00:00:00Z", {}, "Q24"),
        ]
        found = entries(self.divorce(tmp_path, vocabulary, dates))
        leopold = [
            e
            for e in found
            if "people/Q12.html" in e and "ended by divorce" in e
        ]
        assert len(leopold) == 2

    def test_the_person_page_shows_every_end_date(self, tmp_path, vocabulary):
        # Leopold's and Agnes's pages give each date of the divorce, with
        # its circa, its range and its own source, apart from the end's
        site = self.divorce(tmp_path, vocabulary, self.THREE, site_of=True)
        for qid in ("Q12", "Q13"):
            text = page(site, qid)
            (unions,) = re.findall(r"<h2>Unions</h2><ul>(.*?)</ul>", text)
            assert (
                "ended by divorce of Leopold and Agnes Löbig"
                '<span class="source"><a href="../artifacts/Q23.html">'
                in unions
            )
            assert unions.count("1957-01-02") == 3
            assert "sourcing circumstances: circa" in unions
            assert "earliest date: 1956" in unions
            assert "latest date: 1958" in unions
            assert unions.count('href="../artifacts/Q25.html"') == 2
            assert unions.count('href="../artifacts/Q24.html"') == 1

    def test_the_dates_are_every_date_statement_of_the_end(self):
        from yizkr.staticsite import UNION_END_DATES_QUERY

        query = " ".join(UNION_END_DATES_QUERY.split())
        # every point in time at any rank but deprecated, never the best
        # ranked alone
        assert "?end p:{point_in_time} ?dateStatement ." in query
        assert "BestRank" not in query
        assert (
            "FILTER NOT EXISTS {{ ?dateStatement wikibase:rank "
            "wikibase:DeprecatedRank }}" in query
        )
        # each with its own bounds, circumstances and source
        for read in (
            "?lowNode wikibase:timeValue ?earliest",
            "?highNode wikibase:timeValue ?latest",
            "?dateStatement pq:{sourcing_circumstances} ?circumstance",
            "?dateStatement prov:wasDerivedFrom/pr:{stated_in} ?source",
        ):
            assert read in query, read

    def test_an_undated_divorce_has_no_date_stated(self, tmp_path, vocabulary):
        text = self.divorce(tmp_path, vocabulary, dates=[])
        foot = text[text.index("<h2>No date stated</h2>") :]
        assert foot.count("ended by divorce of Leopold and Agnes Löbig") == 2

    def test_hostile_labels_are_escaped(self, tmp_path, vocabulary):
        hostile = [
            {
                **each,
                "unionLabel": literal("<b>marriage</b> & co"),
                "partnerLabel": literal("<i>partner</i>"),
                "endLabel": literal("<i>end</i>"),
                "sourceLabel": literal("<u>source</u>"),
            }
            for each in UNIONS
        ]
        site, _ = build(tmp_path, vocabulary, responses(unions=hostile))
        for text in (timeline(site), page(site, "Q7")):
            assert "<b>" not in text and "<i>" not in text
            assert "<u>" not in text
        assert "&lt;b&gt;marriage&lt;/b&gt; &amp; co" in timeline(site)


# A death of Felix's a curator makes (Q60), dated 1 June 1931 by its point
# in time in the burial register (Q23), whose type statement or principal
# statement may cite too a register of hypothetical statements (Q26) that
# gives the death no date
FELIXS_DEATH = "Q60"
HYPOTHETICAL = "Q26"
LABELS = {"Q23": "burial register", HYPOTHETICAL: "hypothetical register"}
WIKIBASE = "http://wikiba.se/ontology#"


def dated_death(
    event: str, parts, typed=("Q23",), dating=("Q23",)
) -> list[dict]:
    """DATED_DEATHS_QUERY's rows for one dated death event: `parts` holds
    each participant statement as (the QID it names, its roles, its rank,
    the sources it is stated in), `typed` the sources its `death` type is
    stated in, and `dating` the source of each of its date statements;
    each source by its QID, labelled as LABELS labels it."""
    rows = []
    for dating_source in dating:
        for n, (value, roles, rank, cited) in enumerate(parts):
            base = {
                "event": uri(event),
                "part": uri(f"statement/{event}-{n}"),
                "partRank": {"type": "uri", "value": f"{WIKIBASE}{rank}"},
                "value": uri(value),
                "datingSource": uri(dating_source),
            }
            for role in roles or [None]:
                with_role = dict(base)
                if role is not None:
                    with_role["role"] = uri(f"role-{role}")
                    with_role["principal"] = literal(
                        "true" if role == "principal" else "false"
                    )
                for source in cited or [None]:
                    for kind in typed or [None]:
                        row = dict(with_role)
                        for name, qid in (
                            ("source", source),
                            ("typingSource", kind),
                        ):
                            if qid:
                                row[name] = uri(qid)
                                row[f"{name}Label"] = literal(LABELS[qid])
                        rows.append(row)
    return rows


def dated_row(
    event: str = FELIXS_DEATH,
    person: tuple[str, str] = ("Q11", "Felix Löbig"),
    date: str = "+1931-06-01T00:00:00Z",
    what: str | None = None,
) -> dict:
    """The person-timeline row of the death event `event` at its point in
    time, or at the start or end time `what` names, in the burial
    register."""
    row = {
        "person": uri(person[0]),
        "personLabel": literal(person[1]),
        "event": uri(event),
        "eventTypes": literal("death"),
        "date": time_literal(date),
        "source": uri("Q23"),
        "sourceLabel": literal("burial register"),
    }
    if what is not None:
        row["what"] = literal(what)
    return row


def cited(entry: str) -> list[str]:
    """The artifacts an entry links to, by QID."""
    return re.findall(r'href="(?:\.\./)?artifacts/(Q[0-9]+)\.html"', entry)


class TestACuratorsDatedDeathEvent:
    """Each source of a curator's dated death event that its type or its
    principal's statements cite and none of its non-deprecated,
    time-valued date statements does shows "died (date not stated)" beside
    the event's dated row on its principal's timeline and under the date
    of death on its principal's page; a source that dates the event shows
    with its date alone."""

    def site(self, tmp_path, vocabulary, rows, dated=None):
        site, _ = build(
            tmp_path,
            vocabulary,
            {
                "?datingSource": rows,
                **responses(),
                'date of birth"@en': [
                    *TIMELINE,
                    *([dated_row()] if dated is None else dated),
                ],
            },
        )
        return site

    def above(self, site, qid: str = "Q11") -> list[str]:
        """`qid`'s timeline entries above its "No date stated", in
        order."""
        text = timeline(site).partition("<h2>No date stated</h2>")[0]
        return [e for e in entries(text) if f"people/{qid}.html" in e]

    def foot(self, site) -> list[str]:
        return entries(timeline(site).partition("<h2>No date stated</h2>")[2])

    def deaths(self, site, qid: str = "Q11") -> list[str]:
        """The entries under the date of death on `qid`'s page."""
        (listed,) = re.findall(
            r"<dt>date of death</dt>((?:<dd>.*?</dd>)*)", page(site, qid)
        )
        return re.findall(r"<dd>(.*?)</dd>", listed)

    @pytest.mark.parametrize("on", ["type", "principal"])
    def test_a_source_that_dates_none_of_it_shows_beside_its_date(
        self, tmp_path, vocabulary, on
    ):
        # the hypothetical register on the type statement, or on the
        # principal's own, beside the burial register that dates the event
        cited_by = {
            each: ["Q23", HYPOTHETICAL] if on == each else ["Q23"]
            for each in ("type", "principal")
        }
        rows = dated_death(
            FELIXS_DEATH,
            [("Q11", ["principal"], "NormalRank", cited_by["principal"])],
            typed=cited_by["type"],
        )
        site = self.site(tmp_path, vocabulary, rows)
        # beside the event's dated row its own entry, then Felix's date of
        # death of unknown value, and nothing of his at the foot
        found = self.above(site)
        (dated,) = [
            i for i, e in enumerate(found) if e.startswith("1931-06-01 — ")
        ]
        after = found[dated + 1 :]
        assert [visible(e) for e in after] == [
            f"Felix Löbig, {UNDATED_DEATH}hypothetical register",
            f"Felix Löbig, {UNDATED_DEATH}burial register",
        ]
        assert [cited(e) for e in after] == [[HYPOTHETICAL], ["Q23"]]
        assert not [e for e in self.foot(site) if "people/Q11.html" in e]
        # on his page under the date of death, with that source alone, and
        # never the event's own date
        (entry,) = [e for e in self.deaths(site) if HYPOTHETICAL in cited(e)]
        assert visible(entry) == f"{UNDATED_DEATH}hypothetical register"
        assert cited(entry) == [HYPOTHETICAL]
        assert "1931" not in page(site, "Q11")

    @pytest.mark.parametrize(
        "sources", [["Q23"], ["Q23", HYPOTHETICAL]], ids=["one", "two"]
    )
    def test_a_source_that_dates_it_gets_no_second_entry(
        self, tmp_path, vocabulary, sources
    ):
        # each source of the type and the principal's statement states one
        # of the event's dates: the burial register, or that and a second
        # date statement in the hypothetical register
        rows = dated_death(
            FELIXS_DEATH,
            [("Q11", ["principal"], "NormalRank", sources)],
            typed=sources,
            dating=sources,
        )
        site = self.site(tmp_path, vocabulary, rows)
        found = self.above(site)
        (dated,) = [
            i for i, e in enumerate(found) if e.startswith("1931-06-01 — ")
        ]
        # Felix's date of death of unknown value alone beside it
        assert [cited(e) for e in found[dated + 1 :]] == [["Q23"]]
        # and on his page that date of death alone
        deaths = [visible(e) for e in self.deaths(site)]
        assert sum(e.startswith(UNDATED_DEATH) for e in deaths) == 1
        assert HYPOTHETICAL not in cited(timeline(site))

    def test_a_death_that_is_nobodys_own_is_shown_on_no_page(
        self, tmp_path, vocabulary
    ):
        # no role stated, and two principals, each in the hypothetical
        # register
        rows = dated_death(
            "Q61",
            [("Q11", [], "NormalRank", [HYPOTHETICAL])],
            typed=[HYPOTHETICAL],
        ) + dated_death(
            "Q62",
            [
                ("Q11", ["principal"], "NormalRank", [HYPOTHETICAL]),
                ("Q9", ["principal"], "NormalRank", [HYPOTHETICAL]),
            ],
            typed=[HYPOTHETICAL],
        )
        site = self.site(
            tmp_path,
            vocabulary,
            rows,
            dated=[dated_row("Q61"), dated_row("Q62")],
        )
        assert HYPOTHETICAL not in cited(timeline(site))
        for qid in ("Q11", "Q9"):
            assert HYPOTHETICAL not in cited(page(site, qid))

    def test_only_the_principals_own_statements_cite_it(
        self, tmp_path, vocabulary
    ):
        # in the hypothetical register: a deprecated statement of the
        # principal's own, one of his in another role, and an informant's;
        # none is a source of the death, and the informant is never shown
        # to have died
        rows = dated_death(
            FELIXS_DEATH,
            [
                ("Q11", ["principal"], "NormalRank", ["Q23"]),
                ("Q11", ["principal"], "DeprecatedRank", [HYPOTHETICAL]),
                ("Q11", ["informant"], "NormalRank", [HYPOTHETICAL]),
                ("Q9", ["informant"], "NormalRank", [HYPOTHETICAL]),
            ],
        )
        site = self.site(tmp_path, vocabulary, rows)
        assert HYPOTHETICAL not in cited(timeline(site))
        for qid in ("Q11", "Q9"):
            assert HYPOTHETICAL not in cited(page(site, qid))

    def test_no_page_and_no_entry_for_anyone_the_site_does_not_list(
        self, tmp_path, vocabulary
    ):
        # the privacy module's selection decides who has a page, and its
        # evidence alone what it releases: a death of someone it does not
        # list adds no page and no entry, even beside a row of theirs
        rows = dated_death(
            "Q61",
            [("Q799", ["principal"], "NormalRank", ["Q23"])],
            typed=[HYPOTHETICAL],
        )
        site, summary = build(
            tmp_path / "with",
            vocabulary,
            {
                "?datingSource": rows,
                **responses(),
                'date of birth"@en': [
                    *TIMELINE,
                    dated_row("Q61", ("Q799", "Q799")),
                ],
            },
        )
        assert not (site / "people/Q799.html").exists()
        assert HYPOTHETICAL not in cited(timeline(site))
        _, without = build(tmp_path / "without", vocabulary, responses())
        assert summary["privacy"] == without["privacy"]

    def test_it_stands_beside_its_own_event_row(self, tmp_path, vocabulary):
        # Eugen's date of death on 16 March 1909 comes first on his
        # timeline; a death event of his dated, hypothetically, by its
        # start time on 18 March has the entry beside its own row
        rows = dated_death(
            "Q61",
            [("Q7", ["principal"], "NormalRank", ["Q23"])],
            typed=["Q23", HYPOTHETICAL],
        )
        site = self.site(
            tmp_path,
            vocabulary,
            rows,
            dated=[
                dated_row(
                    "Q61",
                    ("Q7", "Eugen Löbig"),
                    "+1909-03-18T00:00:00Z",
                    "start time",
                )
            ],
        )
        found = self.above(site, "Q7")
        (own,) = [i for i, e in enumerate(found) if HYPOTHETICAL in cited(e)]
        assert found[own - 1].startswith("1909-03-18 — ")
        assert "death (start time)" in found[own - 1]

    def test_it_stands_beside_its_principals_row_alone(
        self, tmp_path, vocabulary
    ):
        # the event's row on the timeline of Cäcilie, an informant, too,
        # and served before Felix's, as where its death type is given
        # through a merge's redirect, which the timeline's filter of a
        # birth or a death does not follow: the entry stands beside Felix's
        # own row of the event, never beside hers
        rows = dated_death(
            FELIXS_DEATH,
            [
                ("Q11", ["principal"], "NormalRank", ["Q23"]),
                ("Q9", ["informant"], "NormalRank", ["Q23"]),
            ],
            typed=["Q23", HYPOTHETICAL],
        )
        site = self.site(
            tmp_path,
            vocabulary,
            rows,
            dated=[dated_row(person=("Q9", "Cäcilie Löbig")), dated_row()],
        )
        found = entries(timeline(site).partition("<h2>No date stated</h2>")[0])
        (own,) = [i for i, e in enumerate(found) if HYPOTHETICAL in cited(e)]
        assert own > 0
        assert found[own - 1].startswith("1931-06-01 — ")
        assert "people/Q11.html" in found[own - 1]
        assert "people/Q11.html" in found[own]

    def test_with_no_row_of_its_event_it_has_no_date_stated(
        self, tmp_path, vocabulary
    ):
        rows = dated_death(
            FELIXS_DEATH,
            [("Q11", ["principal"], "NormalRank", ["Q23"])],
            typed=["Q23", HYPOTHETICAL],
        )
        site = self.site(tmp_path, vocabulary, rows, dated=[])
        (entry,) = [e for e in self.foot(site) if HYPOTHETICAL in cited(e)]
        assert visible(entry) == (
            f"Felix Löbig, {UNDATED_DEATH}hypothetical register"
        )
        assert HYPOTHETICAL not in cited(
            timeline(site).partition("<h2>No date stated</h2>")[0]
        )

    def test_no_property_path_holds_a_variable(self):
        # SPARQL 1.1 allows no variable in a property path: the query
        # service refuses the query, and the whole build with it
        paths = re.findall(r"\S+/\S+", DATED_DEATHS_QUERY)
        assert paths
        assert [path for path in paths if "?" in path] == []


class TestAnArtifactPage:
    def test_an_unknown_value_shows_as_what_its_source_states(
        self, tmp_path, vocabulary
    ):
        assertions = [
            {
                "artifact": uri("Q23"),
                "source": uri("Q23"),
                "st": uri("s2"),
                "reference": uri("r2"),
                "subject": uri("Q11"),
                "subjectLabel": literal("Felix Löbig"),
                "propLabel": literal("date of death"),
                "value": GENID,
                "excerpt": {
                    "type": "literal",
                    "value": "der selige Felix",
                    "xml:lang": "de",
                },
            }
        ]
        site, _ = build(
            tmp_path,
            vocabulary,
            {**responses(), "?printedPage": assertions},
        )
        text = (site / "artifacts/Q23.html").read_text()
        assert "<td>died (date not stated)</td>" in text
        assert "genid" not in text


class TestAParentsKind:
    @pytest.mark.parametrize(
        ("kind", "shown"),
        [
            ("adoptive (parentage)", "parentage: adoptive (parentage)"),
            ("foster (parentage)", "parentage: foster (parentage)"),
        ],
    )
    def test_the_kind_shows_beside_the_parent(
        self, tmp_path, vocabulary, kind, shown
    ):
        # a 1950 adoption order's "Adoptivvater" (ADR-0040 §4)
        father = {
            "person": uri("Q11"),
            "prop": uri(property_id("father")),
            "propLabel": literal("father"),
            "st": uri("s9"),
            "value": uri("Q7"),
            "valueLabel": literal("Eugen Löbig"),
            "sourceCells": literal(
                source_cell("r1", "Q23", "burial register")
            ),
            "qualifierCells": literal(
                qualifier_cells(
                    ("parentage", kind, ""),
                    ("kinship_type", "Adoptivvater", ""),
                )
            ),
        }
        site, _ = build(
            tmp_path, vocabulary, responses(statements=[*STATEMENTS, father])
        )
        text = page(site, "Q11")
        assert shown in text
        assert "kinship type: Adoptivvater" in text


def release(person: str, key: str, statement: str, unknown=False) -> dict:
    """A row of the releases query: a best-rank death statement, and
    whether its value is an unknown value."""
    return {
        "person": uri(person),
        "releaseKey": literal(key),
        "statement": uri(statement),
        "unknown": literal("true" if unknown else "false"),
    }


def releases() -> list[dict]:
    """Eugen's dated death and Felix's unknown one."""
    return [
        release("Q7", "date_of_death", "s1"),
        release("Q11", "date_of_death", "s2", unknown=True),
    ]


def stated_in(statement: str, source: str, whole: str | None = None):
    """A row of the release sources query."""
    found = {"statement": uri(statement), "source": uri(source)}
    if whole:
        found["whole"] = uri(whole)
    return found


class TestThePrivacyRecord:
    """The run record's releases by cause (ADR-0040 §7), counted on the
    written graph as the site's badge decides them."""

    def record(
        self,
        tmp_path,
        vocabulary,
        people=PEOPLE,
        rows=None,
        ended=("Q9", "Q7"),
        sources=None,
        kind="certificate",
        also=None,
        artifacts=None,
    ):
        typed = vocabulary[1].get(kind, kind)
        artifacts = artifacts or [
            {**each, "kind": uri(typed)} for each in ARTIFACTS
        ]
        if also is not None:
            # a second type of each artifact, its row first or last
            second = vocabulary[1].get(also[0], also[0])
            more = [{**each, "kind": uri(second)} for each in ARTIFACTS]
            artifacts = more + artifacts if also[1] else artifacts + more
        _, summary = build(
            tmp_path,
            vocabulary,
            {
                "?releaseKey": releases() if rows is None else rows,
                # Felix's unknown date of death, in the register (Q23)
                "SELECT ?statement ?source ?whole": (
                    [stated_in("s2", "Q23")] if sources is None else sources
                ),
                # "Witwer der Cäcilie": the marriage ended by her death;
                # and, hypothetically, a second marriage ended by Eugen's
                "?named .": [{"person": uri(qid)} for qid in ended],
                **responses(),
                "GROUP_CONCAT(DISTINCT ?alias": people,
                # every artifact typed a certificate
                "?kind wdt:": artifacts,
            },
        )
        return summary["privacy"]

    def test_each_release_counts_under_its_cause(self, tmp_path, vocabulary):
        record = self.record(tmp_path, vocabulary)
        assert record["people"] == 3
        assert record["possibly_living"] == 0
        assert record["released"] == 3
        assert record["releases"] == {
            "date_of_death": 1,
            "unknown_date_of_death": 1,
            "age_at_death": 0,
            "unknown_burial_place": 0,
            "other_death_property": 0,
            "ended_by_death_of": 2,
            "death_event": 0,
            "birth_cutoff": 0,
        }
        # Cäcilie has no death statement: the union end alone releases
        # her, and Eugen has his dated one besides
        assert record["ended_by_death_of_alone"] == 1
        assert record["unknown_date_of_death_by_source"] == {"certificate": 1}
        # her bound and Felix's, both resting on the register (Q23)
        assert record["derived_by_source"] == {"certificate": 2}

    def test_a_source_of_no_stated_type(self, tmp_path, vocabulary):
        record = self.record(tmp_path, vocabulary, sources=[])
        assert record["unknown_date_of_death_by_source"] == {
            "no type stated": 1
        }

    @pytest.mark.parametrize("first", [True, False])
    def test_a_source_of_two_types_counts_under_each(
        self, tmp_path, vocabulary, first
    ):
        # the register typed a certificate and a letter, in either order
        record = self.record(tmp_path, vocabulary, also=("letter", first))
        assert record["unknown_date_of_death_by_source"] == {
            "certificate": 1,
            "letter": 1,
        }
        assert record["derived_by_source"] == {"certificate": 2, "letter": 2}

    def test_each_artifact_has_its_own_types_and_a_row_twice_counts_once(
        self, tmp_path, vocabulary
    ):
        # the register (Q23), a certificate given twice, and a letter
        # (Q24): Felix's unknown death rests on the letter, the derived
        # dates on the register
        certificate = uri(vocabulary[1]["certificate"])
        letter = uri(vocabulary[1]["letter"])
        artifacts = [
            {**ARTIFACTS[0], "kind": certificate},
            {**ARTIFACTS[0], "kind": certificate},
            {
                **ARTIFACTS[0],
                "artifact": uri("Q24"),
                "artifactLabel": literal("letter"),
                "kind": letter,
            },
        ]
        record = self.record(
            tmp_path,
            vocabulary,
            sources=[stated_in("s2", "Q24")],
            artifacts=artifacts,
        )
        assert record["unknown_date_of_death_by_source"] == {"letter": 1}
        assert record["derived_by_source"] == {"certificate": 2}

    def test_every_source_of_a_statement_and_no_other_statements(
        self, tmp_path, vocabulary
    ):
        # Felix's unknown death stated in the register (Q23) and in a
        # second, untyped document (Q29); a source row of a statement the
        # releases do not hold (s9) counts for no one
        record = self.record(
            tmp_path,
            vocabulary,
            sources=[
                stated_in("s2", "Q23"),
                stated_in("s2", "Q29"),
                stated_in("s9", "Q23"),
            ],
        )
        assert record["unknown_date_of_death_by_source"] == {
            "certificate": 1,
            "no type stated": 1,
        }

    def test_an_unrelated_statements_source_counts_for_no_one(
        self, tmp_path, vocabulary
    ):
        # only s9 has a source: Felix's s2 has none
        record = self.record(
            tmp_path, vocabulary, sources=[stated_in("s9", "Q23")]
        )
        assert record["unknown_date_of_death_by_source"] == {
            "no type stated": 1
        }

    def test_a_persons_repeated_unknown_deaths_count_once(
        self, tmp_path, vocabulary
    ):
        rows = [
            release("Q7", "date_of_death", "s1"),
            release("Q11", "date_of_death", "s2", unknown=True),
            release("Q11", "date_of_death", "s6", unknown=True),
        ]
        record = self.record(
            tmp_path,
            vocabulary,
            rows=rows,
            sources=[stated_in("s2", "Q23"), stated_in("s6", "Q23")],
        )
        assert record["releases"]["unknown_date_of_death"] == 1
        assert record["unknown_date_of_death_by_source"] == {"certificate": 1}

    def test_a_fragment_is_typed_by_its_whole(self, tmp_path, vocabulary):
        # the register's page 4 (Q30), part of the register (Q23)
        record = self.record(
            tmp_path, vocabulary, sources=[stated_in("s2", "Q30", "Q23")]
        )
        assert record["unknown_date_of_death_by_source"] == {"certificate": 1}

    def test_the_queries_return_no_value_text(self):
        from yizkr.staticsite import RELEASE_SOURCES_QUERY, RELEASES_QUERY

        # a value's own text can hold any character, which a query
        # service may fail to give back; the count needs none of it
        select = RELEASES_QUERY.split("WHERE", 1)[0]
        assert "?value" not in select
        assert "?unknown" in select
        assert "?value" not in RELEASE_SOURCES_QUERY.split("WHERE", 1)[0]
        # and no nested OPTIONAL joining a computed artifact
        assert "COALESCE" not in RELEASES_QUERY
        assert "OPTIONAL" not in RELEASES_QUERY

    @pytest.mark.parametrize(
        "marker", ["?releaseKey", "SELECT ?statement ?source ?whole"]
    )
    @pytest.mark.parametrize(
        "failure", ["refused", "timeout", "unreachable", "undecodable"]
    )
    def test_a_query_service_failure_leaves_the_site_standing(
        self, tmp_path, vocabulary, caplog, marker, failure
    ):
        import json
        import urllib.error

        from tests.unit.test_staticsite import config
        from yizkr.core.sparql import SparqlError
        from yizkr.staticsite import SiteBuilder

        given = responses()
        error = {
            "refused": SparqlError("HTTP 500: QueryEvaluationException"),
            "timeout": TimeoutError("timed out"),
            "unreachable": urllib.error.URLError("connection refused"),
            "undecodable": json.JSONDecodeError(
                "Invalid control character", "{", 0
            ),
        }[failure]

        def run(query: str):
            if marker in query:
                raise error
            for given_marker, rows in given.items():
                if given_marker in query:
                    return rows
            return []

        builder = SiteBuilder(
            config(), tmp_path / "site", run=run, vocabulary=vocabulary
        )
        summary = builder.build()
        assert summary["privacy"] is None
        assert (tmp_path / "site" / "timeline.html").is_file()
        assert "releases by cause are not counted" in caplog.text

    def test_a_release_with_no_death_evidence_is_the_birth_cutoff(
        self, tmp_path, vocabulary
    ):
        # Eugen, born 1836, with no death statement on the graph
        people = [
            {**PEOPLE[0], "deceased": literal("false")},
            *PEOPLE[1:],
        ]
        record = self.record(
            tmp_path, vocabulary, people, releases()[1:], ("Q9",)
        )
        assert record["releases"]["birth_cutoff"] == 1
        assert record["releases"]["date_of_death"] == 0
        assert record["released"] == 3

    def test_an_unknown_burial_place_and_other_properties(
        self, tmp_path, vocabulary
    ):
        rows = [
            release("Q7", "burial_place", "s3", unknown=True),
            release("Q7", "place_of_death", "s4"),
            release("Q11", "age_at_death", "s5"),
        ]
        record = self.record(tmp_path, vocabulary, rows=rows)
        assert record["releases"]["unknown_burial_place"] == 1
        assert record["releases"]["other_death_property"] == 1
        assert record["releases"]["age_at_death"] == 1

    def test_a_possibly_living_person_is_no_release(
        self, tmp_path, vocabulary
    ):
        _, summary = build(tmp_path, vocabulary, responses())
        record = summary["privacy"]
        # Cäcilie, with no union end read and no death statement
        assert record["possibly_living"] == 1
        assert record["released"] == 2
        # and the fixture's artifacts give no type
        assert record["derived_by_source"] == {"no type stated": 2}

    def test_a_class_the_manifest_does_not_hold_is_other(
        self, tmp_path, vocabulary
    ):
        record = self.record(tmp_path, vocabulary, kind="Q99999")
        assert record["unknown_date_of_death_by_source"] == {"other": 1}
