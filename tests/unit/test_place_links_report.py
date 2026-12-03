"""The run report's section on the container mentions and link claims
extraction derived from the place records (yizkr.pipeline.place_links),
and the run diff's figures of it.

Each test writes a small run directory as the scratch driver leaves it,
holding only what the report reads: run.json's plan, each completed
stage's event, and each document's state and views. The chunked extractor
makes each extraction with a scripted engine, and writes its batch,
coverage and side output as a run's extraction does; the critic makes
each critique from a scripted answer, kept as the driver keeps it. A
coverage the extractor writes on another path (an empty container's) or
wrote before it counted the links is written as it was written. The
readings come from the example universe (docs/EXAMPLES.md): the 1905
marriage certificate's place of birth, written here "Fläckfeld, Kreis
Mockburg, Hesse", and the town Rekau in the urban district of its own
name.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from yizkr.claims import ArtifactRef, ClaimBatch
from yizkr.pipeline import place_links, report, rundiff
from yizkr.pipeline.chunking import ChunkedClaimExtractor
from yizkr.pipeline.critique import run_critique
from yizkr.pipeline.transcribe import Transcription

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)
RUN = {
    "model_identifier": "fictional-model",
    "pipeline_version": "0.1.0",
    "started_at": "2026-12-02T09:00:00Z",
}
CHAIN = "Fläckfeld, Kreis Mockburg, Hesse"
BORN = "geboren am 19. März 1876 zu Fläckfeld"
BIRTH = f"die Hildegard Laudler, {BORN}, Kreis Mockburg, Hesse."


def certificate(day: int) -> str:
    """The certificate as issued on `day` December 1905: a line of the
    registry and the bride's birth."""
    return "\n".join(
        [f"Standesamt Flörburg. Flörburg, am {day}. Dezember 1905.", BIRTH]
    )


JUDGMENT = "\n".join(
    [
        "Landgericht Rekau",
        "Das Landgericht in Rekau, Stadtkreis Rekau, hat entschieden.",
    ]
)
CONTAINERS = (("Kreis Mockburg", CHAIN), ("Hesse", CHAIN))


class Engine:
    """A scripted engine: the entity manifest's answer, then the chunk's,
    in the order asked."""

    model_identifier = "fictional-model"

    def __init__(self, manifest: list[dict], claims: list[dict]) -> None:
        self.answers = [
            json.dumps({"entities": manifest}),
            "\n".join([*map(json.dumps, claims), json.dumps({"done": True})]),
        ]

    def complete(self, prompt, image_paths=()):
        return self.answers.pop(0)


class Critic:
    """A scripted critic, which answers `findings` and its sentinel."""

    model_identifier = "fictional-model"

    def __init__(self, findings: list[dict]) -> None:
        self.answer = "\n".join(
            [*map(json.dumps, findings), json.dumps({"done": True})]
        )

    def complete(self, prompt, image_paths=()):
        return self.answer


def ref(local_id: str) -> dict:
    return {"kind": "local", "local_id": local_id}


def claim(subject: str, prop: str, value: str, excerpt: str) -> dict:
    """A claim a chunk gives, from one mention to another, citing the
    document it is extracted from (`extracted`)."""
    return {
        "subject": ref(subject),
        "property": prop,
        "value": {"type": "item", "value": ref(value)},
        "source": {
            "transcription_excerpt": {"text": excerpt, "language": "de"}
        },
    }


def mention(local_id: str, label: str, kind: str, lines: list[int]) -> dict:
    return {
        "id": local_id,
        "label": label,
        "kind": kind,
        "mention_lines": lines,
    }


def place(
    local_id: str, label: str, lines: list[int], *within: tuple[str, str]
) -> dict:
    """A place of the manifest with its record: its label as its one
    name, and its containers, nearest first, each a name and its
    evidence."""
    return mention(local_id, label, "place", lines) | {
        "structure": {
            "kind": "place",
            "names": [{"written": label}],
            "within": [
                {"name": name, "evidence": evidence}
                for name, evidence in within
            ],
        }
    }


