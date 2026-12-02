"""Offline tests for the scratch driver (#194): `yizkr scratch run`, and
`yizkr scratch watch|pause|resume|abort`.

The engine is a fake that `yizkr.pipeline.llm.make_client` returns, behind
the real LLM cache, so each run's calls go through the cache as a scratch
run's do. The claude CLI and its login are faked where the preflight
looks for them; nothing here runs the CLI or calls a model. Documents are
the fictional universe's (docs/EXAMPLES.md). A scratch run registers no
artifact: extraction and the GEDCOM adapter cite each document by the
SHA-1 of its bytes (#102).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fixtures import example_universe as u
from tests.fixtures import renamed_pdfs
from tests.fixtures.decks import deck_text
from tests.fixtures.records import record_answer
from tests.unit.stage_counts import disagreement
from tests.unit.test_no_wiki_before_write import (  # noqa: F401
    build_deck,
    refusals,
)
from yizkr import cli
from yizkr.claims import ClaimBatch
from yizkr.core.cancellation import current_cancellation
from yizkr.core.corpus import ExclusionConfigError, ExclusionList
from yizkr.pipeline import (
    clustering,
    document_state,
    llm,
    monitor,
    preflight,
    scratch,
)
from yizkr.pipeline.document_state import directory_names
from yizkr.pipeline.llm import CliVersionMismatch, UsageLimitReached
from yizkr.pipeline.rundir import (
    CANCELLED,
    CONTROL,
    DONE,
    INTERRUPTED,
    PENDING,
    RunDir,
    RunSettingsConflict,
    run_state,
    summarise,
)
from yizkr.pipeline.scratch import (
    BARRIER,
    CORPUS_DIR,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_STOPPED,
    CorpusStage,
    PreflightFailed,
    ScratchDriver,
    ScratchRefused,
    ScratchRunInUse,
)
from yizkr.pipeline.stage_planning import VIEWS
from yizkr.pipeline.stages import read_jsonl

SOURCES = {source.key: source for source in u.SOURCES}
# the engine's own client factory, which the fakes fixture replaces
MAKE_CLIENT = llm.make_client
MODEL = "claude-opus-5-5"
CLI = "9.9.9"
# the CLI version the runs here record, whatever CLI a test then installs
CLI_RUN = CLI
# a corpus stage of the tests' own, which may call the engine
PROBE = "probe"
DOCUMENT_STAGES = {"transcription", "extraction", "critique", "gedcom"}
THREE = ("transcription", "extraction", "critique")
HANG_GUARD = 30


def quiet(*args, **kwargs) -> None:
    pass


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


# -- a fictional corpus -------------------------------------------------------


class Corpus:
    """A folder of fictional documents, and each one's transcription as
    the engine and the pipeline see it, for the fake engine to tell which
    document a prompt is about."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        # file name -> the text its transcription holds
        self.texts: dict[str, str] = {}

    def text(self, name: str, key: str) -> None:
        (self.folder / name).write_text(SOURCES[key].text)
        self.texts[name] = SOURCES[key].text

    def image(self, name: str, key: str) -> None:
        """A synthetic image; the engine reads it as the source's text."""
        (self.folder / name).write_bytes(b"\x89PNG synthetic " + key.encode())
        self.texts[name] = SOURCES[key].text

    def deck(self, name: str, firm: str, *, media: bool = False) -> None:
        """Native slide text by default; media-reading cases opt in."""
        path = build_deck(self.folder / name, firm=firm, media=media)
        self.texts[name] = deck_text(path)

    def gedcom(self, name: str, note: str = "") -> None:
        (self.folder / name).write_text(u.GEDCOM_FIXTURE.read_text() + note)

    def sha1(self, name: str) -> str:
        """The SHA-1 of a file of the folder, or of an image a PDF places,
        which the engine is shown as the file named for its SHA-1."""
        path, stem = self.folder / name, Path(name).stem
        if not path.exists() and re.fullmatch(r"[0-9a-f]{40}", stem):
            return stem
        return sha1(path.read_bytes())

    def about(self, prompt: str) -> str | None:
        """The file whose transcription the prompt holds, told by the
        longest line of it that no other document's transcription has."""
        for name, text in self.texts.items():
            others = {
                line
                for other, body in self.texts.items()
                if other != name
                for line in body.splitlines()
            }
            unique = [
                line.strip()
                for line in text.splitlines()
                if line.strip() and line not in others
            ]
            if max(unique, key=len)[:40] in prompt:
                return name
        return None


TEXT, PHOTO, LETTER, STONE = (
    "a-postcard-1938.txt",
    "b-studio-photo-1890s.png",
    "c-marriage-cert-1905.txt",
    "d-gravestone-photo-1956.png",
)


def small(tmp_path: Path) -> Corpus:
    """Two letters and two photographs, a letter first."""
    corpus = Corpus(tmp_path / "corpus")
    corpus.text(TEXT, "postcard-1938")
    corpus.image(PHOTO, "studio-photo-1890s")
    corpus.text(LETTER, "marriage-cert-1905")
    corpus.image(STONE, "gravestone-photo-1956")
    return corpus


# -- a fake engine behind the real cache --------------------------------------


class Fakes:
    """The fake engine's corpus, its log of calls, as (what, file), and a
    hook that sees each call before it is answered; and apart from them,
    the preflight's calls, as (model, effort), a hook that sees each of
    those, with the model, before it is answered, and how many of the
    preflight's clients were closed."""

    def __init__(self) -> None:
        self.corpus: Corpus | None = None
        self.calls: list[tuple[str, str | None]] = []
        self.hook = None
        self.preflights: list[tuple[str | None, str | None]] = []
        self.preflight = None
        # how many of the preflight's clients were closed
        self.preflight_closes = 0


def scripted_source(corpus: Corpus, name: str, prompt: str) -> dict:
    """The canned claim's source, located in its fictional input reading.

    Conversation forks have already seen this text in their opening. These
    fixtures exercise pipeline wiring, not interpretation of the birth claim.
    """
    from tests.unit.test_pdf_pages import reading_location

    source = {"artifact": {"kind": "artifact", "sha1": corpus.sha1(name)}}
    location = (
        reading_location(prompt)
        if Path(name).suffix.lower() in {".pdf", ".pptx"}
        else None
    )
    if location is not None:
        page, quote = location
        source |= {
            "page_number": page,
            "transcription_excerpt": {"text": quote, "language": "en"},
        }
    return source


# the clustering stage's adjudication prompt, and a pair it asks of
ADJUDICATION_PROMPT = "You adjudicate IDENTITY for a family archive"
ADJUDICATED_PAIR = re.compile(r"^(\d+)\. clustering's comparison", re.M)


class Engine:
    """What a run reads off an engine client, and scripted answers: a
    reading of each image, an entity manifest of one person, one claim per
    chunk that cites the document by the SHA-1 of its bytes, a critic
    with nothing to say, and an adjudicator of the clustering stage's
    ambiguous pairs (#106) that is uncertain of every one. It holds no
    conversations, so chunks see the document inline."""

    engine = "claude-code"
    system_prompt = "You are running inside a fictional pipeline."

    def __init__(self, fakes: Fakes, *, effort=None, model=None) -> None:
        self.fakes = fakes
        self.effort = effort
        self.model = model or os.environ.get("YIZKR_LLM_MODEL")
        self.cli_version = CLI
        self.config_hash = f"fake-{self.model}-{effort}"
        self.model_identifier = f"claude-code/{CLI}:{self.model}"
        self.preflighted = False

    def close(self) -> None:
        if self.preflighted:
            self.fakes.preflight_closes += 1

    def complete(self, prompt, image_paths=()):
        if prompt == preflight.PREFLIGHT_PROMPT and not image_paths:
            self.preflighted = True
            self.fakes.preflights.append((self.model, self.effort))
            if self.fakes.preflight is not None:
                self.fakes.preflight(self.model)
            return "ready"
        corpus = self.fakes.corpus
        if image_paths:
            what, name = "vision", Path(image_paths[0]).name
        elif prompt.startswith(ADJUDICATION_PROMPT):
            what, name = "adjudication", None
        else:
            name = corpus.about(prompt)
            if "manifest of EVERY distinct entity" in prompt:
                what = "manifest"
            elif prompt.startswith("You review a genealogical extraction"):
                what = "critique"
            else:
                what = "chunk"
        self.fakes.calls.append((what, name))
        if self.fakes.hook is not None:
            self.fakes.hook(what, name)
        if what == "vision":
            return record_answer(corpus.texts[name])
        if what == "critique":
            return '{"done": true, "findings_emitted": 0}'
        if what == "adjudication":
            return "\n".join(
                [
                    *(
                        json.dumps(
                            {
                                "pair": int(n),
                                "verdict": "uncertain",
                                "reason": "-",
                            }
                        )
                        for n in ADJUDICATED_PAIR.findall(prompt)
                    ),
                    '{"done": true}',
                ]
            )
        person = {
            "id": "e1",
            "label": "Eugen Löbig",
            "kind": "human",
            # the mention record extraction hands over (ADR-0035 §2)
            "structure": {
                "kind": "human",
                "given": [{"written": "Eugen"}],
                "surnames": [{"written": "Löbig", "type": "other"}],
            },
        }
        if what == "manifest":
            return json.dumps({"entities": [person | {"mention_lines": [1]}]})
        claim = {
            "subject": {"kind": "local", "local_id": "e1", "label": "Eugen"},
            "property": "date_of_birth",
            "value": {"type": "time", "year": 1836},
            "source": scripted_source(corpus, name, prompt),
        }
        return json.dumps(claim) + '\n{"done": true, "claims_emitted": 1}'