HILDEGARD = mention("e1", "Hildegard Laudler", "human", [2])


def finding(entity: str, category: str, **named) -> dict:
    """A critic's finding on `entity`, naming a claim or a container."""
    return {
        "entity": entity,
        "axis": "value",
        "category": category,
        "issue": "the cited passage does not say so",
        **named,
    }


def listing(subject: str, prop: str, value: str) -> dict:
    """A claim as the critique prompt lists it, and a finding names it."""
    return {"subject": subject, "property": prop, "value": value}


@dataclass
class Document:
    """A planned document of the run: its reading, kind, the stages that
    completed and the files of its directory."""

    text: str
    kind: str = "text"
    stages: tuple[str, ...] = ("transcription", "extraction", "critique")
    files: dict[str, str] = field(default_factory=dict)

    @property
    def sha1(self) -> str:
        return hashlib.sha1(self.text.encode()).hexdigest()

    @property
    def reading(self) -> Transcription:
        return Transcription(
            artifact=ArtifactRef(sha1=self.sha1),
            text=self.text,
            engine="text-file",
            language="de",
        )


def extracted(
    tmp_path: Path,
    text: str,
    manifest: list[dict],
    claims: list[dict],
    critique: list[dict] | None = None,
    *,
    units: list[dict] | None = None,
) -> Document:
    """A document whose extraction the chunked extractor made from
    `text`, with the manifest and the chunk's claims as the engine
    answered them, and whose critique the critic made from `critique`'s
    findings: its directory's files as the driver leaves them. With
    `units`, the engine refuses the manifest twice, and answers the
    line-range tier's segmentation with them."""
    document = Document(text)
    if critique is None:
        document.stages = ("transcription", "extraction")
    reading = document.reading
    for given in claims:
        given["source"]["artifact"] = reading.artifact.model_dump(mode="json")
    state = tmp_path / document.sha1 / "extraction"
    engine = Engine(manifest, claims)
    if units is not None:
        engine.answers[:1] = ["{}", "{}", json.dumps({"units": units})]
    batch = ChunkedClaimExtractor(engine, state_dir=state).extract(
        reading, reading.artifact
    )
    files = {
        "transcription.json": reading.model_dump_json(),
        "batch.json": batch.model_dump_json(),
    }
    for written in sorted(state.iterdir()):
        files[f"extraction/{written.name}"] = written.read_text()
    if critique is not None:
        found = run_critique(Critic(critique), batch, reading)
        files["critique.json"] = json.dumps(
            [entry.model_dump(mode="json") for entry in found]
        )
    document.files = files
    return document