@pytest.fixture
def fakes(monkeypatch, tmp_path) -> Fakes:
    """The engine faked behind the client factory, a full model id, and a
    claude CLI that is installed and logged in, as far as the preflight
    can tell: a credentials file in a config directory of the test's own,
    so nothing reads the developer's own login."""
    from yizkr.pipeline import run_provenance

    monkeypatch.setattr(
        run_provenance, "now", lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    fake = Fakes()

    def make_client(engine, *, effort=None, model=None, **kwargs):
        return Engine(fake, effort=effort, model=model)

    monkeypatch.setattr(llm, "make_client", make_client)
    monkeypatch.setattr(llm.ClaudeCodeClient, "available", lambda *a: True)
    config = tmp_path / "claude-config"
    config.mkdir()
    (config / ".credentials.json").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("YIZKR_LLM_MODEL", MODEL)
    for variable in ("YIZKR_CLAUDE_RESERVE", "YIZKR_CLAUDE_MAX_WAIT"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    return fake


class Waits:
    """The driver's sleep and clock: each wait moves the clock on by its
    length and runs the next scripted step (None for none). A wait with no
    step left fails the test, since the driver would wait for ever."""

    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.now = datetime(2026, 9, 28, 9, 0, tzinfo=UTC)
        self.waited: list[float] = []

    def clock(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waited.append(seconds)
        self.now += timedelta(seconds=max(seconds, 1.0))
        if not self.steps:
            raise AssertionError("the driver waited with nothing to wait for")
        step = self.steps.pop(0)
        if step is not None:
            step()


class Driver(ScratchDriver):
    """The scratch driver with the defaults a test wants: the explicit
    empty never-ingest list, a quiet log, no disk floor, a cache of the
    test's own, and waits that must be scripted (Waits)."""

    def __init__(self, folder, run_dir, *, waits: Waits | None = None, **kw):
        waits = waits or Waits()
        kw.setdefault("exclusions", ExclusionList())
        kw.setdefault("log", quiet)
        kw.setdefault("min_free", 0)
        kw.setdefault("cache_dir", Path(run_dir).parent.parent / "cache")
        kw.setdefault("clock", waits.clock)
        kw.setdefault("sleep", waits.sleep)
        kw.setdefault("poll", 1.0)
        super().__init__(folder, run_dir, **kw)


def runs_dir(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def a_run(tmp_path: Path, corpus: Corpus, fakes: Fakes, **kwargs) -> Driver:
    """A driver for one run, run-1, over the corpus."""
    fakes.corpus = corpus
    return Driver(corpus.folder, runs_dir(tmp_path) / "run-1", **kwargs)


def command(tmp_path, corpus, fakes, **kwargs) -> int:
    """`yizkr scratch run`, as the command runs it (scratch_run), with the
    test's driver."""
    fakes.corpus = corpus
    kwargs.setdefault("cache_dir", tmp_path / "cache")
    kwargs.setdefault("driver", Driver)
    return scratch.scratch_run(
        corpus.folder, runs=runs_dir(tmp_path), **kwargs
    )


def events(run, *names: str, invocation: int | None = None) -> list[dict]:
    """The run's events, those named when names are given, of its
    `invocation`-th invocation (0 the first, -1 the latest) when given."""
    rundir = RunDir(run)
    found = rundir.events()
    if invocation is not None:
        ids = [
            entry["invocation"] for entry in rundir.manifest()["invocations"]
        ]
        found = [e for e in found if e.get("invocation") == ids[invocation]]
    return [e for e in found if not names or e["event"] in names]


def stages_of(run, name: str, invocation: int | None = None) -> list[tuple]:
    """(document SHA-1, stage) of each event `name` of a document."""
    return [
        (e["subject"], e["stage"])
        for e in events(run, name, invocation=invocation)
        if e.get("subject")
    ]


def started(run, invocation: int | None = None) -> list[tuple]:
    return stages_of(run, "started", invocation)


def outcome(run) -> tuple[str, str | None]:
    last = RunDir(run).manifest()["invocations"][-1]
    return last["outcome"], last.get("reason")


def statuses(run) -> set[str]:
    return {state.status for state in run_state(RunDir(run)).values()}


def request(run, action, **kwargs):
    """A control request, as the monitor writes one."""
    kwargs.setdefault("by", "monitor")
    return RunDir(run).request(action, **kwargs)


class CutShort(Driver):
    """A driver that Ctrl-C stops in the gravestone photograph's critique,
    the last stage a run of the small corpus dispatches (TestOrder). The
    stage itself is cut short: the LLM cache answers its call, as it
    answers every critique after the first here, so the fake engine never
    sees it."""

    def _step_critique(self, doc, batch):
        if doc.source.name != STONE:
            return super()._step_critique(doc, batch)

        def interrupted():
            raise KeyboardInterrupt

        return self._run_stage(doc, "critique", interrupted)


def counts_of(text: str) -> dict[str, int]:
    """A stage's counts as the driver and `yizkr stages state` print
    them ("1 interrupted, 3 pending"), as run_state's summary has them."""
    return {
        label: int(count)
        for count, _, label in (
            part.partition(" ") for part in text.split(", ")
        )
    }


def closing_report(said: list[str]) -> dict[str, dict[str, int]]:
    """The stages' counts in the driver's closing report, the last it
    logged: the indented lines after the one that says how the invocation
    ended."""
    start = max(
        index
        for index, line in enumerate(said)
        if line.startswith("scratch run ")
    )
    report = {}
    for line in said[start + 1 :]:
        if not line.startswith("  "):
            break
        stage, _, counts = line.strip().partition(" ")
        report[stage] = counts_of(counts.strip())
    return report


# -- the stages, and their order ----------------------------------------------


class TestOrder:
    def test_canaries_go_first_then_the_rest_stage_by_stage(
        self, tmp_path, fakes
    ):
        corpus = Corpus(tmp_path / "corpus")
        # the kinds interleave in name order
        names = {
            "text": "a-postcard-1938.txt",
            "photo": "b-studio-photo-1890s.png",
            "ged": "c-example-family.ged",
            "letter": "d-marriage-cert-1905.txt",
            "stone": "e-gravestone-photo-1956.png",
            "copy": "f-example-family-copy.ged",
            "deck": "g-Hutmacherei zum Blauen Hut.pptx",
            "book": "h-directory-1912.txt",
        }
        corpus.text(names["text"], "postcard-1938")
        corpus.image(names["photo"], "studio-photo-1890s")
        corpus.gedcom(names["ged"])
        corpus.text(names["letter"], "marriage-cert-1905")
        corpus.image(names["stone"], "gravestone-photo-1956")
        corpus.gedcom(names["copy"], "0 NOTE a copy\n")
        corpus.deck(names["deck"], "gegr. 1863, Brunnenring 35")
        corpus.text(names["book"], "directory-1912")
        s = {key: corpus.sha1(name) for key, name in names.items()}

        driver = a_run(tmp_path, corpus, fakes)
        assert driver.run() == EXIT_OK
        assert started(driver.state_dir) == [
            # one of each kind, through every stage, in name order
            *[(s["text"], stage) for stage in THREE],
            *[(s["photo"], stage) for stage in THREE],
            (s["ged"], "gedcom"),
            *[(s["deck"], stage) for stage in THREE],
            # then the rest, a stage at a time
            (s["letter"], "transcription"),
            (s["stone"], "transcription"),
            (s["book"], "transcription"),
            (s["letter"], "extraction"),
            (s["stone"], "extraction"),
            (s["copy"], "gedcom"),
            (s["book"], "extraction"),
            (s["letter"], "critique"),
            (s["stone"], "critique"),
            (s["book"], "critique"),
        ]
        manifest = RunDir(driver.state_dir).manifest()
        assert manifest["scratch"]["canaries"] == [
            s["text"],
            s["photo"],
            s["ged"],
            s["deck"],
        ]
        assert statuses(driver.state_dir) == {DONE}

    def test_nothing_before_the_barrier_asks_the_wiki_and_faces_never_run(
        self, tmp_path, fakes, request, monkeypatch
    ):
        asked = request.getfixturevalue("refusals")
        from yizkr.pipeline import faces

        def no_faces(*args, **kwargs):
            raise AssertionError("a scratch run ran face detection")

        monkeypatch.setattr(faces, "make_detector", no_faces)
        corpus = small(tmp_path)
        corpus.deck("e-Hutmacherei.pptx", "gegr. 1863, Brunnenring 35")
        corpus.gedcom("f-example-family.ged")
        driver = a_run(tmp_path, corpus, fakes)
        assert driver.run() == EXIT_OK
        assert asked.asked == []
        planned = {
            stage
            for document in RunDir(driver.state_dir).manifest()["documents"]
            for stage in document["stages"]
        }
        assert planned == DOCUMENT_STAGES
        for doc in driver.documents():
            # no artifact was registered, and every claim cites its
            # document by the SHA-1 of its bytes
            assert doc.state.artifact_qid is None
            assert doc.state.status == "batched"
            batch = ClaimBatch.model_validate_json(doc.batch.read_text())
            assert batch.claims
            cited = {claim.source.artifact.sha1 for claim in batch.claims}
            assert cited == {doc.sha1}
        (deck,) = [
            doc for doc in driver.documents() if doc.kind == "presentation"
        ]
        from yizkr.pipeline.container_inventory import read_inventory

        inventory = read_inventory(deck.dir)
        assert inventory is not None
        assert inventory.source.sha1 == deck.sha1

    def test_until_stops_after_a_stage_and_the_same_command_goes_on(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        assert {stage for _sha1, stage in started(run)} == {"transcription"}
        assert not scratch.is_complete(run)
        assert events(run, BARRIER) == []

        # the same command, without --until: the same run goes on
        assert command(tmp_path, corpus, fakes) == 0
        assert scratch.runs_in(runs_dir(tmp_path)) == [run]
        again = started(run, invocation=-1)
        assert {stage for _sha1, stage in again} == {"extraction", "critique"}
        reused = stages_of(run, "reused", invocation=-1)
        assert {stage for _sha1, stage in reused} == {"transcription"}
        assert scratch.is_complete(run)
        # taken to the end, so the next command starts a new run
        assert command(tmp_path, corpus, fakes) == 0
        assert len(scratch.runs_in(runs_dir(tmp_path))) == 2

    @pytest.mark.parametrize("stop", ["after-extraction", "during-critique"])
    def test_text_critique_resumes_from_the_completed_batch(
        self, tmp_path, fakes, stop
    ):
        corpus = Corpus(tmp_path / "corpus")
        corpus.text(TEXT, "postcard-1938")

        def interrupt_critique(what, name):
            if what == "critique":
                raise KeyboardInterrupt

        if stop == "during-critique":
            fakes.hook = interrupt_critique
        driver = a_run(
            tmp_path,
            corpus,
            fakes,
            until="extraction" if stop == "after-extraction" else "critique",
            refresh=["extract", "critique"],
        )
        if stop == "during-critique":
            with pytest.raises(KeyboardInterrupt):
                driver.run()
        else:
            assert driver.run() == EXIT_OK

        (doc,) = driver.documents()
        batch_before = doc.batch.read_bytes()
        assert not doc.critique.exists()
        states = run_state(RunDir(driver.state_dir))
        assert states[(doc.sha1, "extraction")].status == DONE
        assert states[(doc.sha1, "critique")].status == (
            PENDING if stop == "after-extraction" else INTERRUPTED
        )

        fakes.hook = None
        fakes.calls.clear()
        resumed = Driver(
            corpus.folder,
            driver.state_dir,
            until="critique",
            refresh=["extract", "critique"],
        )
        assert resumed.run() == EXIT_OK
        assert started(driver.state_dir, invocation=-1) == [
            (doc.sha1, "critique")
        ]
        assert {what for what, _ in fakes.calls} == {"critique"}
        assert doc.batch.read_bytes() == batch_before
        assert json.loads(doc.critique.read_text()) == []
        assert (
            run_state(RunDir(driver.state_dir))[(doc.sha1, "critique")].status
            == DONE
        )

    def test_identical_bytes_are_one_document(self, tmp_path, fakes):
        corpus = small(tmp_path)
        shutil.copy(corpus.folder / TEXT, corpus.folder / "z-postcard.txt")
        driver = a_run(tmp_path, corpus, fakes)
        assert driver.run() == EXIT_OK
        by_name = {doc.source.name: doc for doc in driver.documents()}
        copy = by_name["z-postcard.txt"]
        assert copy.state.status == "duplicate"
        assert copy.state.detail["duplicate_of"] == TEXT
        assert started(driver.state_dir).count((copy.sha1, THREE[0])) == 1

    def test_a_failed_document_fails_alone(self, tmp_path, fakes):
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "manifest" and name == LETTER:
                raise RuntimeError("engine down")

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes)
        assert driver.run() == EXIT_FAILED
        states = run_state(RunDir(driver.state_dir))
        failed = corpus.sha1(LETTER)
        assert states[(failed, "extraction")].status == "failed"
        # its critique is not asked for; the others go to the end
        assert states[(failed, "critique")].status == "pending"
        others = {
            state.status
            for (subject, _stage), state in states.items()
            if subject != failed
        }
        assert others == {DONE}
        assert outcome(driver.state_dir) == ("finished", None)
        (failure,) = events(driver.state_dir, "document-failed")
        assert failure["file"] == LETTER

    def test_an_unreadable_source_fails_alone(self, tmp_path, fakes):
        if os.geteuid() == 0:
            pytest.skip("root reads any file")
        corpus = small(tmp_path)
        (corpus.folder / LETTER).chmod(0)
        try:
            driver = a_run(tmp_path, corpus, fakes)
            assert driver.run() == EXIT_FAILED
        finally:
            (corpus.folder / LETTER).chmod(0o644)
        (failure,) = events(driver.state_dir, "document-failed")
        assert failure["file"] == LETTER
        assert "cannot be read" in failure["reason"]
        assert statuses(driver.state_dir) == {DONE}

    def test_a_changed_source_is_set_aside_when_the_run_resumes(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        old = corpus.sha1(TEXT)
        corpus.text(TEXT, "directory-1912")
        assert command(tmp_path, corpus, fakes) == 0
        (aside,) = events(run, "set-aside")
        assert (aside["file"], aside["reason"]) == (TEXT, "content changed")
        assert (run / aside["kept"]).is_dir()
        new = corpus.sha1(TEXT)
        assert (new, "critique") in started(run, invocation=-1)
        planned = {d["sha1"] for d in RunDir(run).manifest()["documents"]}
        assert new in planned and old not in planned

    def test_an_empty_corpus_starts_no_run(self, tmp_path, fakes):
        driver = a_run(tmp_path, Corpus(tmp_path / "corpus"), fakes)
        assert driver.run() == EXIT_OK
        assert not driver.state_dir.exists()

    def test_no_document_takes_the_corpus_stages_directory(self, tmp_path):
        folder = tmp_path / "corpus"
        folder.mkdir()
        (folder / "corpus.txt").write_text(SOURCES["postcard-1938"].text)
        names = directory_names([folder / "corpus.txt"], tmp_path / "run")
        assert names[folder / "corpus.txt"] != CORPUS_DIR
        assert CORPUS_DIR in document_state._RUN_FILES


# -- fresh state directories, through the LLM cache ---------------------------


class TestReuse:
    def test_each_run_starts_afresh_and_the_cache_answers_its_calls(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        asked = len(fakes.calls)
        assert asked > 0
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        first, second = scratch.runs_in(runs_dir(tmp_path))
        # a fresh state directory: every view made again, none reused, and
        # every call answered by the cache, none by the engine
        assert len(fakes.calls) == asked
        assert events(second, "reused") == []
        assert statuses(second) == {DONE}
        hits = events(second, "cache-hit")
        assert hits and {hit["reason"] for hit in hits} == {"key match"}
        assert events(second, "cache-miss") == []
        assert events(first, "cache-miss")
        cache = str((tmp_path / "cache").resolve())
        assert RunDir(second).manifest()["cache"] == cache

    def test_refresh_asks_the_engine_again_for_its_role(self, tmp_path, fakes):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        fakes.calls.clear()
        assert command(tmp_path, corpus, fakes, refresh=["extract"]) == 0
        assert {what for what, _name in fakes.calls} == {"manifest", "chunk"}
        latest = scratch.runs_in(runs_dir(tmp_path))[-1]
        misses = events(latest, "cache-miss")
        assert {miss["reason"] for miss in misses} == {"refresh"}

    def test_a_refresh_whose_view_is_not_saved_is_made_again(
        self, tmp_path, fakes
    ):
        """A resume adds --refresh to a run whose views were made without
        it, and the letter's refreshed batch cannot be saved (a full
        disk). Its view counts as refreshed only once saved, so the next
        invocation refreshes it again, rather than take the stage as done
        and reuse the unrefreshed batch."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        full = [1]

        class FullDisk(Driver):
            def _update_batch_view(self, doc, batch):
                if doc.source.name == LETTER and full:
                    full.pop()
                    raise OSError(28, "No space left on device")
                return super()._update_batch_view(doc, batch)

        refresh = {"resume": run.name, "refresh": ["extract"]}
        assert (
            command(tmp_path, corpus, fakes, driver=FullDisk, **refresh) == 1
        )
        letter = corpus.sha1(LETTER)
        refreshed = set(stages_of(run, scratch.REFRESHED))
        others = {corpus.sha1(name) for name in (TEXT, PHOTO, STONE)}
        assert refreshed == {(sha1, "extraction") for sha1 in others}
        fakes.calls.clear()
        assert command(tmp_path, corpus, fakes, **refresh) == EXIT_OK
        asked = {n for what, n in fakes.calls if what in ("manifest", "chunk")}
        assert asked == {LETTER}
        assert (letter, "extraction") in started(run, invocation=-1)
        assert (letter, "extraction") in stages_of(run, scratch.REFRESHED)

    def test_only_a_current_view_made_under_a_refresh_counts(self, tmp_path):
        """A view a refresh made, then made again without one, is no
        longer the refreshed view: a later refresh makes it again."""
        run = RunDir(tmp_path / "run")
        run.start(run_id="r")
        made_again, kept = "a" * 40, "b" * 40
        for subject in (made_again, kept):
            run.emit("done", subject=subject, stage="extraction")
            run.emit(
                scratch.REFRESHED,
                subject=subject,
                stage="extraction",
                role="extract",
            )
        run.emit("done", subject=made_again, stage="extraction")
        extract = ScratchDriver(tmp_path, run.path, refresh=["extract"])
        assert extract._refreshes_made() == {(kept, "extraction")}
        critique = ScratchDriver(tmp_path, run.path, refresh=["critique"])
        assert critique._refreshes_made() == set()

    def test_a_scratch_run_needs_the_cache(self, tmp_path):
        with pytest.raises(ValueError, match="LLM cache"):
            ScratchDriver(tmp_path, tmp_path / "run", cache_dir=None)


# -- pause and abort, and resuming --------------------------------------------


class TestControl:
    def test_an_abort_stops_dispatch_and_the_same_command_resumes(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        runs = runs_dir(tmp_path)
        said: list[str] = []

        def hook(what, name):
            # the operator aborts the run from the monitor while the
            # second document's transcription is under way
            if what == "vision" and name == PHOTO:
                (run,) = scratch.runs_in(runs)
                request(run, "abort", reason="the photographs look wrong")
                signal = current_cancellation()
                assert signal is not None
                assert signal.wait(HANG_GUARD), (
                    "abort did not reach active reading"
                )

        fakes.hook = hook
        log = lambda *args, **kwargs: said.append(" ".join(map(str, args)))  # noqa: E731
        assert command(tmp_path, corpus, fakes, log=log) == EXIT_STOPPED
        (run,) = scratch.runs_in(runs)
        assert outcome(run) == ("stopped", "run aborted")
        assert not scratch.is_complete(run)
        first = started(run)
        photo = corpus.sha1(PHOTO)
        # Abort reaches the stage in flight; its late fake response cannot
        # publish a reading, and nothing is dispatched after it.
        assert first[-1] == (photo, "transcription")
        assert (
            run_state(RunDir(run))[(photo, "transcription")].status
            == CANCELLED
        )
        completed = set(stages_of(run, "done"))
        assert completed == set(first) - {(photo, "transcription")}
        photo_source = corpus.folder / PHOTO
        photo_dir = run / directory_names([photo_source], run)[photo_source]
        assert not (photo_dir / VIEWS["transcription"]).exists()
        assert events(run)[-1]["event"] == "run-end"
        # it says how to read the run, and how to resume it
        assert f"report: yizkr stages state {run}" in said
        resume = f"yizkr scratch run --runs {runs} --resume {run.name}"
        assert f"resume: {resume}" in said

        fakes.hook = None
        asked = list(fakes.calls)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        assert scratch.runs_in(runs) == [run]
        # nothing the first invocation completed is made again: its views
        # stand, and none of its calls reaches the engine again
        assert set(first) & set(started(run, invocation=-1)) == {
            (photo, "transcription")
        }
        assert set(stages_of(run, "reused", invocation=-1)) == completed
        assert set(fakes.calls[len(asked) :]) & set(asked) == {
            ("vision", PHOTO)
        }
        assert (photo_dir / VIEWS["transcription"]).is_file()
        assert statuses(run) == {DONE}

    def test_a_paused_slice_waits_while_the_other_slices_go_on(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        media = {corpus.sha1(PHOTO), corpus.sha1(STONE)}
        paused_after: list[int] = []

        def hook(what, name):
            if what == "vision" and name == PHOTO:
                request(driver.state_dir, "pause", kind="media", reason="look")
                paused_after.append(len(started(driver.state_dir)))

        def resume():
            resumed_after.append(len(started(driver.state_dir)))
            request(driver.state_dir, "resume", kind="media")

        resumed_after: list[int] = []
        fakes.hook = hook
        waits = Waits(resume)
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        assert driver.run() == EXIT_OK
        order = started(driver.state_dir)
        (paused,), (resumed,) = paused_after, resumed_after
        # while the photographs were paused, the letters went on through
        # every stage, and the driver waited only once nothing else could
        while_paused = order[paused:resumed]
        assert while_paused and not {item[0] for item in while_paused} & media
        assert {stage for _sha1, stage in while_paused} == set(THREE)
        assert {item[0] for item in order[resumed:]} == media
        assert len(waits.waited) == 1
        held = events(driver.state_dir, "held")
        assert {(e["subject"], e["stage"]) for e in held} == {
            (corpus.sha1(PHOTO), "extraction"),
            (corpus.sha1(STONE), "transcription"),
        }
        assert {e["reason"] for e in held} == {"kind:media paused"}
        assert statuses(driver.state_dir) == {DONE}
        assert outcome(driver.state_dir) == ("finished", None)

    def test_an_aborted_slice_stops_short_of_the_barrier(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        ran: list[int] = []
        stage = CorpusStage("clustering", lambda context: ran.append(1))

        def hook(what, name):
            if what == "vision" and name == PHOTO:
                request(driver.state_dir, "abort", stage="transcription")
                signal = current_cancellation()
                assert signal is not None
                assert signal.wait(HANG_GUARD), (
                    "abort did not reach active reading"
                )

        fakes.hook = hook
        # The watcher interrupts the active stage before its fake answer
        # returns. Dispatch takes one anti-spin poll, then stops the slice.
        waits = Waits(None)
        driver = a_run(
            tmp_path, corpus, fakes, corpus_stages=[stage], waits=waits
        )
        assert driver.run() == EXIT_STOPPED
        assert outcome(driver.state_dir) == (
            "stopped",
            "stage:transcription aborted",
        )
        assert waits.waited == [driver.poll]
        states = run_state(RunDir(driver.state_dir))
        photo = corpus.sha1(PHOTO)
        assert states[(photo, "transcription")].status == CANCELLED
        photo_doc = next(
            doc for doc in driver.documents() if doc.sha1 == photo
        )
        assert not photo_doc.transcription.exists()
        assert states[(corpus.sha1(LETTER), "transcription")].status == PENDING
        assert states[(corpus.sha1(STONE), "transcription")].status == PENDING
        assert events(driver.state_dir, BARRIER) == [] and ran == []
        # Only the first document finished: the active reading is cancelled
        # and the two later transcriptions remain pending.
        closing = events(driver.state_dir, "run-end")[-1]
        assert closing["statuses"] == {"batched": 1, "paused": 3}

        # invoked again, the abort no longer holds, and the run goes past
        # the barrier to its corpus stage
        fakes.hook = None
        again = Driver(corpus.folder, driver.state_dir, corpus_stages=[stage])
        assert again.run() == EXIT_OK
        assert ran == [1]
        assert photo_doc.transcription.is_file()

    @pytest.mark.parametrize("lifted", [False, True])
    def test_a_stage_held_as_it_starts_waits_its_turn(
        self, tmp_path, fakes, lifted
    ):
        """A request can land between the driver's check and the stage's
        own. The stage is held then, with one `held` event however long
        the pause lasts, and dispatched once a resume lets it through; a
        resume that lands at once lets it be tried again, after a
        moment."""
        corpus = small(tmp_path)

        class Raced(Driver):
            def _prepare(self, doc):
                if doc.source.name == LETTER and not raced:
                    raced.append(1)
                    request(self.state_dir, "pause", stage="transcription")
                super()._prepare(doc)

        def log(*args, **kwargs):
            if lifted and "not dispatched" in str(args[0]):
                request(driver.state_dir, "resume", stage="transcription")

        def resume():
            request(driver.state_dir, "resume", stage="transcription")

        raced: list[int] = []
        # a pause not lifted at once outlasts the moment after the hold
        waits = Waits(None) if lifted else Waits(None, resume)
        fakes.corpus = corpus
        driver = Raced(
            corpus.folder, runs_dir(tmp_path) / "run", waits=waits, log=log
        )
        assert driver.run() == EXIT_OK
        letter = corpus.sha1(LETTER)
        held = [
            e for e in events(driver.state_dir, "held")
            if e["subject"] == letter
        ]  # fmt: skip
        assert [(e["stage"], e["reason"]) for e in held] == [
            ("transcription", "stage:transcription paused")
        ]
        assert len(waits.waited) == (1 if lifted else 2)
        assert statuses(driver.state_dir) == {DONE}

    @pytest.mark.parametrize(
        "paused", [{"stage": "transcription"}, {}], ids=["a stage", "the run"]
    )
    def test_an_abort_outranks_a_pause_over_the_same_stages(
        self, tmp_path, fakes, paused
    ):
        """With the photographs aborted, a pause of the transcriptions or
        of the whole run can let none of them through: dispatch stops,
        and the driver never waits for a resume."""
        corpus = Corpus(tmp_path / "corpus")
        corpus.image(PHOTO, "studio-photo-1890s")
        corpus.image(STONE, "gravestone-photo-1956")

        def hook(what, name):
            if what == "vision" and name == PHOTO:
                request(driver.state_dir, "abort", kind="media")
                request(driver.state_dir, "pause", **paused)
                signal = current_cancellation()
                assert signal is not None
                assert signal.wait(HANG_GUARD), (
                    "abort did not reach active reading"
                )

        fakes.hook = hook
        # The interrupted dispatch takes one anti-spin poll before it
        # observes the abort. No operator resume is scheduled or needed.
        waits = Waits(None)
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        assert driver.run() == EXIT_STOPPED
        assert outcome(driver.state_dir) == ("stopped", "kind:media aborted")
        photo = corpus.sha1(PHOTO)
        assert started(driver.state_dir) == [(photo, "transcription")]
        assert stages_of(driver.state_dir, "cancelled") == [
            (photo, "transcription")
        ]
        assert not stages_of(driver.state_dir, "done")
        assert waits.waited == [driver.poll]

    def test_a_paused_run_waits_for_a_resume(self, tmp_path, fakes):
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "vision" and name == PHOTO:
                request(driver.state_dir, "pause", reason="a break")

        fakes.hook = hook
        waits = Waits(None, None, lambda: request(driver.state_dir, "resume"))
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        assert driver.run() == EXIT_OK
        assert len(waits.waited) == 3
        assert statuses(driver.state_dir) == {DONE}

    def test_ctrl_c_interrupts_and_the_run_resumes(self, tmp_path, fakes):
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "chunk" and name == TEXT:
                raise KeyboardInterrupt

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes)
        with pytest.raises(KeyboardInterrupt):
            driver.run()
        assert outcome(driver.state_dir) == ("interrupted", None)
        assert events(driver.state_dir)[-1]["event"] == "run-interrupted"
        text = corpus.sha1(TEXT)
        # the stage cut short counts as interrupted (#300), and the next
        # invocation makes it, its calls answered by the cache where they
        # can be
        states = run_state(RunDir(driver.state_dir))
        assert states[(text, "extraction")].status == INTERRUPTED
        fakes.hook = None
        before = len(fakes.calls)
        again = Driver(corpus.folder, driver.state_dir)
        assert again.run() == EXIT_OK
        manifests = [
            call for call in fakes.calls[before:] if call[0] == "manifest"
        ]
        assert ("manifest", TEXT) not in manifests
        hits = events(driver.state_dir, "cache-hit", invocation=-1)
        assert any(hit.get("subject") == text for hit in hits)
        assert statuses(driver.state_dir) == {DONE}

    def test_every_reading_shows_the_stage_cut_short_interrupted(
        self, tmp_path, fakes, capsys
    ):
        """After Ctrl-C, run_state, the driver's closing report and
        `yizkr stages state` show the stage cut short as interrupted, not
        running, and agree with the live monitor (#300)."""
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "chunk" and name == TEXT:
                raise KeyboardInterrupt

        fakes.hook = hook
        said: list[str] = []
        log = lambda *args, **kwargs: said.append(" ".join(map(str, args)))  # noqa: E731
        driver = a_run(tmp_path, corpus, fakes, log=log)
        with pytest.raises(KeyboardInterrupt):
            driver.run()
        run = driver.state_dir
        expected = summarise(run_state(RunDir(run)))
        assert expected == {
            "transcription": {DONE: 1, PENDING: 3},
            "extraction": {INTERRUPTED: 1, PENDING: 3},
            "critique": {PENDING: 4},
        }
        assert closing_report(said) == expected
        args = cli.build_parser().parse_args(["stages", "state", str(run)])
        assert args.func(args) == 0
        printed = {
            stage: counts_of(counts.strip())
            for stage, _, counts in (
                line.partition(" ")
                for line in capsys.readouterr().out.splitlines()
                if not line.startswith("cache ")
            )
        }
        assert printed == expected
        assert disagreement(run) is None
        assert monitor.summarise_run(run).stage("extraction").interrupted == 1

    def test_a_stage_cut_short_keeps_the_run_from_other_code(
        self, tmp_path, fakes, monkeypatch
    ):
        """A stage Ctrl-C cut short has not ended, even when every other
        stage has: an invocation on other code is refused, rather than
        taken past the barrier alone, which would never make the stage
        again. On the run's own code the next invocation makes it
        (#300)."""
        corpus = small(tmp_path)
        stone = corpus.sha1(STONE)
        with pytest.raises(KeyboardInterrupt):
            command(tmp_path, corpus, fakes, driver=CutShort)
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        states = run_state(RunDir(run))
        assert states.pop((stone, "critique")).status == INTERRUPTED
        assert {state.status for state in states.values()} == {DONE}
        before = (run / "run.json").read_bytes()
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        with monkeypatch.context() as patched:
            patched.setattr(scratch, "code_version", lambda: dict(other))
            with pytest.raises(RunSettingsConflict, match="code.commit"):
                command(tmp_path, corpus, fakes, resume=run.name)
        assert (run / "run.json").read_bytes() == before
        assert command(tmp_path, corpus, fakes, resume=run.name) == EXIT_OK
        assert started(run, invocation=-1) == [(stone, "critique")]
        assert statuses(run) == {DONE}

    def test_a_new_process_waits_on_no_pause_of_an_earlier_one(
        self, tmp_path, fakes
    ):
        """A pause the anomaly checks asked for in an earlier process, whose
        timer ended with it, never holds a new process: the new process's
        start marker voids every request before it, and only a driver's
        own next invocation, in the same process, carries any. So no slice
        waits on a pause that no timer watches (#432)."""
        corpus = small(tmp_path)
        with pytest.raises(KeyboardInterrupt):
            command(tmp_path, corpus, fakes, driver=CutShort)
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        RunDir(run).request(
            "pause",
            stage="critique",
            by="anomaly",
            reason="call-failures: 3 of 5",
            check="call-failures",
        )
        waits = Waits()
        assert (
            command(
                tmp_path,
                corpus,
                fakes,
                resume=run.name,
                clock=waits.clock,
                sleep=waits.sleep,
            )
            == EXIT_OK
        )
        assert waits.waited == []
        assert RunDir(run).control().stopped(stage="critique") is None
        assert not [r for r in read_jsonl(run / CONTROL) if r.get("carried")]
        assert started(run, invocation=-1) == [
            (corpus.sha1(STONE), "critique")
        ]
        assert statuses(run) == {DONE}

    def test_the_stops_in_force_are_those_since_a_start(self, tmp_path):
        run = RunDir(tmp_path / "run")
        run.request("abort", kind="gedcom")  # before the start: void
        run.start(run_id="r")
        run.request("pause", stage="extraction")
        run.request("resume", stage="extraction")
        run.request("pause", kind="media", by="anomaly", reason="short text")
        run.request("abort", kind="media", by="operator", reason="futile")
        run.request("resume", kind="media")  # an abort holds
        run.request("pause", stage="critique", by="operator", reason="later")
        run.request("pause", reason="a break")
        with open(run.path / CONTROL, "a") as control:
            # a scope that names no stage stops none, and is not carried
            control.write('{"action": "pause", "scope": "stage:"}\n')
        driver = ScratchDriver(tmp_path, run.path)

        def stops(before=None):
            return [
                (r["action"], r["scope"], r["by"], r["reason"])
                for r in driver._stops_in_force(before)
            ]

        in_force = [
            ("abort", "kind:media", "operator", "futile"),
            ("pause", "stage:critique", "operator", "later"),
            ("pause", "run", "operator", "a break"),
        ]
        assert stops() == in_force
        # a later invocation's marker voids them all, and those in force
        # just before it are the ones it carries
        later = RunDir(run.path)
        later.start(run_id="r")
        assert stops() == []
        assert stops(before=later.invocation) == in_force


# -- the subscription's limits ------------------------------------------------


def usage_limit(waits: Waits, minutes: int = 30) -> UsageLimitReached:
    return UsageLimitReached(
        "the five-hour window is used up",
        reason=llm.USAGE_LIMIT,
        window="five_hour",
        resumes_at=waits.now + timedelta(minutes=minutes),
    )


class TestSubscription:
    def test_a_limit_waits_and_invokes_the_run_again(self, tmp_path, fakes):
        corpus = small(tmp_path)
        waits = Waits(*[None] * 10)
        limited = []

        def hook(what, name):
            if what == "chunk" and name == LETTER and not limited:
                limited.append(waits.now + timedelta(minutes=30))
                # meanwhile, the operator has aborted the photographs
                request(
                    driver.state_dir, "abort", kind="media", reason="blurred"
                )
                raise usage_limit(waits)

        fakes.hook = hook
        lines: list[str] = []
        driver = a_run(
            tmp_path,
            corpus,
            fakes,
            waits=waits,
            poll=600,
            log=lambda line, *a, **k: lines.append(str(line)),
        )
        assert driver.run() == EXIT_STOPPED
        # the run has started: the abort reaches the wait (#455)
        (waiting,) = [
            line for line in lines if line.startswith("waiting until")
        ]
        assert "(`yizkr scratch abort` or Ctrl-C stops the wait)" in waiting
        first, second = RunDir(driver.state_dir).manifest()["invocations"]
        assert (first["outcome"], first["reason"]) == (
            "paused",
            "UsageLimitReached",
        )
        # it waited out the limit, a margin past it, then went on
        (limit_at,) = limited
        margin = timedelta(seconds=scratch.RESUME_MARGIN)
        assert waits.now >= limit_at + margin
        assert (second["outcome"], second["reason"]) == (
            "stopped",
            "kind:media aborted",
        )
        # the abort the first invocation had is carried into the second,
        # with who asked for it and why
        carried = [
            (r["action"], r["scope"], r["by"], r["reason"])
            for r in read_jsonl(driver.state_dir / CONTROL)
            if r.get("carried")
        ]
        assert carried == [("abort", "kind:media", "monitor", "blurred")]
        states = run_state(RunDir(driver.state_dir))
        assert states[(corpus.sha1(LETTER), "critique")].status == DONE
        (call,) = [
            e
            for e in events(driver.state_dir, "call")
            if e["outcome"] == "paused"
        ]
        assert call["resumes_at"] == limit_at.isoformat(timespec="seconds")

    @pytest.mark.parametrize("gap", ["abort of a kind", "pause of the run"])
    def test_a_request_made_as_it_gets_ready_again_is_honoured(
        self, tmp_path, fakes, gap
    ):
        """After the wait, the driver's preflight and its reading of the
        corpus come before the new invocation's start marker, which voids
        what was asked before it. A request made then is kept in force."""
        corpus = small(tmp_path)

        class Again(Driver):
            def documents(self):
                if self._readings == 1:
                    if gap == "pause of the run":
                        request(self.state_dir, "pause", reason="a break")
                    else:
                        request(self.state_dir, "abort", kind="media")
                self._readings += 1
                return super().documents()

        def resume_once_carried():
            invocations = RunDir(driver.state_dir).manifest()["invocations"]
            if len(invocations) == 2:
                request(driver.state_dir, "resume")

        limited = []

        def hook(what, name):
            if what == "chunk" and name == LETTER and not limited:
                limited.append(1)
                raise usage_limit(waits)

        fakes.hook = hook
        fakes.corpus = corpus
        waits = Waits(*[resume_once_carried] * 10)
        driver = Again(
            corpus.folder, runs_dir(tmp_path) / "run", waits=waits, poll=600
        )
        driver._readings = 0
        second = (
            ("stopped", "kind:media aborted")
            if gap == "abort of a kind"
            else ("finished", None)
        )
        assert driver.run() == (EXIT_STOPPED if second[0] == "stopped" else 0)
        assert outcome(driver.state_dir) == second
        carried = [
            (r["action"], r["scope"])
            for r in read_jsonl(driver.state_dir / CONTROL)
            if r.get("carried")
        ]
        assert carried == (
            [("abort", "kind:media")]
            if gap == "abort of a kind"
            else [("pause", "run")]
        )

    def test_a_refresh_is_not_made_again_after_a_limit(self, tmp_path, fakes):
        """A refresh makes each view of its role again once in a run: the
        views it made before a limit paused the run stand, and the driver's
        next invocation asks the engine only for the rest."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK  # a warm cache
        waits = Waits(*[None] * 10)
        limited: list[int] = []

        def hook(what, name):
            if what == "manifest" and name == LETTER and not limited:
                limited.append(len(fakes.calls))
                raise usage_limit(waits)

        fakes.hook = hook
        driver = Driver(
            corpus.folder,
            runs_dir(tmp_path) / "refreshed",
            refresh=["extract"],
            cache_dir=tmp_path / "cache",
            waits=waits,
            poll=600,
        )
        assert driver.run() == EXIT_OK
        (at,) = limited
        again = {
            name
            for what, name in fakes.calls[at:]
            if what in ("manifest", "chunk")
        }
        assert again == {LETTER, STONE}
        reused = stages_of(driver.state_dir, "reused", invocation=-1)
        assert (corpus.sha1(TEXT), "extraction") in reused
        assert (corpus.sha1(PHOTO), "extraction") in reused
        refreshed = stages_of(driver.state_dir, scratch.REFRESHED)
        assert sorted(refreshed) == sorted(
            (corpus.sha1(name), "extraction") for name in corpus.texts
        )

    def test_a_pause_whose_time_has_passed_waits_the_margin(
        self, tmp_path, fakes
    ):
        """The engine can hold a pause past the time it reported. The
        driver never invokes the run again sooner than the margin after
        such a pause, so it does not spin while the pause holds."""
        corpus = small(tmp_path)
        waits = Waits(*[None] * 200)
        paused_at: list[datetime] = []

        def hook(what, name):
            if not paused_at:
                paused_at.append(waits.now)
                raise usage_limit(waits, minutes=-10)

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        assert driver.run() == EXIT_OK
        (at,) = paused_at
        margin = timedelta(seconds=scratch.RESUME_MARGIN)
        assert waits.now >= at + margin
        assert len(RunDir(driver.state_dir).manifest()["invocations"]) == 2

    def test_usage_credits_end_the_driver(self, tmp_path, fakes):
        """A call that ran on usage credits pauses the pass with no time to
        go on: the driver ends, and never waits. Its closing report shows
        the extraction the pause cut short as interrupted, as run_state
        does once the invocation has ended (#300)."""
        corpus = small(tmp_path)

        def hook(what, name):
            raise UsageLimitReached(
                "a call ran on usage credits",
                reason=llm.OVERAGE,
                resumes_at=None,
            )

        fakes.hook = hook
        said: list[str] = []
        log = lambda *args, **kwargs: said.append(" ".join(map(str, args)))  # noqa: E731
        driver = a_run(tmp_path, corpus, fakes, log=log)
        with pytest.raises(UsageLimitReached):
            driver.run()
        (only,) = RunDir(driver.state_dir).manifest()["invocations"]
        assert (only["outcome"], only["reason"]) == (
            "paused",
            "UsageLimitReached",
        )
        report = closing_report(said)
        assert report["extraction"] == {INTERRUPTED: 1, PENDING: 3}
        assert report == summarise(run_state(RunDir(driver.state_dir)))

    def test_an_abort_while_waiting_ends_the_run(self, tmp_path, fakes):
        corpus = small(tmp_path)
        waits = Waits(None, lambda: request(driver.state_dir, "abort"))

        def hook(what, name):
            raise usage_limit(waits)

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        assert driver.run() == EXIT_STOPPED
        (only,) = RunDir(driver.state_dir).manifest()["invocations"]
        assert only["outcome"] == "paused"

    def test_ctrl_c_while_waiting_leaves_the_run_paused(self, tmp_path, fakes):
        corpus = small(tmp_path)

        def interrupt():
            raise KeyboardInterrupt

        waits = Waits(None, interrupt)

        def hook(what, name):
            raise usage_limit(waits)

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        with pytest.raises(KeyboardInterrupt):
            driver.run()
        (only,) = RunDir(driver.state_dir).manifest()["invocations"]
        assert only["outcome"] == "paused"
        assert events(driver.state_dir)[-1]["event"] == "run-end"

    def test_a_pause_of_the_run_holds_it_past_the_time(self, tmp_path, fakes):
        corpus = small(tmp_path)
        resumed_in: list[int] = []

        def resume():
            invocations = RunDir(driver.state_dir).manifest()["invocations"]
            resumed_in.append(len(invocations))
            request(driver.state_dir, "resume")

        waits = Waits(
            lambda: request(driver.state_dir, "pause"),
            *[None] * 3,
            resume,
            *[None] * 3,
        )
        limited = []

        def hook(what, name):
            if not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes, waits=waits, poll=60)
        assert driver.run() == EXIT_OK
        # the pause held it well past the minute the limit asked for, and
        # no invocation started while the run was paused
        assert waits.now > datetime(2026, 9, 28, 9, 4, tzinfo=UTC)
        assert resumed_in == [1]
        assert len(RunDir(driver.state_dir).manifest()["invocations"]) == 2

    def test_a_pause_with_no_time_to_go_on_ends_the_driver(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)

        def hook(what, name):
            raise CliVersionMismatch("the claude CLI changed")

        fakes.hook = hook
        driver = a_run(tmp_path, corpus, fakes)
        with pytest.raises(CliVersionMismatch):
            driver.run()
        assert outcome(driver.state_dir) == ("paused", "CliVersionMismatch")
        assert events(driver.state_dir)[-1]["event"] == "run-end"

    def test_a_model_the_cli_stops_supporting_stops_the_run_once(
        self, tmp_path, fakes
    ):
        """A model change in the middle of a run (#455): the engine pauses
        the pass with no time to go on, the driver ends without waiting,
        and no document fails."""
        corpus = small(tmp_path)

        def hook(what, name):
            raise llm.ModelUnsupported(
                "paused",
                model=MODEL,
                reason="version 2.1.280 or newer is required",
            )

        fakes.hook = hook
        waits = Waits()
        driver = a_run(tmp_path, corpus, fakes, waits=waits)
        with pytest.raises(llm.ModelUnsupported):
            driver.run()
        assert outcome(driver.state_dir) == ("paused", "ModelUnsupported")
        assert "failed" not in statuses(driver.state_dir)
        assert len(RunDir(driver.state_dir).manifest()["invocations"]) == 1
        assert waits.waited == []


# -- the barrier and the corpus stages ----------------------------------------


class Recorder:
    """A corpus stage's work: it records what it was given, and the run's
    events as it began."""

    def __init__(self, fail: bool = False) -> None:
        self.contexts: list[scratch.CorpusContext] = []
        self.seen: list[list[dict]] = []
        self.fail = fail

    def __call__(self, context):
        self.contexts.append(context)
        self.seen.append(context.run.events())
        if self.fail:
            raise RuntimeError("cannot cluster")
        return ["2 ambiguous clusters"]


def corpus_events(run) -> list[tuple[str, str]]:
    """(event, stage) of each stage event that names no document."""
    return [
        (e["event"], e["stage"])
        for e in events(run, "started", "done", "failed", "held")
        if not e.get("subject")
    ]


class TestCorpusStages:
    def test_incomplete_text_refresh_cannot_admit_the_old_batch(
        self, tmp_path, fakes, monkeypatch
    ):
        from yizkr.pipeline import text_stages

        corpus = Corpus(tmp_path / "corpus")
        corpus.text(TEXT, "postcard-1938")
        driver = a_run(tmp_path, corpus, fakes, until="critique")
        assert driver.run() == EXIT_OK
        (doc,) = driver.documents()
        batch_before = doc.batch.read_bytes()
        diagnostic = ClaimBatch.model_validate_json(batch_before)
        diagnostic.claims = []

        def incomplete(request, client, **kwargs):
            return text_stages.ExtractionResult(
                status="incomplete",
                batch=None,
                diagnostic_batch=diagnostic,
                attention=["a source span remains unread"],
                failed_chunks=["unfinished"],
                failure_reasons={"unfinished": "source span unread"},
                gaps=[],
                artifacts=(),
                dependencies={"source_sha1": request.artifact.sha1},
                incomplete_reasons=["a source span remains unread"],
            )

        monkeypatch.setattr(text_stages, "extract", incomplete)
        clustering = Recorder()
        resumed = Driver(
            corpus.folder,
            driver.state_dir,
            refresh=["extract"],
            corpus_stages=[CorpusStage("clustering", clustering)],
        )
        fakes.calls.clear()
        assert resumed.run() == EXIT_FAILED
        assert doc.batch.read_bytes() == batch_before
        assert not any(what == "critique" for what, _ in fakes.calls)
        assert (doc.sha1, "critique") not in started(
            driver.state_dir, invocation=-1
        )
        (context,) = clustering.contexts
        assert context.documents == ()
        (barrier,) = events(driver.state_dir, BARRIER, invocation=-1)
        assert (barrier["documents"], barrier["failed"]) == (0, 1)
        assert (doc.sha1, "extraction") not in stages_of(
            driver.state_dir, scratch.REFRESHED, invocation=-1
        )

    def test_they_run_once_past_the_barrier_over_the_completed_documents(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "manifest" and name == LETTER:
                raise RuntimeError("engine down")

        fakes.hook = hook
        clustering, flags = Recorder(), Recorder()
        stages = [
            CorpusStage("clustering", clustering),
            CorpusStage("flags", flags),
        ]
        driver = a_run(tmp_path, corpus, fakes, corpus_stages=stages)
        assert driver.run() == EXIT_FAILED  # a document failed
        (context,) = clustering.contexts
        assert len(flags.contexts) == 1
        names = sorted(doc.source.name for doc in context.documents)
        assert names == [TEXT, PHOTO, STONE]
        assert (
            context.directory == driver.state_dir / CORPUS_DIR / "clustering"
        )
        assert context.run.path == driver.state_dir
        (barrier,) = events(driver.state_dir, BARRIER)
        assert (barrier["documents"], barrier["failed"]) == (3, 1)
        # it began just past the barrier, and every document's stages had
        # ended before it
        seen = clustering.seen[0]
        assert [e["event"] for e in seen[-2:]] == [BARRIER, "started"]
        assert all(
            e.get("subject") is None
            for e in events(driver.state_dir)[len(seen) - 2 :]
            if e["event"] in ("started", "done", "reused", "failed")
        )
        assert corpus_events(driver.state_dir) == [
            ("started", "clustering"),
            ("done", "clustering"),
            ("started", "flags"),
            ("done", "flags"),
        ]
        (done,) = [
            e
            for e in events(driver.state_dir, "done")
            if e["stage"] == "clustering"
        ]
        assert done["attention"] == ["2 ambiguous clusters"]
        assert outcome(driver.state_dir) == ("finished", None)
        assert scratch.is_complete(driver.state_dir)

    def test_until_a_corpus_stage_stops_after_it(self, tmp_path, fakes):
        clustering, flags = Recorder(), Recorder()
        stages = [
            CorpusStage("clustering", clustering),
            CorpusStage("flags", flags),
        ]
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            corpus_stages=stages,
            until="clustering",
        )
        assert driver.run() == EXIT_OK
        assert (len(clustering.contexts), len(flags.contexts)) == (1, 0)
        assert not scratch.is_complete(driver.state_dir)

    def test_a_failing_corpus_stage_fails_the_invocation(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        broken, flags = Recorder(fail=True), Recorder()
        stages = [
            CorpusStage("clustering", broken),
            CorpusStage("flags", flags),
        ]
        driver = a_run(tmp_path, corpus, fakes, corpus_stages=stages)
        assert driver.run() == EXIT_FAILED
        assert outcome(driver.state_dir) == ("failed", "RuntimeError")
        assert corpus_events(driver.state_dir) == [
            ("started", "clustering"),
            ("failed", "clustering"),
        ]
        assert flags.contexts == []
        assert not scratch.is_complete(driver.state_dir)
        # invoked again, the documents' views stand, and it is run again
        broken.fail = False
        again = Driver(corpus.folder, driver.state_dir, corpus_stages=stages)
        assert again.run() == EXIT_OK
        assert len(broken.contexts) == 2 and len(flags.contexts) == 1

    def test_a_limit_in_a_corpus_stage_pauses_the_run_not_fails_it(
        self, tmp_path, fakes
    ):
        """A corpus stage that calls the engine (the place stage, #201)
        meets a subscription limit as any stage does: the invocation
        pauses, the driver waits it out, and the next invocation runs the
        stage again."""
        corpus = small(tmp_path)
        waits = Waits(*[None] * 10)
        calls = []

        def places(context):
            calls.append(context)
            if len(calls) == 1:
                raise usage_limit(waits)
            return []

        stages = [CorpusStage("places", places)]
        driver = a_run(
            tmp_path,
            corpus,
            fakes,
            corpus_stages=stages,
            waits=waits,
            poll=600,
        )
        assert driver.run() == EXIT_OK
        first, second = RunDir(driver.state_dir).manifest()["invocations"]
        assert (first["outcome"], first["reason"]) == (
            "paused",
            "UsageLimitReached",
        )
        assert second["outcome"] == "finished"
        assert len(calls) == 2
        assert ("failed", "places") not in corpus_events(driver.state_dir)

    def test_a_paused_corpus_stage_waits_and_an_abort_stops_it(
        self, tmp_path, fakes
    ):
        clustering = Recorder()
        stages = [CorpusStage("clustering", clustering)]

        def hook(what, name):
            if what == "vision" and name == STONE:
                request(driver.state_dir, "pause", stage="clustering")

        fakes.hook = hook
        waits = Waits(
            None,
            lambda: request(driver.state_dir, "abort", stage="clustering"),
        )
        driver = a_run(
            tmp_path, small(tmp_path), fakes, corpus_stages=stages, waits=waits
        )
        assert driver.run() == EXIT_STOPPED
        assert clustering.contexts == []
        assert outcome(driver.state_dir) == (
            "stopped",
            "stage:clustering aborted",
        )
        held = [
            e["reason"]
            for e in events(driver.state_dir, "held")
            if not e.get("subject")
        ]
        assert held == ["stage:clustering paused", "stage:clustering aborted"]

    def test_a_run_at_the_barrier_goes_past_it_on_other_code(
        self, tmp_path, fakes, monkeypatch
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        recorded = RunDir(run).manifest()["code"]
        assert scratch.is_complete(run)

        # a corpus stage is registered since, which is other code
        other = dict(recorded, commit="f" * 40, dirty=False)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        clustering = Recorder()
        stages = [CorpusStage("clustering", clustering)]
        asked = len(fakes.calls)
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, corpus_stages=stages
        )
        assert resumed == EXIT_OK
        # no document's stage was dispatched, and the corpus stage ran
        assert len(fakes.calls) == asked
        assert started(run, invocation=-1) == []
        assert events(run, "reused", invocation=-1) == []
        assert len(clustering.contexts[0].documents) == 4
        manifest = RunDir(run).manifest()
        assert manifest["code"] == recorded
        assert manifest["scratch"]["code"] == other
        assert manifest["scratch"]["past_barrier_only"] is True
        assert scratch.is_complete(run)

        # --refresh would make views again: refused
        with pytest.raises(ScratchRefused, match="--refresh"):
            command(
                tmp_path,
                corpus,
                fakes,
                resume=run.name,
                corpus_stages=stages,
                refresh=["extract"],
            )

    def test_other_code_is_refused_before_the_barrier(
        self, tmp_path, fakes, monkeypatch
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="extraction") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        before = (run / "run.json").read_bytes()
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        with pytest.raises(RunSettingsConflict, match="code.commit"):
            command(tmp_path, corpus, fakes)
        assert (run / "run.json").read_bytes() == before

    def test_a_document_new_to_the_run_keeps_it_from_other_code(
        self, tmp_path, fakes, monkeypatch
    ):
        """A document added since the run reached its barrier has no
        events, so it has not ended its stages: a change of code is
        refused, as any other change is, rather than taken past the
        barrier without it."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        corpus.text("e-directory-1912.txt", "directory-1912")
        before = (run / "run.json").read_bytes()
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        with pytest.raises(RunSettingsConflict, match="code.commit"):
            command(tmp_path, corpus, fakes, resume=run.name)
        assert (run / "run.json").read_bytes() == before

    def test_an_abort_of_a_corpus_stage_outranks_a_pause_of_the_run(
        self, tmp_path, fakes
    ):
        clustering = Recorder()

        def flags(context):
            request(context.run.path, "pause")
            request(context.run.path, "abort", stage="clustering")

        stages = [
            CorpusStage("flags", flags),
            CorpusStage("clustering", clustering),
        ]
        driver = a_run(tmp_path, small(tmp_path), fakes, corpus_stages=stages)
        assert driver.run() == EXIT_STOPPED
        assert outcome(driver.state_dir) == (
            "stopped",
            "stage:clustering aborted",
        )
        assert clustering.contexts == []

    def test_every_invocation_past_the_barrier_runs_them(
        self, tmp_path, fakes
    ):
        """A corpus stage runs in each invocation that goes past the
        barrier, and reuses its own outputs while their inputs stand."""
        corpus = small(tmp_path)
        clustering = Recorder()
        stages = [CorpusStage("clustering", clustering)]
        assert command(tmp_path, corpus, fakes, corpus_stages=stages) == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        again = command(
            tmp_path, corpus, fakes, resume=run.name, corpus_stages=stages
        )
        assert again == EXIT_OK
        assert len(clustering.contexts) == 2
        assert started(run, invocation=-1) == []

    def test_a_failed_document_keeps_no_run_from_other_code(
        self, tmp_path, fakes, monkeypatch
    ):
        """A document that failed leaves its later stages undispatched;
        it has ended all the same, so a run at the barrier goes past it
        on other code."""
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "manifest" and name == LETTER:
                raise RuntimeError("engine down")

        fakes.hook = hook
        assert command(tmp_path, corpus, fakes) == EXIT_FAILED
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        letter = corpus.sha1(LETTER)
        assert run_state(RunDir(run))[(letter, "critique")].status == "pending"
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        clustering = Recorder()
        stages = [CorpusStage("clustering", clustering)]
        # the failed document's state still says so
        again = command(
            tmp_path, corpus, fakes, resume=run.name, corpus_stages=stages
        )
        assert again == EXIT_FAILED
        assert started(run, invocation=-1) == []
        assert len(clustering.contexts[0].documents) == 3
        assert RunDir(run).manifest()["scratch"]["past_barrier_only"] is True

    def test_clustering_is_the_stage_registered(
        self, tmp_path, fakes, request
    ):
        """A run that goes to the end clusters the corpus past the barrier
        (#105), asking nothing of the wiki, and an invocation that finds
        its inputs unchanged leaves the identity map as it was."""
        asked = request.getfixturevalue("refusals")
        (stage,) = scratch.CORPUS_STAGES
        assert (stage.name, stage.touches_wiki) == ("clustering", False)
        corpus = small(tmp_path)
        corpus.gedcom("f-example-family.ged")
        driver = a_run(tmp_path, corpus, fakes)
        assert driver.run() == EXIT_OK
        assert asked.asked == []
        assert corpus_events(driver.state_dir) == [
            ("started", "clustering"),
            ("done", "clustering"),
        ]
        path = driver.state_dir / CORPUS_DIR / "clustering"
        identity = json.loads((path / "identity-map.json").read_text())
        # every document's one person, Eugen, born in 1836 as the export
        # says: each document's mention has a record (ADR-0035 §2) and
        # meets the export's on (Eugen, Löbig), and the date corroborates
        # it, so the five merge, one confident cluster, with nothing left
        # for review
        assert [
            (entry["method"], len(entry["members"]))
            for entry in identity["clusters"].values()
            if len(entry["members"]) > 1
        ] == [(clustering.CONFIDENT, 5)]
        assert identity["review"] == []
        assert identity["summary"]["clusters"]["confident"] == 1
        assert identity["summary"]["recordless_mentions"] == 0
        assert identity["summary"]["gedcom_documents"] == 1
        # the stage's reasons, none here, reach its `done` event
        (done,) = [
            e
            for e in events(driver.state_dir, "done")
            if e["stage"] == "clustering"
        ]
        assert done.get("attention") == (
            clustering.attention(identity["summary"]) or None
        )
        before = (path / "identity-map.json").read_bytes()
        inode = (path / "identity-map.json").stat().st_ino
        again = Driver(corpus.folder, driver.state_dir)
        assert again.run() == EXIT_OK
        # reused, not made again
        assert (path / "identity-map.json").read_bytes() == before
        assert (path / "identity-map.json").stat().st_ino == inode
        assert scratch.is_complete(driver.state_dir)

    def test_corpus_stages_need_names_of_their_own(self, tmp_path):
        stage = CorpusStage("critique", lambda context: None)
        run = tmp_path / "runs" / "r"
        with pytest.raises(ValueError, match="critique"):
            Driver(tmp_path, run, corpus_stages=[stage])
        with pytest.raises(ValueError, match="no stage 'clustring'"):
            Driver(tmp_path, run, until="clustring")


class TestTheWiki:
    """A stage that touches the wiki runs only on a reachable stack and an
    instance that carries no kept-state marker."""

    def stage(self, ran: list) -> CorpusStage:
        return CorpusStage(
            "write", lambda ctx: ran.append(1), touches_wiki=True
        )

    def test_nothing_can_tell_whether_the_instance_is_kept(
        self, tmp_path, fakes, monkeypatch
    ):
        monkeypatch.setattr(preflight, "stack_unreachable", lambda env: None)
        ran: list = []
        stages = [self.stage(ran)]
        driver = a_run(tmp_path, small(tmp_path), fakes, corpus_stages=stages)
        with pytest.raises(PreflightFailed, match="kept-state marker"):
            driver.run()
        assert not driver.state_dir.exists() and ran == []

    def test_no_kept_state_callable_refuses_the_wiki(
        self, tmp_path, fakes, monkeypatch
    ):
        """With no callable configured to tell whether the instance is
        kept (KEPT_STATE is None as the driver is built), a stage that
        touches the wiki is refused before anything is written."""
        monkeypatch.setattr(preflight, "stack_unreachable", lambda env: None)
        monkeypatch.setattr(scratch, "KEPT_STATE", None)
        ran: list = []
        stages = [self.stage(ran)]
        driver = a_run(tmp_path, small(tmp_path), fakes, corpus_stages=stages)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        assert [
            problem
            for problem in refused.value.problems
            if "nothing can tell" in problem
        ]
        assert not driver.state_dir.exists() and ran == []

    def test_a_kept_instance_is_refused(self, tmp_path, fakes, monkeypatch):
        monkeypatch.setattr(preflight, "stack_unreachable", lambda env: None)
        ran: list = []
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            corpus_stages=[self.stage(ran)],
            kept_state=lambda env: True,
        )
        with pytest.raises(PreflightFailed, match="never touches a kept"):
            driver.run()
        assert ran == []

    def test_an_unreachable_stack_is_refused(
        self, tmp_path, fakes, monkeypatch
    ):
        def unreachable(env):
            return "ConnectionError: refused"

        monkeypatch.setattr(preflight, "stack_unreachable", unreachable)
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            corpus_stages=[self.stage([])],
            kept_state=lambda env: False,
        )
        with pytest.raises(PreflightFailed, match="stack cannot be reached"):
            driver.run()

    def test_the_stack_is_not_asked_for_when_no_stage_to_run_touches_it(
        self, tmp_path, fakes, monkeypatch
    ):
        def unreachable(env):
            raise AssertionError("the stack was asked for")

        monkeypatch.setattr(preflight, "stack_unreachable", unreachable)
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            corpus_stages=[self.stage([])],
            until="critique",
        )
        assert driver.run() == EXIT_OK

    def test_it_runs_on_an_instance_not_kept_checked_again_before_it(
        self, tmp_path, fakes, monkeypatch
    ):
        monkeypatch.setattr(preflight, "stack_unreachable", lambda env: None)
        ran: list = []
        answers = iter([False, False])
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            corpus_stages=[self.stage(ran)],
            kept_state=lambda env: next(answers),
        )
        assert driver.run() == EXIT_OK
        assert ran == [1]
        # kept by the time the stage is to run: refused, and not run
        answers = iter([False, True])
        again = Driver(
            driver.folder,
            driver.state_dir,
            corpus_stages=[self.stage(ran)],
            kept_state=lambda env: next(answers),
        )
        with pytest.raises(ScratchRefused, match="write not run"):
            again.run()
        assert ran == [1]
        assert outcome(driver.state_dir) == ("failed", "ScratchRefused")


# -- preflight ----------------------------------------------------------------


class TestPreflight:
    def test_no_never_ingest_list_no_run(self, tmp_path, fakes):
        driver = a_run(tmp_path, small(tmp_path), fakes)
        driver.exclusions = None
        with pytest.raises(ExclusionConfigError):
            driver.run()
        assert not runs_dir(tmp_path).exists()

    def test_every_problem_is_listed_before_anything_is_written(
        self, tmp_path, fakes, monkeypatch
    ):
        monkeypatch.setenv("YIZKR_LLM_MODEL", "opus")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nowhere"))
        monkeypatch.setenv("YIZKR_CLAUDE_RESERVE", "2")

        def disk_usage(path):
            return shutil._ntuple_diskusage(100, 99, 1)

        monkeypatch.setattr(shutil, "disk_usage", disk_usage)
        driver = a_run(tmp_path, small(tmp_path), fakes, min_free=1024**3)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        problems = refused.value.problems
        assert any("'opus'" in problem for problem in problems)
        assert any("YIZKR_CLAUDE_RESERVE" in problem for problem in problems)
        assert any("no login" in problem for problem in problems)
        assert sum("GiB free" in problem for problem in problems) == 2
        assert not driver.state_dir.exists()
        assert fakes.calls == []

    def test_every_role_needs_a_model(self, tmp_path, fakes, monkeypatch):
        monkeypatch.delenv("YIZKR_LLM_MODEL")
        driver = a_run(
            tmp_path, small(tmp_path), fakes, extract_model="claude-sonnet-5"
        )
        with pytest.raises(PreflightFailed, match="transcribe, critique"):
            driver.run()

    def test_the_claude_cli_must_be_installed(
        self, tmp_path, fakes, monkeypatch
    ):
        monkeypatch.setattr(llm.ClaudeCodeClient, "available", lambda *a: 0)
        driver = a_run(tmp_path, small(tmp_path), fakes)
        with pytest.raises(PreflightFailed, match="not installed"):
            driver.run()

    @pytest.mark.parametrize("login", ["token", "account"])
    def test_other_logins_count(self, tmp_path, fakes, monkeypatch, login):
        config = tmp_path / "other-config"
        config.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        assert not preflight.claude_logged_in()
        if login == "token":
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fictional")
        else:
            (config / ".claude.json").write_text('{"oauthAccount": {"x": 1}}')
        assert preflight.claude_logged_in()

    def test_a_global_config_nested_too_deep_is_no_login(
        self, tmp_path, monkeypatch
    ):
        """A config the check cannot decode names no account, rather than
        raising out of the estimate or the preflight (#615)."""
        config = tmp_path / "other-config"
        config.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        (config / ".claude.json").write_text("[" * 100_000)
        assert not preflight.claude_logged_in()

    def test_a_pdf_needs_the_renderer(self, tmp_path, fakes, monkeypatch):
        from yizkr.pipeline import transcribe

        corpus = small(tmp_path)
        (corpus.folder / "e-card-1945.pdf").write_bytes(b"%PDF-1.4")
        monkeypatch.setattr(transcribe.shutil, "which", lambda tool: None)
        driver = a_run(tmp_path, corpus, fakes)
        with pytest.raises(PreflightFailed, match="poppler"):
            driver.run()
        assert not driver.state_dir.exists()

    def test_a_pdf_under_an_image_name_needs_the_renderer(
        self, tmp_path, fakes, monkeypatch
    ):
        """The corpus's only PDF is saved as a PNG. It is read whole as
        the PDF it is, and checked against its pages, so the run refuses
        to start without poppler-utils, before it writes anything."""
        corpus = small(tmp_path)
        renamed_pdfs.write(corpus.folder / renamed_pdfs.NAME)
        monkeypatch.setattr(shutil, "which", lambda tool: None)
        driver = a_run(tmp_path, corpus, fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        assert any("poppler-utils" in p for p in refused.value.problems)
        assert not driver.state_dir.exists()
        assert fakes.calls == []

    @pytest.mark.parametrize(
        "thresholds, why",
        [
            (b"chars-per-pages: 900\n", "chars-per-pages"),
            (b"chars-per-page: 0\n", "greater than or equal to 1"),
            (b"\xff\xfe not a text\n", "cannot be read"),
            (
                b"checks: " + b"[" * 1000 + b"]" * 1000 + b"\n",
                "cannot be read",
            ),
        ],
        ids=["unknown key", "out of range", "unreadable", "too deep"],
    )
    def test_anomaly_thresholds_the_checks_cannot_load(
        self, tmp_path, fakes, monkeypatch, thresholds, why
    ):
        """A file `$YIZKR_ANOMALIES` names that the checks cannot use is
        refused in one line, with the other problems, before run.json, a
        document's directory or an event is written, and before any call
        (#327)."""
        overrides = tmp_path / "anomalies.yaml"
        overrides.write_bytes(thresholds)
        monkeypatch.setenv("YIZKR_ANOMALIES", str(overrides))
        monkeypatch.setenv("YIZKR_CLAUDE_RESERVE", "2")
        driver = a_run(tmp_path, small(tmp_path), fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        problems = refused.value.problems
        assert len(problems) == 2
        (problem,) = [p for p in problems if str(overrides) in p]
        assert why in problem and "\n" not in problem
        assert not driver.state_dir.exists()
        assert fakes.calls == [] and fakes.preflights == []

    def test_anomaly_thresholds_are_refused_for_a_corpus_with_no_document(
        self, tmp_path, fakes, monkeypatch
    ):
        """The thresholds are checked before the driver looks for a
        document: a corpus with no document is refused for them too, with
        the other problems (#327)."""
        overrides = tmp_path / "anomalies.yaml"
        overrides.write_text("chars-per-pages: 900\n")
        monkeypatch.setenv("YIZKR_ANOMALIES", str(overrides))
        monkeypatch.setenv("YIZKR_CLAUDE_RESERVE", "2")
        driver = a_run(tmp_path, Corpus(tmp_path / "empty"), fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        assert len(refused.value.problems) == 2
        assert not driver.state_dir.exists()

    def test_other_settings_are_refused_before_a_cache_folder(
        self, tmp_path, fakes
    ):
        """A resume asking for other settings is refused for them first
        (RunSettingsConflict), before the cache folder is checked and
        before any preflight call, with nothing written (#327)."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        recorded = RunDir(run).manifest()
        cache = tmp_path / "shared"
        cache.mkdir()
        cache.chmod(0o750)
        fakes.preflights.clear()
        with pytest.raises(RunSettingsConflict, match="review_effort"):
            command(
                tmp_path, corpus, fakes, cache_dir=cache, resume=run.name,
                review_effort="max",
            )  # fmt: skip
        assert fakes.preflights == []
        assert RunDir(run).manifest() == recorded
        assert list(cache.iterdir()) == []

    @pytest.mark.parametrize("why", ["git work tree", "open to other users"])
    def test_a_cache_folder_the_cache_refuses(
        self, tmp_path, fakes, monkeypatch, why
    ):
        """A cache folder git would track, or one open to other users, is
        refused at the preflight, before the preflight's calls and before
        run.json, a document's directory or an event is written: a new
        run leaves no run directory, and a resume no invocation. The
        folder is left as it was (#327)."""
        from tests.unit.test_llmcache import a_repository

        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        recorded = RunDir(run).manifest()
        written = len(RunDir(run).events())
        listed = sorted(runs_dir(tmp_path).iterdir())
        if why == "git work tree":
            cache = a_repository(tmp_path, monkeypatch) / "cache"
        else:
            cache = tmp_path / "shared"
            cache.mkdir()
            cache.chmod(0o750)
        fakes.preflights.clear()
        for resume in (None, run.name):
            calls = len(fakes.calls)
            with pytest.raises(PreflightFailed, match=why) as refused:
                command(
                    tmp_path, corpus, fakes, cache_dir=cache,
                    new=resume is None, resume=resume,
                )  # fmt: skip
            (problem,) = refused.value.problems
            assert "\n" not in problem
            assert len(fakes.calls) == calls
        assert fakes.preflights == []
        assert sorted(runs_dir(tmp_path).iterdir()) == listed
        assert RunDir(run).manifest() == recorded
        assert len(RunDir(run).events()) == written
        if why == "git work tree":
            assert not cache.exists()
        else:
            assert stat.S_IMODE(cache.stat().st_mode) == 0o750
            assert list(cache.iterdir()) == []

    def test_a_cache_folder_it_cannot_write_in(self, tmp_path, fakes):
        """A cache folder closed to this user, or one it cannot make, is
        refused at the preflight too, with nothing written (#327)."""
        closed = tmp_path / "closed"
        closed.mkdir(mode=0o700)
        closed.chmod(0o500)
        try:
            if os.access(closed, os.W_OK):
                pytest.skip("this user writes to any folder")
            for cache, why in (
                (closed, "cannot write in it"),
                (closed / "cache", "cannot make it in"),
            ):
                driver = a_run(tmp_path, small(tmp_path), fakes,
                               cache_dir=cache)  # fmt: skip
                with pytest.raises(PreflightFailed, match=why):
                    driver.run()
                assert not driver.state_dir.exists()
        finally:
            closed.chmod(0o700)
        assert fakes.calls == [] and fakes.preflights == []

    @pytest.mark.parametrize("calls_engine", [False, True])
    def test_past_the_barrier_only_the_cache_is_checked_for_the_engine(
        self, tmp_path, fakes, monkeypatch, calls_engine
    ):
        """An invocation past the barrier only, whose corpus stages call no
        engine, never opens the cache, so a folder the cache refuses does
        not refuse it; one whose corpus stage may call the engine is
        refused, as its preflight calls are made (#327)."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        cache = tmp_path / "shared"
        cache.mkdir()
        cache.chmod(0o750)
        stages = [
            CorpusStage("clustering", Recorder(), calls_engine=calls_engine)
        ]
        options = {"resume": run.name, "corpus_stages": stages}
        if calls_engine:
            with pytest.raises(PreflightFailed, match="open to other users"):
                command(tmp_path, corpus, fakes, cache_dir=cache, **options)
        else:
            assert (
                command(tmp_path, corpus, fakes, cache_dir=cache, **options)
                == EXIT_OK
            )
            assert RunDir(run).manifest()["scratch"]["past_barrier_only"]
        assert list(cache.iterdir()) == []


class TestPreflightCalls:
    """The preflight's one trivial call per distinct (model, effort) pair
    the roles this invocation calls run (#455), made through the engine as
    the run calls it, after every other check and the settings check, and
    before any document is dispatched or anything written."""

    def test_one_call_per_pair_before_any_document(self, tmp_path, fakes):
        seen: list[int] = []
        fakes.hook = lambda what, name: seen.append(len(fakes.preflights))
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            extract_model="claude-sonnet-5",
            until="critique",
        )
        assert driver.run() == EXIT_OK
        # transcribe and critique share the model, at other efforts
        assert fakes.preflights == [
            (MODEL, "low"),
            ("claude-sonnet-5", "low"),
            (MODEL, "high"),
        ]
        assert seen and set(seen) == {3}
        # each client closed once its call is made
        assert fakes.preflight_closes == 3
        # no event of the run's: each call event is a document's call
        calls = events(driver.state_dir, llm.ENGINE_CALL)
        assert len(calls) == len(fakes.calls)
        assert all(event.get("subject") for event in calls)

    def test_roles_that_share_a_pair_share_a_call(self, tmp_path, fakes):
        driver = a_run(tmp_path, small(tmp_path), fakes, review_effort="low")
        assert driver.run() == EXIT_OK
        assert fakes.preflights == [(MODEL, "low")]

    def test_a_shared_pair_is_named_by_its_first_role(self, tmp_path, fakes):
        def preflight(model):
            raise RuntimeError("API Error: 500")

        fakes.preflight = preflight
        driver = a_run(tmp_path, small(tmp_path), fakes, review_effort="low")
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        (problem,) = refused.value.problems
        assert problem.startswith(
            f"a trivial call to {MODEL} (transcribe, effort low) failed"
        )

    def test_only_the_roles_within_until(self, tmp_path, fakes):
        """A model only a stage past --until runs is not called, so a CLI
        that cannot run it does not refuse the run."""

        def preflight(model):
            if model == "claude-sonnet-5":
                raise llm.ModelUnsupported("paused", model=model, reason="x")

        fakes.preflight = preflight
        corpus = small(tmp_path)
        options = {
            "until": "transcription",
            "extract_model": "claude-sonnet-5",
        }
        assert command(tmp_path, corpus, fakes, **options) == 0
        assert fakes.preflights == [(MODEL, "low")]

    @pytest.mark.parametrize("calls_engine", [False, True])
    def test_past_the_barrier_only_the_corpus_stages_count(
        self, tmp_path, fakes, monkeypatch, calls_engine
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        stages = [
            CorpusStage("clustering", Recorder(), calls_engine=calls_engine)
        ]
        fakes.preflights.clear()
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, corpus_stages=stages
        )
        assert resumed == EXIT_OK
        assert RunDir(run).manifest()["scratch"]["past_barrier_only"] is True
        # a corpus stage that may call the engine names no role: every
        # role's pair is tried
        expected = [(MODEL, "low"), (MODEL, "high")] if calls_engine else []
        assert fakes.preflights == expected

    def test_past_the_barrier_only_a_failed_stage_is_not_made(
        self, tmp_path, fakes, monkeypatch
    ):
        """A failed document's stages wait for an invocation on the run's
        code: one past the barrier only makes none of them, so calls
        nothing for them."""
        corpus = small(tmp_path)

        def hook(what, name):
            if what == "manifest" and name == LETTER:
                raise RuntimeError("engine down")

        fakes.hook = hook
        assert command(tmp_path, corpus, fakes) == EXIT_FAILED
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        fakes.hook = None
        fakes.preflights.clear()
        stages = [CorpusStage("clustering", Recorder(), calls_engine=False)]
        again = command(
            tmp_path, corpus, fakes, resume=run.name, corpus_stages=stages
        )
        assert again == EXIT_FAILED
        assert RunDir(run).manifest()["scratch"]["past_barrier_only"] is True
        assert fakes.preflights == []

    @pytest.mark.parametrize(
        ("change", "setting"),
        [
            ({"review_effort": "max"}, "review_effort"),
            ({"extract_model": "claude-sonnet-5"}, "roles.extract"),
            ({"YIZKR_LLM_MODEL": "claude-sonnet-5"}, "roles.transcribe"),
        ],
        ids=["effort", "--extract-model", "$YIZKR_LLM_MODEL"],
    )
    def test_other_settings_are_refused_before_any_call(
        self, tmp_path, fakes, monkeypatch, change, setting
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        before = (run / "run.json").read_bytes()
        fakes.preflights.clear()
        options = dict(change)
        if "YIZKR_LLM_MODEL" in options:
            monkeypatch.setenv(
                "YIZKR_LLM_MODEL", options.pop("YIZKR_LLM_MODEL")
            )
        # extraction is left to make
        with pytest.raises(RunSettingsConflict, match=re.escape(setting)):
            command(tmp_path, corpus, fakes, until="extraction", **options)
        assert fakes.preflights == []
        assert (run / "run.json").read_bytes() == before

    def test_another_cli_with_a_stage_left_is_refused_at_the_engine(
        self, tmp_path, fakes, monkeypatch
    ):
        """On another claude CLI the preflight checks no model and refuses
        nothing; the extraction left to make starts the engine, whose
        client refuses the CLI as another setting, as without a preflight
        (ES)."""
        corpus = small(tmp_path)
        sonnet = {"extract_model": "claude-sonnet-5"}
        assert (
            command(tmp_path, corpus, fakes, until="transcription", **sonnet)
            == 0
        )
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        fakes.preflights.clear()
        asked = len(fakes.calls)
        lines: list[str] = []
        monkeypatch.setattr(sys.modules[__name__], "CLI", "9.9.10")
        with pytest.raises(RunSettingsConflict, match="cli_version"):
            command(
                tmp_path,
                corpus,
                fakes,
                until="extraction",
                **sonnet,
                log=lambda line, *a, **k: lines.append(str(line)),
            )
        assert fakes.preflights == [] and len(fakes.calls) == asked
        # one line, for both pairs
        (skipped,) = [line for line in lines if line.startswith("preflight:")]
        assert "9.9.10, not the run's 9.9.9, so no model is checked" in skipped
        assert outcome(run) == ("refused", "RunSettingsConflict")

    def test_another_cli_with_nothing_left_goes_on(
        self, tmp_path, fakes, monkeypatch
    ):
        """Every document's views stand, and only the barrier and
        clustering, which call no engine, are left: the run goes on, as
        RunDir.start lets it, with no preflight call (ES)."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="critique") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        fakes.preflights.clear()
        asked = len(fakes.calls)
        monkeypatch.setattr(sys.modules[__name__], "CLI", "9.9.10")
        assert command(tmp_path, corpus, fakes, resume=run.name) == EXIT_OK
        assert fakes.preflights == [] and len(fakes.calls) == asked
        assert scratch.is_complete(run)
        assert RunDir(run).manifest()["engine"]["cli_version"] == CLI_RUN

    def test_a_cli_updated_during_a_wait_is_recorded_at_the_engine(
        self, tmp_path, fakes, monkeypatch
    ):
        """The claude CLI updates itself while the driver waits out a
        limit met mid-run: the process's pin latches the change as the
        preflight's client starts, so no model is checked, and the run's
        own client start meets it within the invocation, which records it
        (ET)."""
        monkeypatch.setattr(llm, "_PIN", llm._CliPin())
        installed = [CLI]

        def make_client(engine, *, effort=None, model=None, **kwargs):
            # as ClaudeCodeClient pins the CLI it finds installed
            llm._PIN.adopt(installed[0], None)
            return Engine(fakes, effort=effort, model=model)

        monkeypatch.setattr(llm, "make_client", make_client)
        corpus = small(tmp_path)
        waits = Waits(lambda: installed.__setitem__(0, "9.9.10"), None, None)
        limited: list[int] = []
        lines: list[str] = []

        def hook(what, name):
            if what == "chunk" and name == LETTER and not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.hook = hook
        driver = a_run(
            tmp_path,
            corpus,
            fakes,
            waits=waits,
            poll=60,
            log=lambda line, *a, **k: lines.append(str(line)),
        )
        with pytest.raises(CliVersionMismatch):
            driver.run()
        invocations = RunDir(driver.state_dir).manifest()["invocations"]
        assert [(i["outcome"], i["reason"]) for i in invocations] == [
            ("paused", "UsageLimitReached"),
            ("paused", "CliVersionMismatch"),
        ]
        assert any(
            "client cannot start (CliVersionMismatch), so no model is "
            "checked" in line
            for line in lines
        )

    def test_the_same_cli_with_nothing_left_makes_its_calls(
        self, tmp_path, fakes
    ):
        """The preflight reads no run state: a resume that reuses every
        view still checks each pair in its range, one call each (ES)."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="critique") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        fakes.preflights.clear()
        asked = len(fakes.calls)
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, until="critique"
        )
        assert resumed == EXIT_OK
        assert fakes.preflights == [(MODEL, "low"), (MODEL, "high")]
        assert len(fakes.calls) == asked

    @pytest.mark.parametrize(
        ("until", "expected"),
        [
            ("transcription", [(MODEL, "low")]),
            ("extraction", [(MODEL, "low"), ("claude-sonnet-5", "low")]),
            (
                None,
                [(MODEL, "low"), ("claude-sonnet-5", "low"), (MODEL, "high")],
            ),
        ],
        ids=["transcription", "extraction", "all"],
    )
    def test_the_pairs_are_those_within_until(
        self, tmp_path, fakes, until, expected
    ):
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            until=until,
            extract_model="claude-sonnet-5",
        )
        assert driver.run() == EXIT_OK
        assert fakes.preflights == expected

    @pytest.mark.parametrize("refusal", ["login", "renderer", "stack", "disk"])
    def test_no_call_while_another_check_fails(
        self, tmp_path, fakes, monkeypatch, refusal
    ):
        from yizkr.pipeline import transcribe

        corpus = small(tmp_path)
        options: dict = {}
        if refusal == "login":
            config = tmp_path / "nowhere"
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
            match = "no login"
        elif refusal == "renderer":
            (corpus.folder / "e-card-1945.pdf").write_bytes(b"%PDF-1.4")
            monkeypatch.setattr(transcribe.shutil, "which", lambda tool: None)
            match = "poppler"
        elif refusal == "stack":
            monkeypatch.setattr(
                preflight, "stack_unreachable", lambda env: "refused"
            )
            options["corpus_stages"] = [
                CorpusStage("write", Recorder(), touches_wiki=True)
            ]
            options["kept_state"] = lambda env: False
            match = "cannot be reached"
        else:

            def disk_usage(path):
                return shutil._ntuple_diskusage(100, 99, 1)

            monkeypatch.setattr(shutil, "disk_usage", disk_usage)
            options["min_free"] = 1024**3
            match = "GiB free"
        driver = a_run(tmp_path, corpus, fakes, **options)
        with pytest.raises(PreflightFailed, match=match):
            driver.run()
        assert fakes.preflights == []
        assert not driver.state_dir.exists()

    def test_a_model_the_cli_does_not_support_refuses_the_run(
        self, tmp_path, fakes
    ):
        reason = "version 2.1.280 or newer is required"

        def preflight(model):
            if model == MODEL:
                raise llm.ModelUnsupported(
                    "paused", model=model, reason=reason
                )

        fakes.preflight = preflight
        driver = a_run(
            tmp_path, small(tmp_path), fakes, extract_model="claude-sonnet-5"
        )
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        problems = refused.value.problems
        assert problems == [
            f"the engine cannot run {MODEL} (transcribe, effort low): "
            f"{reason}",
            # the pause holds every later call of the process
            "not tried, since that pause holds every later call: "
            f"claude-sonnet-5 (extract), {MODEL} (critique)",
        ]
        assert len(fakes.preflights) == 1
        # the client that met it is closed all the same
        assert fakes.preflight_closes == 1
        assert fakes.calls == []
        assert not driver.state_dir.exists()

    def test_an_unsupported_model_alone_is_one_problem(self, tmp_path, fakes):
        """With no pair after the one the CLI cannot run, nothing is named
        as not tried."""

        def preflight(model):
            raise llm.ModelUnsupported("paused", model=model, reason="x")

        fakes.preflight = preflight
        driver = a_run(tmp_path, small(tmp_path), fakes, until="transcription")
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        assert refused.value.problems == [
            f"the engine cannot run {MODEL} (transcribe, effort low): x"
        ]

    def test_an_effort_left_unset_is_named_so(self, tmp_path, fakes):
        def preflight(model):
            raise RuntimeError("API Error: 500")

        fakes.preflight = preflight
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            until="transcription",
            extract_effort=None,
        )
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        (problem,) = refused.value.problems
        assert problem.startswith(
            f"a trivial call to {MODEL} (transcribe, effort unset) failed"
        )

    def test_another_api_error_refuses_the_run(self, tmp_path, fakes):
        def preflight(model):
            raise RuntimeError(
                "claude CLI reported an error that is not a subscription "
                "limit: API Error: 500 Internal server error"
            )

        fakes.preflight = preflight
        driver = a_run(tmp_path, small(tmp_path), fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        first, second = refused.value.problems
        assert first.startswith(
            f"a trivial call to {MODEL} (transcribe, effort low) failed: "
            "RuntimeError: "
        )
        assert "API Error: 500" in first
        assert second.startswith(f"a trivial call to {MODEL} (critique, ")
        assert fakes.preflight_closes == 2
        assert fakes.calls == []
        assert not driver.state_dir.exists()

    def test_a_limit_is_the_engines_and_waited_out(self, tmp_path, fakes):
        waits = Waits(None, None)
        limited: list[int] = []
        lines: list[str] = []

        def preflight(model):
            if not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.preflight = preflight
        driver = a_run(
            tmp_path,
            small(tmp_path),
            fakes,
            waits=waits,
            poll=60,
            log=lambda line, *a, **k: lines.append(str(line)),
        )
        # a directory there, but no run started in it yet
        driver.state_dir.mkdir(parents=True)
        assert driver.run() == EXIT_OK
        assert len(fakes.preflights) == 3
        assert waits.waited
        # nothing was written before the wait: one invocation in all
        assert len(RunDir(driver.state_dir).manifest()["invocations"]) == 1
        # with no run started, only Ctrl-C reaches the wait
        (waiting,) = [line for line in lines if line.startswith("waiting")]
        assert "Ctrl-C stops the wait: the run has not started" in waiting
        assert "abort` or Ctrl-C" not in waiting

    def test_a_limit_with_no_time_to_go_on_stops_the_driver(
        self, tmp_path, fakes
    ):
        """Usage credits: a pause with no time to go on, which nothing
        waits out."""

        def preflight(model):
            raise UsageLimitReached("usage credits", reason=llm.OVERAGE)

        fakes.preflight = preflight
        waits = Waits()
        driver = a_run(tmp_path, small(tmp_path), fakes, waits=waits)
        with pytest.raises(UsageLimitReached):
            driver.run()
        assert waits.waited == []
        assert not driver.state_dir.exists()

    @pytest.mark.parametrize("stale", ["abort", "pause"])
    def test_a_resumes_wait_ignores_an_earlier_invocations_requests(
        self, tmp_path, fakes, stale
    ):
        """An abort or a pause the previous invocation was asked for, which
        no start marker has cleared yet, neither ends nor holds the wait
        for a limit the preflight meets on a resume, nor is carried into
        the invocation after it."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        request(run, stale, reason="stopped for the night")
        waits = Waits(*[None] * 4)
        limited: list[int] = []
        lines: list[str] = []

        def preflight(model):
            if not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.preflight = preflight
        resumed = command(
            tmp_path,
            corpus,
            fakes,
            resume=run.name,
            waits=waits,
            poll=60,
            log=lambda line, *a, **k: lines.append(str(line)),
        )
        assert resumed == EXIT_OK
        assert len([line for line in lines if line.startswith("waiting")]) == 1
        assert waits.waited
        last = RunDir(run).manifest()["invocations"][-1]
        assert last["outcome"] == "finished"

    def test_an_abort_asked_during_the_wait_ends_it(self, tmp_path, fakes):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        waits = Waits(lambda: request(run, "abort", reason="enough"))
        limited: list[int] = []

        def preflight(model):
            if not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=30)

        fakes.preflight = preflight
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, waits=waits, poll=60
        )
        assert resumed == EXIT_STOPPED
        assert len(waits.waited) == 1

    def test_an_extraction_model_like_the_runs_is_one_pair(
        self, tmp_path, fakes
    ):
        driver = a_run(tmp_path, small(tmp_path), fakes, extract_model=MODEL)
        assert driver.run() == EXIT_OK
        assert fakes.preflights == [(MODEL, "low"), (MODEL, "high")]

    @pytest.mark.parametrize(
        ("until", "expected"),
        [("clustering", []), ("probe", [(MODEL, "low"), (MODEL, "high")])],
    )
    def test_only_the_corpus_stages_within_until(
        self, tmp_path, fakes, monkeypatch, until, expected
    ):
        """Past the barrier only: a corpus stage that may call the engine
        counts only within --until, and any one such stage does."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes) == EXIT_OK
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        other = dict(RunDir(run).manifest()["code"], commit="f" * 40)
        monkeypatch.setattr(scratch, "code_version", lambda: dict(other))
        stages = [
            CorpusStage("clustering", Recorder(), calls_engine=False),
            CorpusStage(PROBE, Recorder()),
        ]
        fakes.preflights.clear()
        resumed = command(
            tmp_path,
            corpus,
            fakes,
            resume=run.name,
            corpus_stages=stages,
            until=until,
        )
        assert resumed == EXIT_OK
        assert fakes.preflights == expected

    def test_a_control_file_shorter_than_counted_is_read_whole(
        self, tmp_path, fakes
    ):
        """The count of requests the driver began with stands for a file
        that only grows: one replaced since, holding fewer, is read
        whole."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        driver = Driver(corpus.folder, run)
        driver._asked_since = len(read_jsonl(run / CONTROL)) + 5
        request(run, "abort", reason="enough")
        assert driver._requests_since()[-1]["action"] == "abort"

    def test_two_preflight_limits_keep_an_abort_asked_during_the_first(
        self, tmp_path, fakes
    ):
        """An abort of the photographs asked during the first wait is
        honoured by the second, and carried into the invocation after it
        (EI)."""
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        waits = Waits(
            lambda: request(run, "abort", kind="media", reason="blurred"),
            *[None] * 8,
        )
        limited: list[int] = []

        def preflight(model):
            if len(limited) < 2:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.preflight = preflight
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, waits=waits, poll=60
        )
        assert resumed == EXIT_STOPPED
        assert len(limited) == 2
        assert outcome(run) == ("stopped", "kind:media aborted")

    def test_a_mid_run_limit_then_a_preflight_limit_keep_an_abort(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        waits = Waits(*[None] * 10)
        limited: list[int] = []

        def hook(what, name):
            if what == "chunk" and name == LETTER and not limited:
                limited.append(1)
                request(
                    driver.state_dir, "abort", kind="media", reason="blurred"
                )
                raise usage_limit(waits, minutes=1)

        def preflight(model):
            if len(limited) == 1:
                limited.append(2)
                raise usage_limit(waits, minutes=1)

        fakes.hook = hook
        fakes.preflight = preflight
        driver = a_run(tmp_path, corpus, fakes, waits=waits, poll=60)
        assert driver.run() == EXIT_STOPPED
        assert limited == [1, 2]
        assert outcome(driver.state_dir) == ("stopped", "kind:media aborted")

    def test_a_pause_asked_during_a_preflight_wait_is_carried(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        asked: list[str] = []

        def step():
            """Pause the critiques during the wait; once the pause is
            carried into the next invocation, resume them."""
            if not asked:
                asked.append("pause")
                request(run, "pause", stage="critique", reason="later")
            elif asked == ["pause"] and any(
                entry.get("carried")
                for entry in read_jsonl(run / CONTROL)
                if entry.get("action") == "pause"
            ):
                asked.append("resume")
                request(run, "resume", stage="critique")

        waits = Waits(*[step] * 10)
        limited: list[int] = []

        def preflight(model):
            if not limited:
                limited.append(1)
                raise usage_limit(waits, minutes=1)

        fakes.preflight = preflight
        resumed = command(
            tmp_path, corpus, fakes, resume=run.name, waits=waits, poll=60
        )
        assert resumed == EXIT_OK
        assert asked == ["pause", "resume"]

    @pytest.mark.parametrize(
        ("status", "words"), [(429, "rate-limited"), (529, "overloaded")]
    )
    def test_an_api_limit_status_refuses_the_run_to_try_again(
        self, tmp_path, fakes, status, words
    ):
        """The anthropic engine's own limit errors, once its retries are
        spent, carry the API status: the run is refused, to be tried
        again, never a traceback."""

        class Limited(Exception):
            status_code = status

        def preflight(model):
            raise Limited("limited")

        fakes.preflight = preflight
        driver = a_run(tmp_path, small(tmp_path), fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        assert refused.value.problems == [
            f"the API is {words} for {MODEL} (transcribe, effort low): "
            "try again later",
            f"the API is {words} for {MODEL} (critique, effort high): "
            "try again later",
        ]
        # every pair was tried
        assert len(fakes.preflights) == 2
        assert not driver.state_dir.exists()

    def test_through_the_engine_on_the_fake_cli(
        self, tmp_path, fakes, monkeypatch
    ):
        """The claude-code engine itself, on the fake CLI: the API refuses
        the call for a model the CLI does not support."""
        from tests.unit.test_claude_code_pinning import install_fake_cli
        from tests.unit.test_engine_limits import (
            UNSUPPORTED,
            Clock,
            LimitedCli,
        )

        clock = Clock()
        monkeypatch.setattr(
            llm, "_PACER", llm._Pacer(clock=clock, sleep=clock.sleep)
        )
        plain = install_fake_cli(monkeypatch, tmp_path)
        cli = LimitedCli(plain.projects, plain)
        monkeypatch.setattr(llm, "_run_process", cli)
        monkeypatch.setattr(llm, "make_client", MAKE_CLIENT)
        monkeypatch.setenv("YIZKR_LLM_MODEL", MODEL)
        cli.script = [UNSUPPORTED]
        driver = a_run(tmp_path, small(tmp_path), fakes)
        with pytest.raises(PreflightFailed) as refused:
            driver.run()
        problem = refused.value.problems[0]
        assert problem.startswith(
            f"the engine cannot run {MODEL} (transcribe, effort low)"
        )
        assert "version 2.1.280 or newer is required" in problem
        (call,) = cli.calls
        command = call[0]
        assert command[command.index("--model") + 1] == MODEL
        assert command[command.index("--effort") + 1] == "low"
        assert call[1]["input"] == preflight.PREFLIGHT_PROMPT
        assert not driver.state_dir.exists()


# -- the manifest -------------------------------------------------------------


class TestManifest:
    def test_it_records_a_scratch_run(self, tmp_path, fakes, monkeypatch):
        monkeypatch.setenv("YIZKR_CLAUDE_RESERVE", "0.4")
        corpus = small(tmp_path)
        driver = a_run(tmp_path, corpus, fakes, until="critique")
        assert driver.run() == EXIT_OK
        manifest = RunDir(driver.state_dir).manifest()
        assert manifest["run_id"] == "run-1"
        assert (manifest["mode"], manifest["project_stage"]) == (
            "scratch run",
            "development",
        )
        assert manifest["engine"] == {
            "name": "claude-code",
            "cli_version": CLI,
        }
        assert manifest["pacing"] == {"reserve": 0.4, "max_wait": 960.0}
        assert manifest["scratch"] == {
            "until": "critique",
            "canaries": [corpus.sha1(TEXT), corpus.sha1(PHOTO)],
            # the corpus stages registered, which a run stopped after the
            # per-document stages does not reach: it is not complete
            "corpus_stages": ["clustering"],
            "past_barrier_only": False,
            "complete": False,
        }
        files = sorted(d["file"] for d in manifest["documents"])
        assert files == sorted(corpus.texts)
        assert manifest["roles"]["extract"]["client"]["model"] == MODEL
        assert manifest["invocations"][-1]["outcome"] == "finished"

    def test_an_invocation_with_other_settings_is_refused(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        assert command(tmp_path, corpus, fakes, until="transcription") == 0
        (run,) = scratch.runs_in(runs_dir(tmp_path))
        before = (run / "run.json").read_bytes()
        with pytest.raises(RunSettingsConflict, match="config.review_effort"):
            command(tmp_path, corpus, fakes, review_effort="max")
        assert (run / "run.json").read_bytes() == before
        # what may change between invocations may change
        assert command(tmp_path, corpus, fakes, chunk_concurrency=1) == 0


# -- the runs directory -------------------------------------------------------


class TestRunsDirectory:
    def test_one_driver_at_a_time(self, tmp_path):
        runs = runs_dir(tmp_path)
        with (
            scratch.hold(runs),
            pytest.raises(ScratchRunInUse, match='"pid"'),
            scratch.hold(runs),
        ):
            pass
        assert (runs / scratch.LOCK_FILE).read_text() == ""
        assert (runs.stat().st_mode & 0o777) == 0o700
        with scratch.hold(runs):
            pass

    def test_the_command_is_refused_while_another_driver_holds_the_runs(
        self, tmp_path, fakes
    ):
        corpus = small(tmp_path)
        runs = runs_dir(tmp_path)
        with scratch.hold(runs), pytest.raises(ScratchRunInUse):
            command(tmp_path, corpus, fakes)
        assert scratch.runs_in(runs) == []
        assert [path.name for path in runs.iterdir()] == [scratch.LOCK_FILE]
        assert fakes.calls == []

    def test_a_runs_directory_it_cannot_use_is_refused(self, tmp_path):
        a_file = tmp_path / "a-file"
        a_file.write_text("")
        for runs in (a_file, a_file / "runs"):
            with (
                pytest.raises(ScratchRefused, match="cannot be the runs"),
                scratch.hold(runs),
            ):
                pass
        closed = tmp_path / "closed"
        closed.mkdir()
        closed.chmod(0o500)
        try:
            if os.access(closed, os.W_OK):
                pytest.skip("this user writes to any directory")
            with (
                pytest.raises(ScratchRefused, match="cannot be the runs"),
                scratch.hold(closed),
            ):
                pass
        finally:
            closed.chmod(0o700)

    def test_a_runs_directory_open_to_others_is_refused_and_left_alone(
        self, tmp_path
    ):
        """The driver makes private only the runs directory it makes: one
        that exists keeps its mode, and is refused when others can read or
        write it (a home directory, say)."""
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(0o750)
        with (
            pytest.raises(ScratchRefused, match="open to other users"),
            scratch.hold(shared),
        ):
            pass
        assert stat.S_IMODE(shared.stat().st_mode) == 0o750
        assert list(shared.iterdir()) == []
        private = tmp_path / "private"
        private.mkdir()
        private.chmod(0o700)
        with scratch.hold(private):
            pass
        made = tmp_path / "made" / "runs"
        with scratch.hold(made):
            pass
        assert stat.S_IMODE(made.stat().st_mode) == 0o700

    def test_a_runs_directory_git_would_track_is_refused(
        self, tmp_path, monkeypatch
    ):
        if shutil.which("git") is None:
            pytest.skip("no git")
        repo = tmp_path / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text("var/\n")
        monkeypatch.chdir(repo)
        for runs in (Path("."), repo / "runs", repo / "var-scratch"):
            with (
                pytest.raises(ScratchRefused, match="git work tree"),
                scratch.hold(runs),
            ):
                pass
        assert sorted(p.name for p in repo.iterdir()) == [".git", ".gitignore"]
        # the ignored directory itself, not made yet, and one inside it
        for runs in (Path("var"), Path("var/scratch")):
            with scratch.hold(runs):
                pass
            assert (repo / runs / scratch.LOCK_FILE).is_file()

    def test_the_command_resumes_the_latest_run_unless_it_went_to_the_end(
        self, tmp_path
    ):
        runs = runs_dir(tmp_path)
        runs.mkdir()
        assert scratch.choose_run(runs).parent == runs  # a new one
        older = runs / "20260927T090000Z-0000aa"
        newer = runs / "20260928T090000Z-0000aa"
        for path, complete in ((older, False), (newer, True)):
            RunDir(path).update_manifest(
                run_id=path.name,
                mode="scratch run",
                scratch={"complete": complete},
            )
        chosen = scratch.choose_run(runs)
        assert chosen not in (older, newer) and chosen.name > newer.name
        RunDir(newer).update_manifest(scratch={"complete": False})
        assert scratch.choose_run(runs) == newer
        assert scratch.choose_run(runs, resume=older.name) == older
        assert scratch.choose_run(runs, resume=str(older)) == older
        assert scratch.choose_run(runs, resume=scratch.LATEST) == newer
        assert scratch.choose_run(runs, new=True) not in (older, newer)
        with pytest.raises(ScratchRefused, match="no run there"):
            scratch.choose_run(runs, resume="20260101T000000Z-000000")
        # the latest directory there is no scratch run: the command takes
        # the latest scratch run, and --resume refuses the other
        state = runs / "20260929T090000Z-0000aa"
        RunDir(state).update_manifest(run_id="x", mode="a foreign mode")
        assert scratch.choose_run(runs) == newer
        with pytest.raises(ScratchRefused, match="not a scratch run"):
            scratch.choose_run(runs, resume=state.name)

    def test_a_run_is_resumed_only_from_its_own_runs_directory(self, tmp_path):
        """One driver at a time holds a runs directory, so a run in another
        is refused, and the refusal names the runs directory to hold."""
        runs, elsewhere = runs_dir(tmp_path), tmp_path / "elsewhere"
        run = elsewhere / "20260928T090000Z-0000aa"
        RunDir(run).update_manifest(run_id=run.name, mode="scratch run")
        with pytest.raises(ScratchRefused) as refused:
            scratch.choose_run(runs, resume=str(run))
        assert f"--runs {elsewhere} --resume {run.name}" in str(refused.value)
        assert scratch.choose_run(elsewhere, resume=str(run)) == run

    def test_new_run_ids_sort_as_the_runs_start(self, tmp_path):
        runs = runs_dir(tmp_path)
        ids = []
        for _ in range(5):
            ids.append(scratch.new_run_id(runs))
            (runs / ids[-1]).mkdir(parents=True)
        assert ids == sorted(ids) and len(set(ids)) == 5
        assert all(re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{6}", i) for i in ids)


# -- the command line ---------------------------------------------------------


def cli_run(*argv: str) -> int:
    args = cli.build_parser().parse_args(list(argv))
    return args.func(args)


class TestCommandLine:
    def a_run_dir(self, tmp_path) -> Path:
        run = runs_dir(tmp_path) / "20260928T090000Z-0000aa"
        document = {"sha1": "a" * 40, "file": "a.png", "kind": "media"}
        RunDir(run).start(
            run_id=run.name,
            mode="scratch run",
            documents=[document | {"stages": ["transcription"]}],
        )
        return run

    def test_watch_follows_the_latest_run(self, tmp_path, monkeypatch):
        run = self.a_run_dir(tmp_path)
        seen = {}

        def watch(path, **kwargs):
            seen.update(kwargs, path=Path(path))
            return 0

        monkeypatch.setattr(monitor, "watch", watch)
        runs = str(runs_dir(tmp_path))
        assert cli_run("scratch", "watch", "--runs", runs, "--once") == 0
        assert seen == {
            "path": run,
            "interval": 2.0,
            "once": True,
            "page": True,
            "serve": None,
        }
        assert cli_run("scratch", "watch", str(run), "--no-page") == 0
        assert seen["page"] is False
        with pytest.raises(SystemExit, match="no run there"):
            cli_run("scratch", "watch", "nothing", "--runs", runs)
        seen.clear()
        serve = ("--interval", "5", "--serve", "127.0.0.1:0")
        assert cli_run("scratch", "watch", str(run), *serve) == 0
        assert seen == {
            "path": run,
            "interval": 5.0,
            "once": False,
            "page": True,
            "serve": "127.0.0.1:0",
        }

    def test_pause_resume_and_abort_write_the_control_file(
        self, tmp_path, capsys
    ):
        run = self.a_run_dir(tmp_path)
        runs = str(runs_dir(tmp_path))
        reason = "the photographs look wrong"
        pause = ("scratch", "pause", "--runs", runs, "--kind", "media")
        assert cli_run(*pause, "--reason", reason) == 0
        out = capsys.readouterr().out
        # with no run named, it says which run it wrote to
        assert f"pause requested for kind:media of run {run.name}: " in out
        assert "now paused" in out
        assert cli_run("scratch", "abort", str(run), "--kind", "media") == 0
        again = f"yizkr scratch run --runs {run.parent} --resume {run.name}"
        assert again in capsys.readouterr().out
        # a resume does not lift an abort, so none is written
        assert cli_run("scratch", "resume", str(run), "--kind", "media") == 1
        out = capsys.readouterr().out
        assert "invoke the run again" in out and again in out
        written = [
            (r["action"], r["scope"], r["by"], r["reason"])
            for r in read_jsonl(run / CONTROL)
            if r["action"] != "start"
        ]
        assert written == [
            ("pause", "kind:media", "operator", reason),
            ("abort", "kind:media", "operator", ""),
        ]
        assert cli_run("scratch", "pause", str(run), "--stage", "flags") == 0
        out = capsys.readouterr().out
        assert "no document the run knows has this slice" in out
        with pytest.raises(SystemExit, match="no spaces"):
            cli_run("scratch", "pause", str(run), "--stage", "a b")

    def test_run_takes_the_corpus_and_the_never_ingest_list(
        self, tmp_path, monkeypatch
    ):
        # the default runs directory and cache are relative: keep them here
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "corpus"
        folder.mkdir()
        exclusions = tmp_path / "never-ingest.txt"
        exclusions.write_text("# none\n")
        monkeypatch.setenv("YIZKR_CORPUS_DIR", str(folder))
        monkeypatch.delenv("YIZKR_EXCLUDE_FILE", raising=False)
        monkeypatch.setenv("YIZKR_ENV_FILE", str(tmp_path / "no.env"))
        seen = {}

        def scratch_run(corpus, **options):
            seen.update(options, corpus=corpus)
            return 0

        monkeypatch.setattr(scratch, "scratch_run", scratch_run)
        # no never-ingest list: refused before the driver is asked
        with pytest.raises(SystemExit, match="never-ingest list"):
            cli_run("scratch", "run")
        assert seen == {}
        monkeypatch.setenv("YIZKR_EXCLUDE_FILE", str(exclusions))
        argv = ["--until", "extraction", "--refresh", "extract", "--resume"]
        argv += ["--extract-model", "inherit", "--min-free", "0.5"]
        assert cli_run("scratch", "run", *argv) == 0
        assert seen["corpus"] == folder
        assert (seen["resume"], seen["new"]) == (scratch.LATEST, False)
        assert (seen["until"], seen["refresh"]) == ("extraction", ["extract"])
        assert seen["extract_model"] is None
        assert seen["min_free"] == 1024**3 // 2
        assert seen["exclusions"].source == exclusions
        assert seen["runs"] == scratch.DEFAULT_RUNS
        assert seen["cache_dir"] == Path("var/llm-cache")

    def test_run_passes_on_every_option(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "corpus"
        folder.mkdir()
        exclusions = tmp_path / "never-ingest.txt"
        exclusions.write_text("# none\n")
        # the never-ingest list comes from the env file --env-file names
        env = tmp_path / "fictional.env"
        env.write_text(f"YIZKR_EXCLUDE_FILE={exclusions}\n")
        monkeypatch.delenv("YIZKR_EXCLUDE_FILE", raising=False)
        monkeypatch.delenv("YIZKR_CORPUS_DIR", raising=False)
        seen = {}

        def scratch_run(corpus, **options):
            seen.update(options, corpus=corpus)
            return 0

        monkeypatch.setattr(scratch, "scratch_run", scratch_run)
        argv = [
            "--env-file", str(env), "scratch", "run",
            "--corpus", str(folder), "--runs", "my-runs", "--new",
            "--until", "critique", "--refresh", "transcribe",
            "--refresh", "critique", "--cache", "my-cache",
            "--language", "de", "--fallback-language", "fr",
            "--chunk-concurrency", "5", "--extract-effort", "medium",
            "--review-effort", "max", "--extract-model", "claude-opus-5-5",
            "--min-free", "3",
        ]  # fmt: skip
        assert cli_run(*argv) == 0
        options = dict(seen)
        assert options.pop("exclusions").source == exclusions
        assert options == {
            "corpus": folder,
            "runs": Path("my-runs"),
            "resume": None,
            "new": True,
            "until": "critique",
            "refresh": ["transcribe", "critique"],
            "cache_dir": Path("my-cache"),
            "env_file": env,
            "language": "de",
            "fallback_language": "fr",
            "chunk_concurrency": 5,
            "extract_effort": "medium",
            "review_effort": "max",
            "extract_model": "claude-opus-5-5",
            "min_free": 3 * 1024**3,
        }

    @pytest.mark.parametrize("size", ["nan", "inf", "-1", "two"])
    def test_min_free_is_a_finite_size(self, tmp_path, capsys, size):
        with pytest.raises(SystemExit) as refused:
            cli_run("scratch", "run", "--min-free", size)
        assert refused.value.code == 2
        assert "finite and 0 or more" in capsys.readouterr().err

    def test_run_says_why_it_refused(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "corpus"
        folder.mkdir()
        exclusions = tmp_path / "never-ingest.txt"
        exclusions.write_text("")
        monkeypatch.setenv("YIZKR_EXCLUDE_FILE", str(exclusions))
        monkeypatch.setenv("YIZKR_ENV_FILE", str(tmp_path / "no.env"))

        def refused(corpus, **options):
            raise PreflightFailed(["the claude CLI has no login"])

        monkeypatch.setattr(scratch, "scratch_run", refused)
        assert cli_run("scratch", "run", "--corpus", str(folder)) == 1
        assert "no login" in capsys.readouterr().err

        def paused(corpus, **options):
            raise CliVersionMismatch("the claude CLI changed")

        monkeypatch.setattr(scratch, "scratch_run", paused)
        assert cli_run("scratch", "run", "--corpus", str(folder)) == 2
        assert "CLI changed" in capsys.readouterr().err

        def conflict(corpus, **options):
            raise RunSettingsConflict(folder, [("code.commit", "a", "b")])

        monkeypatch.setattr(scratch, "scratch_run", conflict)
        assert cli_run("scratch", "run", "--corpus", str(folder)) == 1
        assert "yizkr scratch run --new" in capsys.readouterr().err