def build(path: Path, *documents: Document) -> dict:
    """The report of a run directory in `path` holding `documents`."""
    path.mkdir(parents=True)
    plan = [
        {
            "sha1": d.sha1,
            "file": f"document {n}.txt",
            "kind": d.kind,
            "stages": list(d.stages),
        }
        for n, d in enumerate(documents)
    ]
    (path / "run.json").write_text(json.dumps({"documents": plan}))
    events = [
        {
            "at": NOW.isoformat(),
            "event": "done",
            "invocation": "0a1b2c3d4e5f",
            "subject": d.sha1,
            "kind": d.kind,
            "stage": stage,
        }
        for d in documents
        for stage in d.stages
    ]
    (path / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    for n, d in enumerate(documents):
        directory = path / f"document-{n}"
        (directory / "extraction").mkdir(parents=True)
        (directory / "state.json").write_text(
            json.dumps({"content_sha1": d.sha1, "status": "batched"})
        )
        for name, content in d.files.items():
            (directory / name).write_text(content, encoding="utf-8")
    return report.build(path, now=NOW)


# -- the documents ------------------------------------------------------------


def alone(tmp_path: Path) -> Document:
    """The chain whose place alone the manifest gives: Kreis Mockburg and
    Hesse become mentions, and both links claims. Sebastian Löbig, whom
    the registry's line does not name, is a mention the assignment path
    does not anchor, and the residence a claim whose excerpt the reading
    does not hold: neither is a derived row. The critic doubts both
    derived claims, an added mention's container, the place's own
    container and the place of birth."""
    return extracted(
        tmp_path,
        certificate(15),
        [
            HILDEGARD,
            place("e2", "Fläckfeld", [2], *CONTAINERS),
            mention("e3", "Sebastian Löbig", "human", [1]),
        ],
        [
            claim("e1", "place_of_birth", "e2", BORN),
            claim("e1", "residence", "e2", "wohnhaft in Fläckfeld"),
        ],
        [
            finding(
                "e2",
                "unsupported_containment",
                claim=listing("e2", "part_of", "pl1"),
            ),
            finding(
                "pl2",
                "misapplied_property",
                claim=listing("pl1", "part_of", "pl2"),
            ),
            finding("pl1", "evidence_does_not_state", container="Hesse"),
            finding(
                "e2", "evidence_does_not_state", container="Kreis Mockburg"
            ),
            finding(
                "e1",
                "excerpt_does_not_state",
                claim=listing("e1", "place_of_birth", "e2"),
            ),
        ],
    )


def given(tmp_path: Path) -> Document:
    """The same chain where the manifest gives Kreis Mockburg too, with a
    record that puts it in Hesse, and the model put Fläckfeld in it: that
    link is claimed, the one to Hesse derived from Fläckfeld's record,
    and Kreis Mockburg's own record restates it. The critic doubts the
    model's containment claim and the derived one."""
    return extracted(
        tmp_path,
        certificate(16),
        [
            HILDEGARD,
            place("e2", "Fläckfeld", [2], *CONTAINERS),
            place("e3", "Kreis Mockburg", [2], ("Hesse", CHAIN)),
        ],
        [
            claim("e1", "place_of_birth", "e2", BORN),
            claim("e2", "part_of", "e3", CHAIN),
        ],
        [
            finding(
                "e2",
                "unsupported_containment",
                claim=listing("e2", "part_of", "e3"),
            ),
            finding(
                "e3",
                "unsupported_containment",
                claim=listing("e3", "part_of", "pl1"),
            ),
        ],
    )


def rekau(tmp_path: Path) -> Document:
    """The town Rekau within a container written "Rekau": only the town
    bears the name, so its one link is left out. Not critiqued."""
    return extracted(
        tmp_path,
        JUDGMENT,
        [
            mention("e1", "Landgericht Rekau", "organization", [1]),
            place("e2", "Rekau", [2], ("Rekau", "Rekau, Stadtkreis Rekau")),
        ],
        [claim("e1", "location", "e2", "Das Landgericht in Rekau")],
    )


def line_range(tmp_path: Path) -> Document:
    """The certificate of the 17th, whose entity manifest was refused
    twice: the line-range tier makes no records, and derives nothing."""
    labelled = claim("e1", "place_of_birth", "e2", BORN)
    labelled["subject"]["label"] = "Hildegard Laudler"
    labelled["value"]["value"]["label"] = "Fläckfeld"
    unit = {
        "id": "u1",
        "label": "the certificate",
        "first_line": 1,
        "last_line": 2,
    }
    return extracted(tmp_path, certificate(17), [], [labelled], units=[unit])


def predating(tmp_path: Path) -> Document:
    """The certificate of the 18th, extracted before the extraction
    counted the links: its coverage holds no `place_links`, and it wrote
    no side output."""
    document = extracted(
        tmp_path,
        certificate(18),
        [HILDEGARD, place("e2", "Fläckfeld", [2], *CONTAINERS)],
        [claim("e1", "place_of_birth", "e2", BORN)],
    )
    coverage = json.loads(document.files["extraction/coverage.json"])
    del coverage["place_links"]
    document.files["extraction/coverage.json"] = json.dumps(coverage)
    del document.files[f"extraction/{place_links.SIDE_OUTPUT}"]
    return document


def empty_container() -> Document:
    """A PDF whose reading holds no text its container authored: its
    extraction prepared an empty batch without a model call, and wrote
    the coverage of strategy `empty-container`, with no `place_links`."""
    document = Document(
        "[Page 1]", kind="pdf", stages=("transcription", "extraction")
    )
    reading = document.reading
    document.files = {
        "transcription.json": reading.model_dump_json(),
        "batch.json": ClaimBatch.model_validate(
            {"extraction_run": RUN, "claims": [], "entities": []}
        ).model_dump_json(),
        "extraction/coverage.json": json.dumps(
            {
                "strategy": "empty-container",
                "reason": "no container-authored text",
                "entities_total": 0,
                "entities_not_extracted": [],
                "entities_without_claims": [],
                "distinct_subject_ids": [],
                "chunks": 0,
                "claims": 0,
                "failed_chunks": [],
                "rejected_claims": 0,
                "rejected_by_reason": {},
                "unread_objects": 0,
                "fallback": {},
            }
        ),
    }
    return document


@pytest.fixture
def documents(tmp_path) -> list[Document]:
    made = tmp_path / "made"
    return [
        alone(made),
        given(made),
        rekau(made),
        line_range(made),
        predating(made),
        empty_container(),
    ]


# the section's title in report.md and report.html
TITLE = "Container mentions and links derived in extraction"


def section(made: dict) -> dict:
    return made["aggregate"]["content"]["place_links"]


def record(made: dict, document: Document) -> dict:
    """The document's own record in report.json."""
    return next(d for d in made["documents"] if d["sha1"] == document.sha1)


# -- the tests ----------------------------------------------------------------


class TestTheSums:
    def test_each_count_is_summed_over_the_extractions_that_give_it(
        self, tmp_path, documents
    ):
        made = build(tmp_path / "run", *documents)
        links = section(made)
        assert links["extractions"] == 3
        assert links["documents_deriving"] == 2
        assert {key: links[key] for key in report.LINK_COUNTS} == {
            "mentions_added": 3,
            "claims_derived": 3,
            "links_claimed": 1,
            "links_restated": 1,
            "links_left_out": 1,
        }
        assert links["left_out_by_reason"] == {
            place_links.NAMED_ONLY_BY_THE_PLACE: 1
        }
        assert links["unlisted"] == 0
        # each document's own counts, beside its coverage
        own = record(made, documents[1])["place_links"]
        assert {key: own[key] for key in report.LINK_COUNTS} == {
            "mentions_added": 1,
            "claims_derived": 1,
            "links_claimed": 1,
            "links_restated": 1,
            "links_left_out": 0,
        }
        assert own["listed"] is True

    def test_an_extraction_that_gives_no_counts_is_counted_by_why(
        self, tmp_path, documents
    ):
        """The line-range fallback, the coverage written before the counts
        and the empty container's are each counted apart, under a reason
        of its own, and never as an extraction that derived nothing."""
        made = build(tmp_path / "run", *documents)
        assert section(made)["absent"] == {
            "predating": 1,
            "line_range": 1,
            "empty_container": 1,
        }
        assert [
            record(made, document)["place_links"] for document in documents[3:]
        ] == [
            {"absent": "line_range"},
            {"absent": "predating"},
            {"absent": "empty_container"},
        ]

    def test_a_run_none_of_whose_extractions_counts_them_says_so(
        self, tmp_path, documents
    ):
        made = build(tmp_path / "run", *documents[3:])
        links = section(made)
        assert links["status"] == report.NOT_AVAILABLE
        assert links["absent"] == {
            "predating": 1,
            "line_range": 1,
            "empty_container": 1,
        }
        text = report.render_markdown(made["aggregate"])
        assert f"### {TITLE}" not in text
        assert f"- {TITLE}: not available: " in text


class TestThePages:
    def test_report_md_and_report_html_show_the_section(
        self, tmp_path, documents
    ):
        """report.md shows the section among the content sections, with a
        table of the links left out by reason and one of the findings by
        category on each kind of row derived; report.html shows it too,
        and each document's own counts in its drill-down."""
        made = build(tmp_path / "run", *documents)
        text = report.render_markdown(made["aggregate"])
        start = text.index(f"### {TITLE}\n")
        shown = text[start : text.index("\n### ", start)]
        assert f"| {place_links.NAMED_ONLY_BY_THE_PLACE} | 1 |" in shown
        assert "| unsupported_containment | 2 |" in shown
        assert "| evidence_does_not_state | 1 |" in shown
        page = report.render_html(made)
        assert f">{TITLE}</h3>" in page
        assert (
            "Container mentions added: 2; containment claims derived: 2"
            in (page)
        )


class TestTheJoins:
    def test_critic_findings_count_on_the_rows_extraction_derived(
        self, tmp_path, documents
    ):
        """Only the findings on a derived claim, and those on a container
        of an added mention, count: not those on the model's claims, its
        containment claim among them, nor on the place's own container."""
        made = build(tmp_path / "run", *documents)
        critique = section(made)["critique"]
        assert critique == {
            "extractions": 2,
            "derived_claims": 3,
            "derived_claims_by_category": {
                "unsupported_containment": 2,
                "misapplied_property": 1,
            },
            "added_containers": 1,
            "added_containers_by_category": {"evidence_does_not_state": 1},
        }
        # the critic's own figures count every finding
        assert made["aggregate"]["content"]["critic"]["findings"] == 7
        assert record(made, documents[0])["place_links"]["critique"] == {
            "derived_claims_by_category": {
                "misapplied_property": 1,
                "unsupported_containment": 1,
            },
            "added_containers_by_category": {"evidence_does_not_state": 1},
        }

    def test_the_rows_derived_count_as_the_admission_checks_take_them(
        self, tmp_path, documents
    ):
        """Every added mention is anchored and every derived claim located,
        as the extraction step checks them, where the batches' other rows
        are not all."""
        made = build(tmp_path / "run", *documents)
        assert section(made)["admission"] == {
            "extractions": 3,
            "added_mentions_by_outcome": {"anchored": 3},
            "derived_claims_by_outcome": {"located": 3},
        }
        everything = made["aggregate"]["assignment_admission"]["by_kind"]
        assert set(everything["text"]["mentions_by_outcome"]) > {"anchored"}
        assert set(everything["text"]["claims_by_outcome"]) > {"located"}

    def test_the_joins_take_the_rows_the_side_output_lists(self, tmp_path):
        """The rows derived are the side output's, wherever they stand in
        the batch: a derived claim moved before the model's, as the side
        output lists it, is still the one its findings count on."""
        document = alone(tmp_path / "made")
        batch = json.loads(document.files["batch.json"])
        claims = batch["claims"]
        batch["claims"] = [claims[-1], *claims[:-1]]
        document.files["batch.json"] = json.dumps(batch)
        side = f"extraction/{place_links.SIDE_OUTPUT}"
        listed = json.loads(document.files[side])
        assert listed["claims_derived"] == [2, 3]
        listed["claims_derived"] = [0, 3]
        document.files[side] = json.dumps(listed)
        links = section(build(tmp_path / "run", document))
        assert links["critique"]["derived_claims"] == 2
        assert links["admission"]["derived_claims_by_outcome"] == {
            "located": 2
        }

    @pytest.mark.parametrize(
        "damage",
        [
            None,
            "{not json",
            json.dumps({"mentions_added": [], "claims_derived": []}),
            json.dumps(
                {"mentions_added": ["pl1", "pl2"], "claims_derived": [2, 9]}
            ),
        ],
        ids=["missing", "unreadable", "listing-none", "out-of-the-batch"],
    )
    def test_rows_the_side_output_does_not_list_join_nothing(
        self, tmp_path, damage
    ):
        """A coverage that counts derived rows beside a side output that is
        missing, cannot be read or does not list them, which no extraction
        writes: its counts are summed, and its rows are in neither join."""
        document = alone(tmp_path / "made")
        side = f"extraction/{place_links.SIDE_OUTPUT}"
        if damage is None:
            del document.files[side]
        else:
            document.files[side] = damage
        made = build(tmp_path / "run", document)
        links = section(made)
        assert (links["claims_derived"], links["unlisted"]) == (2, 1)
        assert links["critique"]["extractions"] == 0
        assert links["admission"]["extractions"] == 0
        own = record(made, document)["place_links"]
        assert (own["listed"], own["critique"], own["admission"]) == (
            False,
            None,
            None,
        )


class TestTheDiff:
    def test_a_report_without_the_section_is_absent_on_its_side(
        self, tmp_path, documents
    ):
        """A report made before the section, and one of a run none of
        whose extractions counts the links: each figure is absent on its
        side, never 0, and has no delta."""
        run = build(tmp_path / "run", *documents)["aggregate"]
        older = json.loads(json.dumps(run))
        del older["content"]["place_links"]
        unavailable = build(tmp_path / "baseline", *documents[3:])
        names = (
            "content.place_links.claims_derived",
            "content.place_links.mentions_added",
            "content.place_links.links_left_out",
            "content.place_links.left_out_by_reason."
            + place_links.NAMED_ONLY_BY_THE_PLACE,
            "content.place_links.critique.derived_claims_by_category."
            "unsupported_containment",
            "content.place_links.admission.derived_claims_by_outcome.located",
        )
        for baseline in (older, unavailable["aggregate"]):
            rows = {r["figure"]: r for r in rundiff.figures(baseline, run)}
            for name in names:
                assert rows[name]["baseline"] == rundiff.ABSENT
                assert rows[name]["delta"] is None
            assert rows["content.place_links.claims_derived"]["run"] == 3
        # the extractions the baseline could not count are counted there
        rows = {
            r["figure"]: r
            for r in rundiff.figures(unavailable["aggregate"], run)
        }
        assert rows["content.place_links.absent.predating"]["delta"] == 0

    @pytest.mark.parametrize(
        ("lacking", "tallied"),
        [
            (
                1,
                (
                    (
                        "left_out_by_reason",
                        place_links.NAMED_ONLY_BY_THE_PLACE,
                    ),
                    (
                        "critique",
                        "derived_claims_by_category",
                        "misapplied_property",
                    ),
                    (
                        "critique",
                        "added_containers_by_category",
                        "evidence_does_not_state",
                    ),
                ),
            ),
            (
                2,
                (
                    ("admission", "added_mentions_by_outcome", "anchored"),
                    ("admission", "derived_claims_by_outcome", "located"),
                ),
            ),
        ],
        ids=["reason-and-categories", "outcomes"],
    )
    def test_a_name_one_side_lacks_is_0_there(
        self, tmp_path, documents, lacking, tallied
    ):
        """The tallies by reason, category and outcome keep only the
        names they counted: a name the baseline's tally lacks, where the
        run's counts it, is 0 on the baseline's side, and its delta is the
        run's count. The baseline is one document of the run: the chain
        whose manifest gives Kreis Mockburg, which leaves no link out and
        whose critic finds only unsupported containment; or Rekau, which
        derives no row."""
        baseline = build(tmp_path / "baseline", documents[lacking])
        run = build(tmp_path / "run", *documents[:3])
        rows = {
            r["figure"]: r
            for r in rundiff.figures(baseline["aggregate"], run["aggregate"])
        }
        for *path, name in tallied:
            tally = section(baseline)
            for key in path:
                tally = tally[key]
            assert name not in tally
            row = rows[".".join(("content", "place_links", *path, name))]
            assert row["baseline"] == 0
            assert row["run"] > 0
            assert row["delta"] == row["run"]
