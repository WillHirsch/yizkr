"""The run report: what a run did, per stage and per document, read from
its run directory (`yizkr scratch report`; ADR-0025 §3).

It reports a run that went to the end, one still running, and one that
stopped short (stopped by the control file, paused, interrupted, refused,
failed or killed): every count is what the run directory holds as it is
read. It reads the run directory, and the model manifest for the names
report.md may give claims and entities (claims.load_vocabulary) and for
which properties a document states of itself or of what it places
(model.schema.load_acceptance); never
the wiki, the engine, the LLM cache or the corpus:

    run.json         the plan (each document's SHA-1, file, kind and
                     stages), what shapes the run, and each invocation's
                     start, end and outcome
    events.jsonl     stage, cache, call, failure and invocation events
    alerts.jsonl     the anomaly checks' alerts
    control.jsonl    pause, resume and abort requests
    <document>/      a document's state.json and its views:
                     transcription.json, batch.json, critique.json and
                     the extraction's extraction/coverage.json, and of
                     its side output extraction/place_links.json only
                     the local IDs and indices of the rows it derived
    excerpts/<sha1>/ the same, for an image a PDF or a deck places on a
                     page or a slide, read as a document of its own
                     (ADR-0008)
    corpus/<stage>/  a corpus stage's outputs: the clustering stage's
                     identity-map.json, and the record.json of the
                     write, place and site stages

The logs are read a line at a time and folded as they are read, so a long
run's log is never held in memory. They are read as rundir.run_state
reads them: run.json before the events and again after them, and all of
it again, a few times at most, while an invocation starts or ends in
between. The current invocation's recorded owner is checked for liveness,
using the same rule as the live monitor and run_state. Unfinished work is
interrupted when that owner has exited, and unknown when its liveness
cannot be established. A run.json that cannot be read or holds no JSON
object, and an event log that cannot be read, are refused (ReportError);
any other field of another shape than the pipeline writes counts as
nothing, and the report goes on.

**Per stage**, each document's stage is pending (held, while the control
file holds it), running, unknown, interrupted, computed, reused, needs
attention or failed, as its latest events leave it. Computed: the engine
answered at least one of its calls, or it makes none (a text file's
transcription, the GEDCOM adapter). Reused: the LLM cache answered every
call it made, by the answers' reasons (`key match`, `adopted`), or its view
came from before the run's events and stands (`view current`). A view that one
invocation made and a later one reuses counts as the one that made it,
so a resumed run's stages keep how the run came by them. A completed
stage with attention reasons needs attention whichever way it came about,
as in the monitor.
What forced a computed stage to the engine is what the cache's events
record of its calls: each miss's reason (`absent`, `rejected`,
`refresh`) and each replay of a conversation's opening turn (`replay`, or
`replay changed` when it answered otherwise). The components of a missed
call's key are kept in the cache's entry, not in the run directory, and
which of them changed shows only against a baseline run (ADR-0032 §11).

**Assignment admission.** Each planned document's transcription and batch
are also read as the assignment path reads them, as a `Transcription` and
a `ClaimBatch`, and counted as that path's own checks take them
(`_admission`): each mention as review_mentions.observe_mentions observes
it, and each claim's support as claim review's source-location check
(claim_review.locate_support) locates it. Both read their arguments alone.
A view that is not of the models' shape, as one an older run made may not
be, counts its document among those whose views cannot be read; every
planned document is counted, under how it stands for the checks.

**Outputs.** `write_report` writes three files into the run directory's
REPORT_DIR, a folder made private to its owner and opened once: each file
is written through the folder as it was opened, never through its path
again. No document's directory can take that name: the orchestrator
names them by slugs, which never start with a dot, and a directory it
sets aside by `.<name>.superseded-<n>`.

    report.json  everything the report holds: the aggregates, every
                 document's stages, calls, views, alerts and reasons,
                 and the place links refused as cycles
    report.html  the same as one self-contained page (inline style, no
                 script), with a drill-down per document
    report.md    the aggregates alone, for an issue or a PR

report.json and report.html hold file names, and reasons that can quote a
document, so they stay in the run directory, local-only data as the rest
of it is (docs/AGENT_PROTOCOL.md §6). report.md is rendered from the
aggregates alone (`aggregate`), which hold counts, rates, times and the
names of the pipeline's own vocabulary: never a document's name, a file
name, a path, a label, an excerpt, a quote, or a number a document gives.
Every name in them is checked against a fixed vocabulary (stages, kinds,
roles, statuses, reasons, the anomaly checks) or the model manifest
(properties and item keys), and one it does not know is counted as
OTHER; an exception is named by its class alone. No document appears in
them, not even by its SHA-1, and neither does the never-ingest list's
hash, which a short list could be recovered from by guessing, nor the
hash of the code's difference from its commit, which a small difference
could be confirmed by. The aggregates count documents per language, but
report.md leaves that table out and says the counts are in the local
report alone: the codes would list the languages the corpus is written
in, which the operator keeps private (their anomaly thresholds name
them). No other line of report.md names a language: an alert is counted
by its check and stage, never by its value or limit. The place links
extraction derived are counted by their coverage's counts, its reasons
folded into the step's vocabulary (LEFT_OUT_REASONS); their side output
is read only for the local IDs and indices of the rows derived, never
for the names it gives the links left out, and those are read for the
joins alone: none of them is stored.

Some counts need what the run directory does not hold, and the report
says so (NOT_AVAILABLE) rather than count none: depicts proposals, since
face detection is never a stage of a scratch run; the place stage's
questions and links, until the run's place stage has run (its record in
CORPUS_DIR/places/ gives them); different-source contradictions, until
the run's site stage has counted them on the written graph (its record
in CORPUS_DIR/site/ gives their total and their count by property, and
a record of a site stage that did not count them gives none); and flags
by tier and class, until a stage makes them (`_flags` is where the
report reads them); and the place links extraction derived, until an
extraction of the run has counted them in its coverage
(`_aggregate_place_links`).
A corpus stage's attention reasons are shown by
label alone, never counted: each is one reason of the stage's one
attempt, and its figures are in the section of what the stage made
(the clustering stage's in Clusters). The links the
place stage refused as each would close a cycle are counted in the
aggregates and named, by their places' labels and their documents, in
report.json and report.html alone (`place_cycles`).
"""

from __future__ import annotations

import contextlib
import html
import json
import os
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from yizkr.claims import (
    CONFIRMED_FORM,
    CONTAINER_REASONS,
    MENTION_FORM,
    MENTION_KIND,
    PLACED_FORM,
    RECORD_FORM,
    REJECT_REASONS,
    SOURCE_FORM,
    SUBJECT_FORMS,
    ClaimBatch,
    JudgementNote,
    PersonStructure,
    PlaceStructure,
    load_vocabulary,
)
from yizkr.core.file_writes import staging_path
from yizkr.model.schema import load_acceptance
from yizkr.pipeline.anomalies import (
    ERROR_EVENT,
    OUTPUT_LIMIT_REACHED,
    RECHECK_EVENT,
    Checks,
    derived_claims,
    route,
)
from yizkr.pipeline.claim_review import (
    LOCATION_REFUSALS,
    ClaimRefused,
    locate_support,
)
from yizkr.pipeline.claim_statements import REFUSAL_REASONS
from yizkr.pipeline.clustering import WEDDING_KINDS
from yizkr.pipeline.critique import (
    AXES,
    CATEGORIES,
    Finding,
    artifact_places,
    claim_of,
)
from yizkr.pipeline.critique import entry as critique_entry
from yizkr.pipeline.document_state import (
    EXCERPT,
    EXCERPTS_DIR,
)
from yizkr.pipeline.fingerprints import local_refs
from yizkr.pipeline.llm import OUTPUT_LIMIT, ROLE_STAGES, USAGE_TOKENS
from yizkr.pipeline.monitor import (
    _CLASS_NAME,
    _duration,
    _exception_name,
    _seconds,
    _time,
    _value,
    failure_label,
    reason_label,
)
from yizkr.pipeline.place_links import REASONS as LINK_REASONS
from yizkr.pipeline.place_links import SIDE_OUTPUT as LINKS_SIDE_OUTPUT
from yizkr.pipeline.review_mentions import (
    OBSERVATION_LIMITATIONS,
    observe_mentions,
)
from yizkr.pipeline.rundir import (
    ALERTS,
    CACHE_EVENTS,
    CALL,
    CANCELLED,
    CONTROL,
    DOCUMENT_FAILED,
    DONE,
    EVENTS,
    FAILED,
    INTERRUPTED,
    MANIFEST,
    NEEDS_ATTENTION,
    OUTCOMES,
    PENDING,
    RUN_END,
    RUN_INTERRUPTED,
    RUN_START,
    RUNNING,
    SET_ASIDE,
    STAGE_EVENTS,
    UNKNOWN,
    Invocations,
    InvocationState,
    invocation_of,
    invocation_records,
    invocation_stage_state,
)
from yizkr.pipeline.scratch import BARRIER, CORPUS_DIR, CORPUS_STAGES
from yizkr.pipeline.stage_planning import (
    DOCUMENT_STAGES,
    MODEL_ROLES,
    STAGES,
    VIEWS,
)
from yizkr.pipeline.stages import read_jsonl
from yizkr.pipeline.transcribe import Transcription
from yizkr.staticsite import RELEASE_CAUSES, UNSTATED_KIND

# the version of report.json's layout
FORMAT = 1
# the folder of the run directory the report is written into, and its files
REPORT_DIR = ".report"
JSON_FILE = "report.json"
HTML_FILE = "report.html"
MARKDOWN_FILE = "report.md"

# what a count shows when the run directory cannot give it, and what a
# stage no event names shows
NOT_AVAILABLE = "not available"
NOT_RUN = "not run"
# what a name the aggregates do not know is counted as
OTHER = "other"
# the value type of a claim of unknown value (claims.UnknownValue)
UNKNOWN_TYPE = "unknown"

# how a completed stage came about
COMPUTED = "computed"
REUSED = "reused"
VIEW_CURRENT = "view current"
KEY_MATCH = "key match"
# what forced a computed stage to the engine, besides a miss's reason
NO_CALL = "no call"
NO_CACHE = "no cache"
REPLAY = "replay"
REPLAY_CHANGED = "replay changed"
# a pending stage that the control file holds, as the report counts it
HELD = "held"
KILLED = "killed"
# the stage an alert on the run as a whole names
RUN = "run"
# whether the run's call events carry what the calls used
RECORDED = "recorded"

# the clustering stage and its output (in CORPUS_DIR/<stage>/)
CLUSTERING = "clustering"
IDENTITY_MAP = "identity-map.json"
IDENTITY_MAP_FORMAT = 1
# the write stage and its record of what it wrote (in CORPUS_DIR/<stage>/)
WRITE_STAGE = "write"
WRITE_RECORD = "record.json"
# the place stage, which keeps its counts and the links it refused in a
# record of the same name
PLACE_STAGE = "places"
# the site stage, whose record of the same name keeps the different-source
# disagreements it counted on the written graph
SITE_STAGE = "site"
# the counts of the place stage's record, as the report names them
PLACE_COUNTS = {
    "questions": "questions",
    "unnamed": "links_left_out_unnamed",
    "calls": "calls",
    "answered": "answered",
    "uncertain": "uncertain",
    "written": "links_written",
    "referenced": "links_referenced",
    "present": "already_present",
    "record_only": "record_only_links",
    "record_only_written": "record_only_links_written",
    "unresolved": "links_unresolved",
    "schema_rejected": "rejected_by_schema",
    "cycles": "refused_cycles",
    "conflicts": "refused_conflicts",
    "unanswered": "unanswered",
}

# how many times the report reads run.json and the events while an
# invocation starts or ends as it reads them, as run_state reads them
_READS = 5

# -- the aggregates' vocabulary -----------------------------------------------
#
# Every name report.md shows comes from these, from the model manifest or
# from the anomaly checks' own names; any other name is OTHER.

KINDS = frozenset(DOCUMENT_STAGES)
DOCUMENT_STAGE_NAMES = frozenset(
    stage for stages in DOCUMENT_STAGES.values() for stage in stages
)
# the roles calls are made in: the models', and the scratch run's
# adjudication of ambiguous pairs and place stage, whose calls the run's
# events name apart
ADJUDICATION = "adjudication"
ROLES = frozenset(MODEL_ROLES) | {ADJUDICATION, PLACE_STAGE}
MODES = frozenset({"scratch run"})
PROJECT_STAGES = frozenset({"development", "kept"})
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
ENGINES = frozenset({"claude-code", "anthropic"})
RUN_STATES = frozenset(OUTCOMES) | {"running", UNKNOWN, "ended", "not started"}
INVOCATION_ENDS = frozenset(OUTCOMES) | {"running", UNKNOWN, KILLED}
LIVENESS_REASONS = frozenset(
    {
        "invocation has no verifiable process identity",
        "local process context is unavailable",
        "invocation belongs to another host, boot or PID namespace",
        "invocation process no longer exists",
        "invocation process identity cannot be read",
        "invocation PID now belongs to another process",
        "invocation process has exited",
    }
)
STATUSES = frozenset(
    {
        PENDING,
        HELD,
        RUNNING,
        UNKNOWN,
        INTERRUPTED,
        CANCELLED,
        DONE,
        NEEDS_ATTENTION,
        FAILED,
    }
) | {NOT_RUN}
ROUTES = frozenset(
    {"llm-vision", "pdf-pages", "text-file", "pptx-adapter", "correction"}
)
# the route of a deck's transcription (transcribe.DECK_ENGINE)
DECK = "pptx-adapter"
# how a page of a container read page by page is read
# (yizkr.pipeline.containers)
PAGE_METHODS = frozenset(
    {"text-layer", "slide-xml", "vision", "none", "image-source"}
)
RESOLUTIONS = frozenset({"record", "detected", "fallback", "override"})
HIT_REASONS = frozenset({KEY_MATCH, "adopted"})
MISS_REASONS = frozenset({"absent", "rejected", "refresh"})
FORCED = MISS_REASONS | {NO_CALL, NO_CACHE, REPLAY, REPLAY_CHANGED}
REUSE_REASONS = HIT_REASONS | {VIEW_CURRENT}
CALL_OUTCOMES = frozenset(
    {"ok", "error", "paused", "interrupted", "cancelled"}
)
HOLDS = frozenset(
    {
        "usage limit",
        "reserve",
        "rate limit",
        "overloaded",
        "usage credits",
        "closed",
    }
)
REQUESTERS = frozenset({"operator", "monitor", "anomaly"})
ACTIONS = frozenset({"pause", "resume", "abort"})
FALLBACK_TIERS = frozenset({"manifest", "segmentation"})
# the leading labels of the reasons claims.set_aside_structure (`schema`)
# and claims.structure_problems set a mention record aside by (ADR-0035 §5)
SET_ASIDE_REASONS = frozenset(
    {
        "schema",
        "kind",
        "addition",
        "initial",
        "no name part",
        "no toponym",
    }
)
# the leading labels of the readings coverage.json counts among the same
# reasons, which set nothing aside (ADR-0035 §5): `dropped` (a name part
# dropped for an empty string, which leaves the record standing when what
# is left can stand), `read as text` (an entry of a list of strings
# written as an object holding its text, read as that text) and
# `label and container` (a place's written name that is its label and one
# of its containers, which adds only that container); the report counts
# them apart from the reasons records were set aside by
READING_REASONS = frozenset({"dropped", "read as text", "label and container"})
# the reason an entity's judgement note is set aside by (ADR-0035 §5),
# which coverage.json counts among the records' reasons, once a note
NOTE_SET_ASIDE = "note"
# a judgement note's categories (ADR-0035 §4)
NOTE_CATEGORIES = frozenset(
    get_args(JudgementNote.model_fields["category"].annotation)
)
# a mention record's label statuses (ADR-0035 §2.1, §2.2)
RECORD_STATUSES = frozenset(
    status
    for model in (PersonStructure, PlaceStructure)
    for status in get_args(model.model_fields["status"].annotation)
)
MAP_STATES = frozenset({"read", "missing", "unreadable"})
# what the assignment path's own checks make of a planned document's saved
# views (`_admission`): its mentions by their observation
# (review_mentions.observe_mentions), anchored or by the limitation that
# leaves one unanchored; its claims by claim review's source-location check
# (claim_review.locate_support), located, refused by it, or of a document
# with no reading (claim review's own code); and its claims by whether their
# local references are anchored, every one of them, not all, or there are
# none
ANCHORED = "anchored"
MENTION_OUTCOMES = (ANCHORED, *OBSERVATION_LIMITATIONS)
LOCATED = "located"
NO_READING = "no_reading"
CLAIM_OUTCOMES = (LOCATED, NO_READING, *LOCATION_REFUSALS)
REFERENCE_STATES = ("anchored", "not_anchored", "no_local_reference")
# how a planned document stands for those checks: observed; no batch view
# of a completed stage; a view of a completed stage that is missing, cannot
# be read, or is not the model the assignment path reads it as; or products
# observe_mentions refuses to observe
OBSERVED = "observed"
NO_BATCH = "no_batch"
UNREADABLE = "unreadable"
UNOBSERVABLE = "unobservable"
ADMISSION_STATES = (OBSERVED, NO_BATCH, UNREADABLE, UNOBSERVABLE)
# what an extraction's coverage counts of the container mentions and link
# claims its merge derived from the place records
# (place_links.Derivation.counts), with the links left out by reason
LINK_COUNTS = (
    "mentions_added",
    "claims_derived",
    "links_claimed",
    "links_restated",
    "links_left_out",
)
# every reason a link is left out for: the step's own (place_links.REASONS),
# the limitation observe_mentions gives an end it does not anchor, or the
# refusal of claim review's source-location check
LEFT_OUT_REASONS = frozenset(
    (*LINK_REASONS, *OBSERVATION_LIMITATIONS, *LOCATION_REFUSALS)
)
# why an extraction's coverage gives no such counts (_links_uncounted)
LINKS_UNCOUNTED = ("predating", "line_range", "empty_container")
# the strategy the coverage of an empty container's extraction names, which
# prepares an empty batch without a model call (text_stages.extract)
EMPTY_CONTAINER = "empty-container"
# the leading labels of the reasons stages give an output that needs
# attention: the extraction's fallback tiers and empty batches, and the
# clustering stage's clusters left unmerged and pairs left undecided
ATTENTION_LABELS = frozenset(
    {
        "entity manifest fell back to line-range segmentation",
        "segmentation fell back to line windows",
        "no claims extracted",
        "ambiguous clusters not merged",
        "conflicting clusters not merged",
        "ambiguous pairs to adjudicate",
        "hub keys not blocked on",
        # what the adjudication of ambiguous pairs left undecided or
        # refused (yizkr.pipeline.adjudication)
        "adjudicated pairs without a verdict",
        "adjudication answers refused",
        "adjudication answers in conflict",
        # a container's image its reading does not read on its own
        # (presentation.UNREAD_IMAGE, and a PDF's image PDFium cannot give)
        "image not read on its own",
        # an image whose own reading the check failed
        # (transcribe.READING_FAILED)
        "image reading failed the check",
        "slide visual reading unsupported",
    }
)
# the leading labels of a document's failure outside its stages; any
# other failure is shown by the exception it names
FAILURE_LABELS = frozenset(
    {
        "its source cannot be read",
        "its state.json cannot be read",
        "its state could not be saved",
    }
)
CHECKS = frozenset(name.replace("_", "-") for name in Checks.model_fields)
CHECKS = CHECKS | {"anomaly-config"}
# the checks registration raises as alerts of the write, and the stage they
# name: a copy of yizkr.pipeline.registrar.REGISTRATION_CHECKS, which a unit
# test keeps equal to it
REGISTRATION_CHECKS = frozenset({"shared-file", "unhashed-title"})
CHECKS = CHECKS | REGISTRATION_CHECKS
WRITE = "write"

_RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{1,32}")
_STAGE = re.compile(r"[a-z][a-z0-9-]{0,39}")
_LANGUAGE = re.compile(r"[a-z]{2,3}(?:-(?:[a-z]{2}|[0-9]{3}))?")
# a full model id: lowercase words and numbers, a version among them
_MODEL = re.compile(
    r"[a-z][a-z0-9.-]{0,60}[0-9][a-z0-9.-]{0,20}(?:\[[a-z0-9]+\])?"
)
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){0,3}(?:[-+][A-Za-z0-9.]{1,20})?")
_HEX = re.compile(r"[0-9a-f]{12,64}")
_PREFIX = re.compile(r"[0-9a-f]{4,40}")
_QID = re.compile(r"Q[1-9][0-9]*")
_STOP = re.compile(r"(run|stage:[a-z][a-z0-9-]*|kind:[a-z]+) (paused|aborted)")
# the claims a failed extraction's reason says it could not use
# (chunking.ExtractionFailed), read as the anomaly checks read them
_FAILED_EXTRACTION = "ExtractionFailed: "
_EVERY_CLAIM_REJECTED = re.compile(
    r"validation rejected every claim \((\d+)\)"
)
_UNREAD_OBJECTS = re.compile(r"(\d+) unreadable objects? in the chunk answers")


class ReportError(RuntimeError):
    """The run directory cannot be reported: it holds no run.json, its
    event log cannot be read, or the report cannot be written."""


# -- reading ------------------------------------------------------------------


def _lines(path: Path) -> Iterator[dict]:
    """The entries of an append-only log, one at a time, as
    stages.read_jsonl reads it (split at newlines only; a blank line, a
    torn one, and one that holds no JSON object or is nested too deeply
    for the decoder are skipped), without holding the log in memory.
    Nothing for a path that holds no file; OSError for a file that cannot
    be read."""
    if not path.is_file():
        return
    with open(path, "rb") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                entry = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                continue
            if isinstance(entry, dict):
                yield entry


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _count(value: Any) -> int:
    """A count an output gives: a whole number, at least 0; else 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _counted(value: Any) -> int | None:
    """A count an output gives: a whole number, at least 0; else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _tally(value: Any) -> dict[str, int] | None:
    """A {name: count} an output gives, less each entry whose count is no
    count (`_counted`); None when it gives none."""
    if not isinstance(value, dict):
        return None
    return {
        name: count
        for name, count in value.items()
        if isinstance(name, str) and _counted(count) is not None
    }


def _list(value: Any) -> list:
    """A list a file gives, or none: whatever else a field holds counts
    as nothing."""
    return value if isinstance(value, list) else []


class _Unreadable:
    """A file that is there but cannot be read, or holds no JSON."""

    def __init__(self, why: str) -> None:
        self.why = why


def _json(path: Path) -> Any:
    """The JSON the file at `path` holds; None when there is no file; an
    _Unreadable when it cannot be read or parsed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as exc:
        return _Unreadable(type(exc).__name__)
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        return _Unreadable(type(exc).__name__)


# -- the events ---------------------------------------------------------------


@dataclass
class Attempt:
    """One stage of one document, or one corpus stage, as its latest
    events leave it, with the calls of its latest attempt: the engine's
    (the cache's misses by reason, and replays of a conversation's
    opening turn), the cache's answers by reason, and the engine's call
    events. `made` says that the view which stands was made by an attempt
    the events hold: a later invocation that reuses it (a `reused`
    event) leaves how it was made, and its calls, as they were."""

    status: str = PENDING
    invocation: str | None = None
    since: datetime | None = None
    held: bool = False
    reason: str | None = None
    how: str | None = None
    made: bool = False
    attention: tuple[str, ...] = ()
    started: int = 0
    seconds: float | None = None
    engine: int = 0
    hits: Counter = field(default_factory=Counter)
    misses: Counter = field(default_factory=Counter)
    replays: int = 0
    changed: int = 0
    calls: int = 0

    def begin(self) -> None:
        self.engine = self.replays = self.changed = self.calls = 0
        self.hits, self.misses = Counter(), Counter()

    @property
    def shown_status(self) -> str:
        """The status, with a pending stage the control file holds shown
        as HELD."""
        return HELD if self.status == PENDING and self.held else self.status

    def reuse_reason(self) -> str:
        """How a completed attempt came about: COMPUTED when the engine
        was asked, or no call was made; else the reasons the cache
        answered with, joined."""
        if self.engine or not self.hits:
            return COMPUTED
        return " + ".join(sorted(self.hits))

    def forced(self) -> str:
        """What sent a computed attempt to the engine: its misses' reasons
        and its replays, joined; NO_CACHE for calls that reached the
        engine with no cache between; NO_CALL when it made none."""
        reasons = set(self.misses)
        if self.changed:
            reasons.add(REPLAY_CHANGED)
        if self.replays > self.changed:
            reasons.add(REPLAY)
        if not reasons:
            return NO_CACHE if self.calls else NO_CALL
        return " + ".join(sorted(reasons))


@dataclass
class _StageTotals:
    """A stage's calls over every attempt, and how long the attempts that
    ended took, start to end."""

    engine: int = 0
    cached: int = 0
    calls: int = 0
    seconds: float = 0.0
    timed: int = 0


@dataclass
class _Calls:
    """What the LLM cache did, and what the engine's call events say, over
    every invocation."""

    cache_events: int = 0
    engine: int = 0
    cached: int = 0
    hits: Counter = field(default_factory=Counter)
    misses: Counter = field(default_factory=Counter)
    resumes: int = 0
    replays: int = 0
    changed: int = 0
    rejects: int = 0
    adopts: int = 0
    roles: dict[str, Counter] = field(default_factory=dict)
    events: int = 0
    outcomes: Counter = field(default_factory=Counter)
    event_roles: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    timed: int = 0
    waited: float = 0.0
    waits: int = 0
    refused: int = 0
    holds: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    # the model each call's stream reported; and per (stage, role), as
    # the call event names them, its calls, those whose stream reported
    # what they used, and the tokens they reported
    models: Counter = field(default_factory=Counter)
    usage: dict[tuple[str, str], Counter] = field(default_factory=dict)
    # per stage, as the call event names it, the calls stopped at the
    # output limit: answers cut off there, and calls the engine gave up on;
    # and the call events that record why a call stopped at all
    limit_stops: dict[str, Counter] = field(default_factory=dict)
    stops_recorded: int = 0
    # per stage of the role a cache hit names, the hits that replayed a
    # give-up at the output limit the cache kept: no call was made
    gave_up_hits: Counter = field(default_factory=Counter)

    def role(self, name: str) -> Counter:
        counts = self.roles.get(name)
        if counts is None:
            counts = self.roles[name] = Counter()
        return counts


class _Fold:
    """What the report takes from events.jsonl, one event at a time, in
    the order the events were written."""

    def __init__(self) -> None:
        self.events = 0
        self.invocations = Invocations()
        self.attempts: dict[tuple[str, str], Attempt] = {}
        self.corpus: dict[str, Attempt] = {}
        # the stage each document is in while one runs: the cache's and
        # the engine's events name the document, not the stage
        self.current: dict[str, str] = {}
        self.stages: dict[str, _StageTotals] = {}
        self.kinds: dict[str, str] = {}
        self.calls = _Calls()
        self.first_at: datetime | None = None
        self.last_at: datetime | None = None
        self.invocation_last_at: dict[str, datetime] = {}
        # every document-failed event, in order, and per invocation the
        # documents it failed, by file (else SHA-1): the later failure of
        # a document stands
        self.failure_events: list[dict] = []
        self.failures: dict[str | None, dict[Any, dict]] = {}
        self.failure_invocation: str | None = None
        self.set_aside: list[dict] = []
        self.barrier: dict | None = None
        self.anomaly_errors = 0
        self.rechecks = 0

    def fold(self, event: dict) -> None:
        self.events += 1
        name = event.get("event")
        at = _time(event.get("at"))
        invocation = invocation_of(event)
        if at is not None:
            if self.first_at is None or at < self.first_at:
                self.first_at = at
            if self.last_at is None or at > self.last_at:
                self.last_at = at
            if invocation is not None:
                self.invocation_last_at[invocation] = at
        if name in STAGE_EVENTS:
            self._stage(event, name, at, invocation)
        elif name in CACHE_EVENTS:
            self._cache(event, name)
        elif name == CALL:
            self._call(event)
        elif name == DOCUMENT_FAILED:
            self._failure(event, invocation)
        elif name in (RUN_START, RUN_END, RUN_INTERRUPTED):
            self.invocations.fold(event)
            if name == RUN_START:
                self.current.clear()
        elif name == SET_ASIDE:
            self.set_aside.append(
                {
                    "subject": _text(event.get("subject")),
                    "file": _text(event.get("file")),
                    "stage": _text(event.get("stage")),
                    "reason": _text(event.get("reason")),
                    "kept": _text(event.get("kept")),
                }
            )
        elif name == BARRIER:
            self.barrier = {
                "documents": _count(event.get("documents")),
                "failed": _count(event.get("failed")),
            }
        elif name == ERROR_EVENT:
            self.anomaly_errors += 1
        elif name == RECHECK_EVENT:
            self.rechecks += 1

    def _totals(self, stage: str) -> _StageTotals:
        totals = self.stages.get(stage)
        if totals is None:
            totals = self.stages[stage] = _StageTotals()
        return totals

    def _stage(
        self,
        event: dict,
        name: str,
        at: datetime | None,
        invocation: str | None,
    ) -> None:
        stage = _text(event.get("stage"))
        subject = event.get("subject")
        if stage is None:
            return
        if subject is None:
            # a corpus stage names no document
            attempt = self.corpus.setdefault(stage, Attempt())
        elif isinstance(subject, str) and subject:
            attempt = self.attempts.setdefault((subject, stage), Attempt())
            kind = _text(event.get("kind"))
            if kind is not None:
                self.kinds.setdefault(subject, kind)
        else:
            return
        self._totals(stage)
        attempt.invocation = invocation
        if name == "started":
            attempt.status, attempt.since, attempt.held = RUNNING, at, False
            attempt.reason, attempt.attention = None, ()
            attempt.made = False
            attempt.started += 1
            attempt.begin()
            if subject is not None:
                self.current[subject] = stage
            return
        if subject is not None and self.current.get(subject) == stage:
            del self.current[subject]
        if name == "held":
            attempt.status, attempt.held = PENDING, True
            attempt.reason = _text(event.get("reason"))
            return
        attempt.held = False
        seconds = None
        if name != "reused" and attempt.since is not None and at is not None:
            seconds = max(0.0, (at - attempt.since).total_seconds())
            totals = self._totals(stage)
            totals.seconds += seconds
            totals.timed += 1
        attempt.since = None
        if name in ("failed", "cancelled"):
            attempt.status = FAILED if name == "failed" else CANCELLED
            attempt.seconds = seconds
            attempt.reason, attempt.made = _text(event.get("reason")), False
            return
        if name == "reused" and not attempt.made:
            # a view from before the run's events: how it was made is
            # not in them
            attempt.begin()
            attempt.how, attempt.seconds = VIEW_CURRENT, None
        elif name == "done":
            attempt.how, attempt.seconds = attempt.reuse_reason(), seconds
            attempt.made = True
        reasons = event.get("attention")
        if not isinstance(reasons, list):
            reasons = [reasons]
        attempt.attention = tuple(
            reason for reason in reasons if isinstance(reason, str) and reason
        )
        attempt.reason = None
        attempt.status = NEEDS_ATTENTION if attempt.attention else DONE

    def _in_flight(self, event: dict) -> tuple[Attempt | None, str | None]:
        """The attempt of the stage the event's document is in, if one is
        running: a document's stages run one at a time."""
        subject = event.get("subject")
        stage = self.current.get(subject) if isinstance(subject, str) else None
        if stage is None:
            return None, None
        return self.attempts.get((subject, stage)), stage

    def _cache(self, event: dict, name: str) -> None:
        calls = self.calls
        calls.cache_events += 1
        role = calls.role(_text(event.get("role")) or "?")
        reason = _text(event.get("reason"))
        attempt, stage = self._in_flight(event)
        totals = self._totals(stage) if stage is not None else None
        if name in ("cache-miss", "cache-replay"):
            calls.engine += 1
            role["engine"] += 1
            if totals is not None:
                totals.engine += 1
            if attempt is not None:
                attempt.engine += 1
        if name == "cache-miss":
            calls.misses[reason or "?"] += 1
            if attempt is not None:
                attempt.misses[reason or "?"] += 1
        elif name == "cache-replay":
            changed = event.get("matches") is False
            calls.replays += 1
            calls.changed += changed
            role["replayed"] += 1
            if attempt is not None:
                attempt.replays += 1
                attempt.changed += changed
        elif name == "cache-hit":
            calls.cached += 1
            calls.hits[reason or KEY_MATCH] += 1
            role["cached"] += 1
            if event.get("gave_up") is True:
                calls.gave_up_hits[
                    ROLE_STAGES.get(_text(event.get("role")) or "?", "?")
                ] += 1
            if totals is not None:
                totals.cached += 1
            if attempt is not None:
                attempt.hits[reason or KEY_MATCH] += 1
        elif name == "cache-resume":
            calls.resumes += 1
            role["resumed"] += 1
        elif name == "cache-reject":
            calls.rejects += 1
            role["rejected"] += 1
        elif name == "cache-adopt":
            calls.adopts += 1
            role["adopted"] += 1

    def _limit_stop(self, stage: str, event: dict) -> None:
        """Count a call stopped at the output limit, by its stage: a call
        that raised OutputLimitReached (gave up), told by its error alone
        as the anomaly checks tell it, or an answer whose stop reason is
        max_tokens (cut off). A call event records why its call stopped
        when it carries a stop reason or an API error, or is a give-up:
        the run's events record stops at all only when one of them does."""
        gave_up = (
            event.get("outcome") == "error"
            and event.get("error") == OUTPUT_LIMIT_REACHED
        )
        if gave_up or "stop_reason" in event or "api_error" in event:
            self.calls.stops_recorded += 1
        if gave_up:
            stop = "gave_up"
        elif event.get("stop_reason") == OUTPUT_LIMIT:
            stop = "cut_off"
        else:
            return
        self.calls.limit_stops.setdefault(stage, Counter())[stop] += 1

    def _call(self, event: dict) -> None:
        calls = self.calls
        calls.events += 1
        calls.outcomes[_text(event.get("outcome")) or "?"] += 1
        calls.event_roles[_text(event.get("role")) or "?"] += 1
        duration = _seconds(event.get("duration_s"))
        if duration is not None:
            calls.seconds += duration
            calls.timed += 1
        wait = _seconds(event.get("wait_s"))
        if wait:
            calls.waited += wait
            calls.waits += 1
        refused = event.get("refused")
        if isinstance(refused, int) and not isinstance(refused, bool):
            calls.refused += max(0, refused)
        held = _text(event.get("held"))
        if held is not None:
            calls.holds[held] += 1
        error = _text(event.get("error"))
        if error is not None:
            calls.errors[failure_label(error)] += 1
        model = _text(event.get("model"))
        if model is not None:
            calls.models[model] += 1
        where = (
            _text(event.get("stage")) or "?",
            _text(event.get("role")) or "?",
        )
        used = calls.usage.setdefault(where, Counter())
        used["calls"] += 1
        self._limit_stop(where[0], event)
        usage = event.get("usage")
        tokens = {
            name: usage[name]
            for name in USAGE_TOKENS
            if isinstance(usage, dict)
            and isinstance(usage.get(name), int)
            and not isinstance(usage[name], bool)
            and usage[name] >= 0
        }
        if tokens:
            used["reported"] += 1
            used.update(tokens)
        attempt, stage = self._in_flight(event)
        if stage is not None:
            self._totals(stage).calls += 1
        if attempt is not None:
            attempt.calls += 1

    def _failure(self, event: dict, invocation: str | None) -> None:
        file, subject = _text(event.get("file")), _text(event.get("subject"))
        failure = {
            "file": file,
            "subject": subject,
            "kind": _text(event.get("kind")),
            "reason": _text(event.get("reason")),
            "invocation": invocation,
        }
        self.failure_events.append(failure)
        key: Any = file or subject or object()
        self.failures.setdefault(invocation, {})[key] = failure
        self.failure_invocation = invocation


def _manifest(path: Path) -> dict:
    """The run manifest, run.json, which the driver replaces whole:
    ReportError when it cannot be read or holds no JSON object, since the
    plan and the invocations the report reads the run by are in it."""
    try:
        manifest = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ReportError(
            f"{path / MANIFEST} cannot be read ({type(exc).__name__}), and "
            "the report reads the run by its plan and its invocations"
        ) from None
    if not isinstance(manifest, dict):
        raise ReportError(f"{path / MANIFEST} holds no JSON object")
    return manifest


def _read(path: Path) -> tuple[_Fold, dict]:
    """The run's events, folded, and a reading of run.json that holds for
    them: run.json is read before the events and again after them, and
    all of it again while the two readings differ in the invocations they
    record, _READS times at most, as rundir.run_state reads them."""
    for _ in range(_READS):
        before = _manifest(path)
        fold = _Fold()
        try:
            for event in _lines(path / EVENTS):
                fold.fold(event)
        except OSError as exc:
            raise ReportError(
                f"{path / EVENTS} cannot be read ({type(exc).__name__}), "
                "and the report is made from the run's events"
            ) from None
        manifest = _manifest(path)
        if invocation_records(before) == invocation_records(manifest):
            break
    return fold, manifest


# -- the documents ------------------------------------------------------------


@dataclass
class Document:
    """One document of the run: its SHA-1 and kind, the files planned with
    its bytes, its stages as the events leave them, what its views hold,
    the views that could not be read, and its alerts, failures (every
    document-failed event that names it) and set-asides."""

    sha1: str
    kind: str | None
    files: list[str] = field(default_factory=list)
    planned: bool = True
    canary: bool = False
    stages: dict[str, Attempt] = field(default_factory=dict)
    directory: str | None = None
    views: dict[str, Any] = field(default_factory=dict)
    unread: dict[str, str] = field(default_factory=dict)
    alerts: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    set_aside: list[dict] = field(default_factory=list)
    # whether the document counts as failed (_failed), and the claims a
    # failed extraction's reason says it could not use
    failed: bool = False
    unusable: int | None = None

    def completed(self, stage: str) -> bool:
        attempt = self.stages.get(stage)
        return attempt is not None and attempt.status in (
            DONE,
            NEEDS_ATTENTION,
        )


def _plan(manifest: Mapping[str, Any]) -> tuple[dict[str, Document], int]:
    """The documents run.json plans, by SHA-1 in plan order, and how many
    entries plan them: a SHA-1 planned twice (two files with the same
    bytes) is one document, with the stages of both and the first one's
    kind, as the live monitor reads the plan."""
    documents: dict[str, Document] = {}
    entries = 0
    planned = manifest.get("documents")
    for entry in planned if isinstance(planned, list) else []:
        if not isinstance(entry, dict) or not isinstance(
            entry.get("sha1"), str
        ):
            continue
        entries += 1
        sha1 = entry["sha1"]
        document = documents.get(sha1)
        if document is None:
            document = documents[sha1] = Document(
                sha1=sha1, kind=_text(entry.get("kind"))
            )
        if _text(entry.get("file")):
            document.files.append(entry["file"])
        stages = entry.get("stages")
        for stage in stages if isinstance(stages, list) else []:
            if isinstance(stage, str):
                document.stages.setdefault(stage, Attempt())
    scratch = manifest.get("scratch")
    canaries = scratch.get("canaries") if isinstance(scratch, dict) else None
    for sha1 in canaries if isinstance(canaries, list) else []:
        if isinstance(sha1, str) and sha1 in documents:
            documents[sha1].canary = True
    return documents, entries


def _directories(path: Path) -> dict[str, tuple[Path, dict]]:
    """content SHA-1 -> (the directory that holds the document's views, its
    state), from each directory of the run directory whose state.json
    names the SHA-1 its document was last processed at. A directory set
    aside, whose name starts with a dot, is passed over; where two name
    one SHA-1 (a file with another's bytes), the one that is no duplicate
    holds the views."""
    found: dict[str, tuple[Path, dict]] = {}
    try:
        entries = sorted(path.iterdir())
    except OSError:
        return found
    # an excerpt's directory is in EXCERPTS_DIR, named for its image
    with contextlib.suppress(OSError):
        entries += sorted((path / EXCERPTS_DIR).iterdir())
    for entry in entries:
        if entry.name.startswith(".") or entry.name in (
            CORPUS_DIR,
            EXCERPTS_DIR,
        ):
            continue
        state = _json(entry / "state.json")
        if not isinstance(state, dict):
            continue
        sha1 = _text(state.get("content_sha1"))
        if sha1 is None:
            continue
        if sha1 in found and state.get("status") == "duplicate":
            continue
        found[sha1] = (entry, state)
    return found


def _view(document: Document, stage: str, path: Path, kind: type) -> Any:
    """A view of the document when the file holds a `kind`; None, with
    why noted under the stage in `document.unread`, otherwise."""
    value = _json(path)
    if value is None:
        document.unread[stage] = f"{path.name} is missing"
    elif isinstance(value, _Unreadable):
        document.unread[stage] = f"{path.name} cannot be read ({value.why})"
    elif not isinstance(value, kind):
        document.unread[stage] = f"{path.name} holds no {kind.__name__}"
    else:
        return value
    return None


def _pages(pages: Any) -> dict[str, Any]:
    """A container read page by page (a PDF's pages, a deck's slides), as
    its transcription's `pages` give it: its pages by the method that read
    them, how many of its text-layer pages show annotations the text layer
    leaves unread, and the images placed on its pages that were read on
    their own, by their SHA-1s, each once: its derived images (ADR-0008).
    Pages whose provenance cannot be read are not counted, and neither is
    a name of an image that is no SHA-1."""
    methods: Counter = Counter()
    annotated = 0
    images: set[str] = set()
    for page in _list(pages):
        if isinstance(page, dict):
            images.update(
                sha1
                for sha1 in _list(page.get("images"))
                if isinstance(sha1, str) and re.fullmatch("[0-9a-f]{40}", sha1)
            )
        provenance = page.get("provenance") if isinstance(page, dict) else None
        if not isinstance(provenance, dict):
            continue
        method = _known(provenance.get("method"), PAGE_METHODS)
        methods[method] += 1
        unread = provenance.get("annotations")
        if (
            method == "text-layer"
            and isinstance(unread, int)
            and not isinstance(unread, bool)
            and unread > 0
        ):
            annotated += 1
    return {
        "page_methods": dict(methods),
        "annotated_pages": annotated,
        "images": sorted(images),
    }


def _slide_routing(transcription: dict) -> dict:
    """Read process decisions without inferring them from page content.

    Structural inconsistencies make the plan unavailable for counting. Reason
    labels use a closed vocabulary even in local detail, so aggregate readers
    cannot accidentally promote arbitrary persisted text into a summary.
    """
    dependencies = transcription.get("provenance")
    for key in ("metadata", "dependencies"):
        dependencies = (
            dependencies.get(key) if isinstance(dependencies, dict) else None
        )
    if (
        not isinstance(dependencies, dict)
        or "slide_routing" not in dependencies
    ):
        return {"status": "unavailable"}
    raw = dependencies["slide_routing"]
    invalid = {"status": "invalid"}
    if not isinstance(raw, dict) or raw.get("policy") not in (
        "layout-v1",
        "layout-v2",
    ):
        return invalid
    from yizkr.pipeline.slide_routing import ROUTE_LIMITATIONS, ROUTE_REASONS

    slides, positions = raw.get("slides"), raw.get("positions")
    pages = transcription.get("pages")
    if (
        not isinstance(slides, list)
        or not isinstance(positions, list)
        or not isinstance(pages, list)
        or not pages
        or len(slides) != len(pages)
        or any(
            type(position) is not int or position < 1 for position in positions
        )
        or len(set(positions)) != len(positions)
    ):
        return invalid
    observed, selected = [], []
    for slide, page in zip(slides, pages, strict=True):
        if not isinstance(slide, dict) or not isinstance(page, dict):
            return invalid
        position, route = slide.get("position"), slide.get("route")
        limitations = slide.get("limitations")
        actual = page.get("provenance")
        if (
            type(position) is not int
            or position != len(observed) + 1
            or type(page.get("page")) is not int
            or page["page"] != position
            or route not in ("slide-xml", "vision")
            or not isinstance(actual, dict)
            or actual.get("method") != route
            or not isinstance(slide.get("part_id"), str)
            or not slide["part_id"]
            or not isinstance(slide.get("reason"), str)
            or not isinstance(limitations, list)
            or any(not isinstance(item, str) for item in limitations)
        ):
            return invalid
        if route == "vision":
            selected.append(position)
        observed.append(
            {
                "position": position,
                "part_id": slide["part_id"],
                "route": route,
                "reason": _known(slide["reason"], ROUTE_REASONS),
                "limitations": sorted(
                    {_known(item, ROUTE_LIMITATIONS) for item in limitations}
                ),
            }
        )
    if set(positions) != set(selected):
        return invalid
    return {
        "status": "recorded",
        "policy": raw["policy"],
        "positions": sorted(positions),
        "slides": observed,
    }


def _batch_stage(document: Document) -> str | None:
    """The completed stage whose view is the document's batch, if any."""
    return next(
        (
            name
            for name in document.stages
            if name in STAGES
            and STAGES[name].artifact == "batch.json"
            and document.completed(name)
        ),
        None,
    )


def _models(
    reading: dict | None, batch: dict
) -> tuple[ClaimBatch, Transcription | None] | None:
    """A document's saved batch and transcription read as the models the
    assignment path reads them as (ClaimBatch, Transcription; None for no
    reading); None for views that are not those models."""
    try:
        return (
            ClaimBatch.model_validate(batch),
            Transcription.model_validate(reading)
            if reading is not None
            else None,
        )
    except (ValueError, RecursionError):
        return None


def _admission(
    document: Document,
    models: tuple[ClaimBatch, Transcription | None] | None,
) -> dict[str, Any]:
    """What the assignment path's own checks make of the document's saved
    views, read as the models it reads them as (`_models`): each mention as
    observe_mentions observes it, anchored or by its limitation; each claim
    as claim review's source-location check (locate_support) locates its
    source and then its circumstance source, or NO_READING with no reading;
    and each claim by its local references (fingerprints.local_refs, the
    subject, item value and item-valued qualifiers claim review gives
    roles), all anchored, not all, or none. Every name is one of the
    checks' own (MENTION_OUTCOMES, CLAIM_OUTCOMES) or OTHER. Each mention's
    outcome is also kept by its local ID (`by_mention`), and each claim's in
    the batch's order (`by_claim`), for the rows extraction derived
    (`_place_links`). Views that are not those models are UNREADABLE, and
    products observe_mentions refuses (duplicate local IDs, a reference with
    no entity record, a reading of another source) are UNOBSERVABLE."""
    if models is None:
        return {"status": UNREADABLE}
    products, transcription = models
    try:
        observations = observe_mentions(document.sha1, products, transcription)
    except ValueError:
        return {"status": UNOBSERVABLE}
    mentions: Counter = Counter()
    by_mention: dict[str, str] = {}
    anchored: dict[str, bool] = {}
    for observation in observations:
        # claim review's test of a role's mention: anchored, with no
        # limitation
        anchored[observation.local_id] = (
            observation.anchor is not None and not observation.limitations
        )
        outcome = (
            observation.limitations[0] if observation.limitations else ANCHORED
        )
        outcome = _known(outcome, MENTION_OUTCOMES)
        by_mention[observation.local_id] = outcome
        mentions[outcome] += 1
    claims: Counter = Counter()
    by_claim: list[str] = []
    references: Counter = Counter()
    located: Counter = Counter()
    for claim in products.claims:
        if transcription is None:
            outcome = NO_READING
        else:
            try:
                for support in (claim.source, claim.circumstance_source):
                    if support is not None:
                        locate_support(support, transcription)
                outcome = LOCATED
            except ClaimRefused as refused:
                outcome = refused.code
        outcome = _known(outcome, CLAIM_OUTCOMES)
        by_claim.append(outcome)
        claims[outcome] += 1
        roles = [
            anchored.get(ref.local_id, False)
            for ref in local_refs(
                products.model_copy(update={"claims": [claim]})
            )
        ]
        if not roles:
            state = "no_local_reference"
        elif all(roles):
            state = "anchored"
        else:
            state = "not_anchored"
        references[state] += 1
        if outcome == LOCATED:
            located[state] += 1
    return {
        "status": OBSERVED,
        "mentions": mentions,
        "claims": claims,
        "references": references,
        "located_references": located,
        "by_mention": by_mention,
        "by_claim": by_claim,
    }


def _read_views(document: Document, directory: Path, state: dict) -> None:
    """What the document's views hold, for each stage that completed: the
    transcription's language, route and how its language was resolved;
    the batch's entities by kind and claims by property, and an
    extraction's marriages by their weddings (`_marriages`); the extraction's
    coverage (chunks, rejects, fallback tiers, and the mention records
    and judgement notes it counts: None for both unless it counts both),
    and the place links its merge derived (`_place_links`); the
    critique's findings by class; and what the assignment path's own
    checks make of the transcription and the batch (`_admission`). A view
    that is missing or cannot be read counts nothing in the other figures,
    and is noted. The admission counts its document as UNREADABLE instead,
    as it does a view that is not of the model the assignment path reads it
    as, which is not noted."""
    document.directory = directory.name
    views = document.views
    detail = state.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    found = None
    if document.completed("transcription"):
        found = _view(
            document, "transcription", directory / VIEWS["transcription"], dict
        )
        if found is not None:
            language = detail.get("language")
            views["transcription"] = {
                "language": _text(found.get("language")),
                "route": route(found.get("engine")),
                "resolved": _text(language.get("source"))
                if isinstance(language, dict)
                else None,
                **_pages(found.get("pages")),
                "slide_routing": _slide_routing(found),
            }
    stage = _batch_stage(document)
    batch = (
        _view(document, stage, directory / VIEWS[stage], dict)
        if stage is not None
        else None
    )
    models = None
    if stage is None:
        views["admission"] = {"status": NO_BATCH}
    elif batch is None or "transcription" in document.unread:
        views["admission"] = {"status": UNREADABLE}
    else:
        models = _models(found, batch)
        views["admission"] = _admission(document, models)
    coverage = None
    if batch is not None:
        entities = [
            e for e in _list(batch.get("entities")) if isinstance(e, dict)
        ]
        claims = [c for c in _list(batch.get("claims")) if isinstance(c, dict)]
        coverage = _json(directory / "extraction" / "coverage.json")
        views["batch"] = {
            "stage": stage,
            "entities": Counter(_text(e.get("kind")) or "?" for e in entities),
            "not_extracted": sum(e.get("extract") is False for e in entities),
            # the mentions the manifest leaves out, by kind: officials who
            # only certify, register, officiate, examine, report or witness
            # among them (ADR-0040 §2.8)
            "not_extracted_by_kind": Counter(
                _text(e.get("kind")) or "?"
                for e in entities
                if e.get("extract") is False
            ),
            "claims": Counter(_text(c.get("property")) or "?" for c in claims),
            # those of them the merge derived from the place records, which
            # no answer of the model's gave (anomalies.derived_claims)
            "derived_claims": derived_claims(coverage)
            if stage == "extraction"
            else 0,
            # the claims of unknown value (ADR-0040 §2.2), by property
            "unknown_values": Counter(
                _text(c.get("property")) or "?"
                for c in claims
                if isinstance(c.get("value"), dict)
                and c["value"].get("type") == UNKNOWN_TYPE
            ),
            "marriages": _marriages(entities, claims)
            if stage == "extraction"
            else None,
            "subject_forms": _subject_forms(claims, entities),
        }
        if stage == "extraction" and isinstance(coverage, dict):
            fallback = coverage.get("fallback")
            views["coverage"] = {
                "chunks": _count(coverage.get("chunks")),
                # the chunks asked again for a required field every claim
                # of their answer lacked; None for a coverage that predates
                # the count
                "retried_chunks": _counted(coverage.get("retried_chunks")),
                "rejected_claims": _count(coverage.get("rejected_claims")),
                "rejected_by_reason": _tally(
                    coverage.get("rejected_by_reason")
                ),
                "unread_objects": _count(coverage.get("unread_objects")),
                "manifest_artifact_kind": _counted(
                    coverage.get("manifest_artifact_kind")
                ),
                # the manifest's entities dropped for a kind only a
                # curator makes, by kind; None for a coverage that
                # predates the count
                "manifest_vital_kind": _tally(
                    coverage.get("manifest_vital_kind")
                ),
                "trailing_commas": _counted(coverage.get("trailing_commas")),
                "excerpt_language_moved": _counted(
                    coverage.get("excerpt_language_moved")
                ),
                "fallback": sorted(
                    tier for tier in fallback if isinstance(tier, str)
                )
                if isinstance(fallback, dict)
                else [],
                **_records(coverage),
                "quotes": _quotes(coverage),
                "machine_assisted": _machine_assisted(coverage),
            }
    findings = None
    if document.completed("critique"):
        findings = _view(
            document, "critique", directory / VIEWS["critique"], list
        )
        if findings is not None:
            views["critique"] = _critique(findings)
    if "coverage" in views:
        views["place_links"] = _place_links(
            coverage,
            views["coverage"],
            directory,
            batch,
            models,
            views["admission"],
            findings,
        )


def _place_links(
    coverage: dict,
    view: Mapping[str, Any],
    directory: Path,
    batch: dict,
    models: tuple[ClaimBatch, Transcription | None] | None,
    admission: Mapping[str, Any],
    findings: list | None,
) -> dict[str, Any]:
    """What an extraction's coverage counts of the container mentions and
    link claims its merge derived from the place records
    (place_links.Derivation.counts): the mentions added, the claims
    derived, the links a model claim of the batch already gave
    (`links_claimed`), those a claim derived for an earlier link already
    gave (`links_restated`), and the links left out, by reason, each
    reason one of LEFT_OUT_REASONS or OTHER. A coverage that gives no such
    counts gives only why (`absent`, `_links_uncounted`).

    The rows derived are those the extraction's side output
    (place_links.SIDE_OUTPUT) lists: the added mentions by local ID and
    the derived claims by index in the saved batch. The side output is
    read for those alone, never for the names it gives the links left
    out, and only when the coverage counts a derived row. Where it lists
    them as the coverage counts them (`listed`), they are joined with the
    critique (`_derived_findings`) and with what the assignment path's
    own checks make of them (`_derived_outcomes`); where it is missing,
    cannot be read, or lists other rows than the coverage counts or the
    batch holds, which the extraction never writes, they are joined with
    neither, and both are None, as either is for a document with no
    critique view or whose views the checks did not observe."""
    found = coverage.get("place_links")
    found = found if isinstance(found, dict) else {}
    counts = {key: _counted(found.get(key)) for key in LINK_COUNTS}
    reasons = _tally(found.get("left_out_by_reason"))
    if None in counts.values() or reasons is None:
        return {"absent": _links_uncounted(coverage, view)}
    rows = _derived_rows(directory, counts, batch)
    return {
        **counts,
        "left_out_by_reason": _folded(
            reasons, lambda value: _known(value, LEFT_OUT_REASONS)
        ),
        "listed": rows is not None,
        "critique": None
        if rows is None or findings is None
        else _derived_findings(rows, models, findings),
        "admission": None
        if rows is None or admission["status"] != OBSERVED
        else _derived_outcomes(rows, admission),
    }


def _links_uncounted(
    coverage: Mapping[str, Any], view: Mapping[str, Any]
) -> str:
    """Why an extraction's coverage counts no derived place links:
    `empty_container` for an empty container's extraction, which prepares
    an empty batch without a model call and gives no such counts; else as
    for its mention records (`_uncounted`): `line_range` where its entity
    manifest fell back to line ranges, a tier that makes no records and so
    derives nothing, and `predating` for a coverage written before the
    counts, or one whose counts are no counts."""
    if coverage.get("strategy") == EMPTY_CONTAINER:
        return "empty_container"
    return _uncounted(view)


def _derived_rows(
    directory: Path, counts: Mapping[str, int], batch: dict
) -> tuple[frozenset[str], frozenset[int]] | None:
    """(the local IDs of the mentions extraction added, the indices of the
    claims it derived) as its side output lists them; none of either for
    a coverage that counts neither. None where the side output is missing,
    cannot be read, or does not list as many of each as the coverage
    counts, each a mention or a claim of the batch."""
    if not (counts["mentions_added"] or counts["claims_derived"]):
        return frozenset(), frozenset()
    listed = _json(directory / "extraction" / LINKS_SIDE_OUTPUT)
    if not isinstance(listed, dict):
        return None
    entities = {
        _text(entity.get("id"))
        for entity in _list(batch.get("entities"))
        if isinstance(entity, dict)
    }
    held = range(len(_list(batch.get("claims"))))
    mentions = _list(listed.get("mentions_added"))
    claims = _list(listed.get("claims_derived"))
    if not all(isinstance(m, str) and m in entities for m in mentions):
        return None
    if not all(_counted(index) in held for index in claims):
        return None
    found = frozenset(mentions), frozenset(claims)
    if (len(found[0]), len(found[1])) != (len(mentions), len(claims)):
        return None
    if (len(mentions), len(claims)) != (
        counts["mentions_added"],
        counts["claims_derived"],
    ):
        return None
    return found


def _derived_findings(
    rows: tuple[frozenset[str], frozenset[int]],
    models: tuple[ClaimBatch, Transcription | None] | None,
    findings: list,
) -> dict[str, dict[str, int]] | None:
    """The critique's valid findings on the rows extraction derived, by
    category (CATEGORIES, else OTHER): those that name a derived claim, the
    claim `critique.claim_of` maps them to on the saved batch, with the
    places the critique stage lists (`critique.artifact_places`); and
    those on a `within` entry of an added mention, whose entity is that
    mention and whose container is set. None where a claim was derived
    and the views are not the models the critique read them as: the batch
    or the transcription is not of its model's shape, or the transcription
    completed and its view is missing or cannot be read."""
    mentions, claims = rows
    if claims and models is None:
        return None
    places = artifact_places(models[1]) if claims else {}
    on_claims: Counter = Counter()
    on_containers: Counter = Counter()
    for stored in findings:
        try:
            found = (
                critique_entry(stored) if isinstance(stored, dict) else None
            )
        except (ValueError, TypeError):
            found = None
        if not isinstance(found, Finding):
            continue
        category = _known(found.category, CATEGORIES)
        if (
            claims
            and found.claim is not None
            and claim_of(found, models[0], places) in claims
        ):
            on_claims[category] += 1
        if found.container is not None and found.entity in mentions:
            on_containers[category] += 1
    return {
        "derived_claims_by_category": _by_count(on_claims),
        "added_containers_by_category": _by_count(on_containers),
    }


def _derived_outcomes(
    rows: tuple[frozenset[str], frozenset[int]], admission: Mapping[str, Any]
) -> dict[str, dict[str, int]]:
    """The rows extraction derived as the assignment-admission figures
    count them (`_admission`): each added mention by its observation
    outcome, and each derived claim by its location outcome."""
    mentions, claims = rows
    return {
        "added_mentions_by_outcome": _by_count(
            Counter(admission["by_mention"][mention] for mention in mentions)
        ),
        "derived_claims_by_outcome": _by_count(
            Counter(admission["by_claim"][index] for index in claims)
        ),
    }


def _retried_line(retried: Mapping[str, int]) -> str:
    """The chunks asked again because every claim of their answer lacked
    the same required field, as the report's Content section gives them."""
    extractions = retried["extractions"]
    line = (
        f"Chunks asked again for a missing required field: "
        f"{_n(retried['chunks'])}, in {_n(extractions)} extraction"
        + ("" if extractions == 1 else "s")
    )
    if retried["absent"]:
        line += (
            f" (extractions whose coverage predates the count: "
            f"{_n(retried['absent'])})"
        )
    return line + "."


def _trailing_commas_line(counts: Mapping[str, int]) -> str:
    """The trailing commas read as JSON syntax, a single one before a
    closing bracket or brace in a manifest or chunk answer
    (extract.scan_json_answer), as the report's Content section gives
    them."""
    extractions = counts["extractions"]
    line = (
        f"Trailing commas read as JSON syntax: {_n(counts['read'])}, in "
        f"{_n(extractions)} extraction" + ("" if extractions == 1 else "s")
    )
    if counts["absent"]:
        line += (
            f" (extractions whose coverage predates the count: "
            f"{_n(counts['absent'])})"
        )
    return line + "."


def _language_moved_line(counts: Mapping[str, int]) -> str:
    """The claims whose excerpt's language was given on `source` and moved
    into the excerpt before validation (extract._normalize_claim_shape),
    as the report's Content section gives them."""
    extractions = counts["extractions"]
    line = (
        f"Excerpt languages moved in from source: {_n(counts['moved'])}, "
        f"in {_n(extractions)} extraction" + ("" if extractions == 1 else "s")
    )
    if counts["absent"]:
        line += (
            f" (extractions whose coverage predates the count: "
            f"{_n(counts['absent'])})"
        )
    return line + "."


def _quotes(coverage: dict) -> dict[str, Any] | None:
    """The claims' excerpts an extraction's coverage counts
    (chunking.excerpt_audit): those checked against the transcription,
    the claims with none, and those whose excerpt the transcription does
    not hold, by property as the coverage names it (folded in the
    aggregate). None for a coverage that gives no count of them, as one
    written before they were counted: absent, never zero."""
    quotes = coverage.get("quotes")
    if not isinstance(quotes, dict):
        return None
    checked = _counted(quotes.get("checked"))
    missing = _counted(quotes.get("not_in_source"))
    if checked is None or missing is None:
        return None
    return {
        "checked": checked,
        "without_excerpt": _count(quotes.get("without_excerpt")),
        "not_in_source": missing,
        "by_property": _tally(quotes.get("not_in_source_by_property")) or {},
    }


def _machine_assisted(coverage: dict) -> dict[str, Any] | None:
    """The reading of the document's statement about its preparation, as
    an extraction's coverage counts it (yizkr.pipeline.preparation):
    whether it was read, whether a curator pointed to the statement,
    whether there was one and what it covers, with the claims marked
    machine-assisted, those not placed within or outside its passages,
    and the markers chunk answers gave that were dropped. None for a
    coverage that gives no such count: absent, never zero."""
    found = coverage.get("machine_assisted")
    if not isinstance(found, dict):
        return None
    covers = found.get("covers")
    return {
        "read": found.get("read") is True,
        "pointed": found.get("pointed") is True,
        "statement": found.get("statement") is True,
        "covers": covers if covers in ("all", "passages") else None,
        "marked": _count(found.get("marked")),
        "straddling": _count(found.get("straddling")),
        "unlocated": _count(found.get("unlocated")),
        "dropped": _count(found.get("dropped")),
    }


def _machine_assisted_line(counts: Mapping[str, int]) -> str:
    """The statements in which documents say their text was prepared with
    machine assistance, and the claims they marked, as the report's
    Content section gives them."""
    statements = counts["statements"]
    line = (
        f"Statements of machine-assisted preparation: {_n(statements)} "
        f"(covering all the text: {_n(counts['all'])}; pointed to by a "
        f"curator: {_n(counts['pointed'])}), marking "
        f"{_n(counts['marked'])} claim"
        + ("" if counts["marked"] == 1 else "s")
        + f"; not placed: {_n(counts['straddling'] + counts['unlocated'])}"
        f"; markers given by chunks and dropped: {_n(counts['dropped'])}"
        f"; extractions unread: {_n(counts['unread'])}"
    )
    if counts["absent"]:
        line += (
            f" (extractions whose coverage predates the count: "
            f"{_n(counts['absent'])})"
        )
    return line + "."


def _records(coverage: dict) -> dict[str, Any]:
    """The mention records and judgement notes an extraction's coverage
    counts (ADR-0035 §4, §5): the records given, by status, and the
    unsplit name forms they hold, the mentions recordless, the records set
    aside and the reasons they were set aside by, by category, and the
    labels that were appellations and became names, and the record name
    parts that are appellations (ADR-0018); the place containers checked,
    and those dropped alone, their records standing, by reason
    (`malformed` among them); and the notes by category, and the notes
    set aside. Each name is folded into the report's fixed vocabulary,
    OTHER for one it does not know.

    The coverage's `set_aside` counts reasons, not records: a record that
    does not parse counts once, as `schema` (besides any `read as text`
    or `dropped` readings given before it), one of the wrong kind once,
    as `kind`, and any other once for each problem found in it; an
    entity's note set aside counts once, as `note`, which is told apart
    here as a note set aside. Its readings (READING_REASONS: `dropped`,
    `read as text` and `label and container`) set nothing aside, whether
    or not the record then stands, so they are told apart here as
    readings, never among the reasons records were set aside by; a
    container dropped alone is counted by its own reasons, apart from
    both.
    The extraction writes its records and its notes together, so both
    are None unless the coverage holds both, as the line-range tier's and
    one written before these counts do not: absent, never zero. The
    records set aside, the unsplit forms, the appellation labels, the
    appellation parts and the containers checked and dropped are each
    None when the coverage, though it holds both, gives no count of
    them."""
    records, notes = coverage.get("records"), _tally(coverage.get("notes"))
    if not isinstance(records, dict) or notes is None:
        return {"records": None, "notes": None}
    reasons = _tally(records.get("set_aside")) or {}
    noted = reasons.pop(NOTE_SET_ASIDE, 0)
    readings = {
        reason: reasons.pop(reason)
        for reason in sorted(READING_REASONS)
        if reason in reasons
    }
    dropped = _tally(records.get("containers_dropped"))
    return {
        "records": {
            "given": _count(records.get("given")),
            "recordless": _count(records.get("recordless")),
            "by_status": _folded(
                _tally(records.get("by_status")) or {},
                lambda value: _known(value, RECORD_STATUSES),
            ),
            "unsplit_forms": _counted(records.get("unsplit_forms")),
            "set_aside_records": _counted(records.get("set_aside_records")),
            "appellation_labels": _counted(records.get("appellation_labels")),
            "appellation_parts": _counted(records.get("appellation_parts")),
            "set_aside_by_reason": _folded(
                reasons, lambda value: _known(value, SET_ASIDE_REASONS)
            ),
            "readings_by_reason": _by_count(readings),
            "containers_checked": _counted(records.get("containers_checked")),
            "containers_dropped_by_reason": (
                None
                if dropped is None
                else _folded(
                    dropped, lambda value: _known(value, CONTAINER_REASONS)
                )
            ),
        },
        "notes": {
            "by_category": _folded(
                notes, lambda value: _known(value, NOTE_CATEGORIES)
            ),
            "set_aside": noted,
        },
    }


def _uncounted(coverage: Mapping[str, Any]) -> str:
    """Why an extraction's coverage counts no mention records or notes:
    `line_range` when its entity manifest fell back to line ranges, a tier
    that counts none and leaves every mention recordless; else
    `predating`, a coverage written before these counts (or holding only
    one half of them, which the extraction never writes)."""
    return "line_range" if "manifest" in coverage["fallback"] else "predating"


def _critique(findings: list) -> dict[str, Any]:
    """A critique view counted: its valid findings by the statement-part
    each doubts (ADR-0023) and by category, and the findings that failed
    their checks (or are no finding at all) as invalid."""
    counted: dict[str, Any] = {
        "findings": 0,
        "invalid": 0,
        "by_axis": Counter(),
        "by_category": Counter(),
    }
    for stored in findings:
        try:
            found = (
                critique_entry(stored) if isinstance(stored, dict) else None
            )
        except (ValueError, TypeError):
            found = None
        if not isinstance(found, Finding):
            counted["invalid"] += 1
            continue
        counted["findings"] += 1
        counted["by_axis"][found.axis] += 1
        counted["by_category"][found.category] += 1
    return counted


def _local(value: Any) -> str | None:
    """The local id an entity reference names, or None."""
    if isinstance(value, dict) and value.get("kind") == "local":
        return _text(value.get("local_id"))
    return None


def _marriages(entities: list[dict], claims: list[dict]) -> Counter:
    """An extraction's marriages that it extracts, by their weddings
    (ADR-0036): `dated_wedding`, `started_by` a wedding of any kind that
    one of its claims dates (a claim with a time value), else
    `undated_wedding`, `started_by` a wedding, else `no_wedding`. Read
    from the batch's structure alone, never from a summary or an
    excerpt; a partnership is no marriage, so it is not counted."""
    kinds = {
        _text(e.get("id")): _text(e.get("kind"))
        for e in entities
        if _text(e.get("id"))
    }
    marriages = [
        _text(e.get("id"))
        for e in entities
        if _text(e.get("id"))
        and e.get("kind") == "marriage"
        and e.get("extract") is not False
    ]
    weddings: dict[str, set[str]] = {}
    dated: set[str] = set()
    for claim in claims:
        subject = _local(claim.get("subject"))
        value = claim.get("value")
        if subject is None or not isinstance(value, dict):
            continue
        if value.get("type") == "time":
            dated.add(subject)
        elif claim.get("property") == "started_by":
            target = _local(value.get("value"))
            if target is not None and kinds.get(target) in WEDDING_KINDS:
                weddings.setdefault(subject, set()).add(target)
    counted: Counter = Counter()
    for marriage in marriages:
        started = weddings.get(marriage, set())
        if started & dated:
            counted["dated_wedding"] += 1
        elif started:
            counted["undated_wedding"] += 1
        else:
            counted["no_wedding"] += 1
    return counted


@dataclass
class _Alerts:
    """The anomaly alerts, counted a line at a time: the lines per check,
    and each finding once (a document, or the run, a stage and a check),
    new when any of its alerts was new, else carried."""

    lines: int = 0
    by_check: Counter = field(default_factory=Counter)
    findings: dict[tuple[str, str, str], str] = field(default_factory=dict)


def _alerts(path: Path, documents: dict[str, Document]) -> _Alerts | None:
    """The run's alerts, counted, each one that names a planned document by
    the start of its SHA-1 added to it; None when alerts.jsonl cannot be
    read."""
    counts = _Alerts()
    known = sorted(documents)
    try:
        for alert in _lines(path / ALERTS):
            counts.lines += 1
            check = _text(alert.get("check")) or "?"
            stage = _text(alert.get("stage")) or "?"
            status = "new" if alert.get("status") == "new" else "carried"
            subject = _text(alert.get("subject")) or ""
            sha1 = _match(subject, known)
            counts.by_check[check] += 1
            key = (sha1 or subject, stage, check)
            if counts.findings.get(key) != "new":
                counts.findings[key] = status
            if sha1 is not None:
                documents[sha1].alerts.append(
                    {
                        "at": _text(alert.get("at")),
                        "stage": stage,
                        "check": check,
                        "status": status,
                        "value": _value(alert.get("value")),
                        "limit": _value(alert.get("limit")),
                        # a registration flag's items, by QID
                        "artifact": _qid(alert.get("artifact")),
                        "others": _qids(alert.get("others")),
                    }
                )
    except OSError:
        return None
    return counts


def _qid(value: Any) -> str | None:
    """`value` when it is an item's QID, else None."""
    return value if isinstance(value, str) and _QID.fullmatch(value) else None


def _qids(value: Any) -> list[str] | None:
    """The QIDs among `value`, a list, or None when it is not one."""
    if not isinstance(value, list):
        return None
    return [qid for qid in map(_qid, value) if qid is not None]


def _match(subject: str, known: list[str]) -> str | None:
    """The one SHA-1 in `known` (sorted) that `subject` is, or is a hex
    prefix of; None otherwise."""
    text = subject.lower()
    if not _PREFIX.fullmatch(text):
        return None
    index = bisect_left(known, text)
    if index < len(known) and known[index].startswith(text):
        after = index + 1
        if after == len(known) or not known[after].startswith(text):
            return known[index]
    return None


# -- the report ---------------------------------------------------------------


def build(path: Path | str, *, now: datetime | None = None) -> dict[str, Any]:
    """The report of the run directory at `path`, as report.json holds it:
    the run, its `aggregate` (what report.md shows, but for the documents
    per language), each document, the documents that failed before their
    source was read, the corpus stages and the control requests.
    ReportError when the directory holds no run.json, or its event log
    cannot be read."""
    path = Path(path)
    now = now or datetime.now(UTC)
    if not (path / MANIFEST).is_file():
        raise ReportError(f"{path}: no {MANIFEST} there, so no run to report")
    fold, manifest = _read(path)
    current = fold.invocations.current(manifest)
    if current.liveness == "abandoned":
        # The owner may have published its final events after the snapshot
        # but before the process probe. Read once more after observing exit:
        # its completed work and recorded outcome take precedence.
        fold, manifest = _read(path)
        current = fold.invocations.current(manifest)
    latest = current.invocation
    documents, entries = _plan(manifest)
    for (sha1, stage), attempt in fold.attempts.items():
        if sha1 not in documents:
            documents[sha1] = Document(
                sha1=sha1, kind=fold.kinds.get(sha1), planned=False
            )
        documents[sha1].stages[stage] = attempt
    attempts = [a for d in documents.values() for a in d.stages.values()]
    for attempt in [*attempts, *fold.corpus.values()]:
        if attempt.status == RUNNING:
            attempt.status = invocation_stage_state(
                attempt.invocation, current
            ).status
    directories = _directories(path)
    for sha1, document in documents.items():
        if sha1 in directories:
            _read_views(document, *directories[sha1])
        else:
            for stage in document.stages:
                if document.completed(stage) and stage in VIEWS:
                    document.unread[stage] = "no directory holds its views"
    for record in fold.set_aside:
        if record["subject"] in documents:
            documents[record["subject"]].set_aside.append(record)
    for failure in fold.failure_events:
        if failure["subject"] in documents:
            documents[failure["subject"]].failures.append(failure)
    failed = _failed(documents, fold, latest)
    for document in documents.values():
        document.unusable = _unusable(document.stages.get("extraction"))
    alerts = _alerts(path, documents)
    control = _control(path)
    vocabulary = _Vocabulary.of(manifest)
    run = _run(manifest, fold, current, now)
    clusters = _clusters(path, fold)
    written = _written(path)
    placed = _place_stage(path)
    sited = _site_stage(path)
    return {
        "format": FORMAT,
        "generated_at": now.isoformat(timespec="seconds"),
        "run": run,
        "aggregate": _aggregate(
            run=run,
            fold=fold,
            documents=documents,
            entries=entries,
            failed=failed,
            alerts=alerts,
            control=control,
            clusters=clusters,
            flags=_flags(path),
            vocabulary=vocabulary,
            now=now,
            written=written,
            placed=placed,
            sited=sited,
        ),
        "documents": [_document_record(d) for d in documents.values()],
        "failed_unread": [
            {key: failure[key] for key in ("file", "kind", "reason")}
            for failure in failed
            if failure["subject"] is None
        ],
        "corpus_stages": {
            stage: _attempt_record(attempt)
            for stage, attempt in fold.corpus.items()
        },
        "clusters": clusters,
        "control": control,
        "place_cycles": _place_cycles(placed, documents),
    }


def _failed(
    documents: dict[str, Document], fold: _Fold, latest: str | None
) -> list[dict]:
    """The documents that failed, each once with the reason it failed
    for: each whose stage failed, as its latest events leave it, and each
    that the latest invocation failed outside its stages, a document whose
    source could not be read (and so has no SHA-1) among them, as the
    live monitor counts them. Each is marked `failed` among `documents`
    when it is one of them; `planned` says whether the run plans it, and
    `kind` is the kind the plan gives it, else the one its event does."""
    failed: dict[Any, dict] = {}
    for document in documents.values():
        stage = next(
            (a for a in document.stages.values() if a.status == FAILED), None
        )
        if stage is not None:
            failed[document.sha1] = {
                "subject": document.sha1,
                "file": document.files[0] if document.files else None,
                "kind": document.kind,
                "reason": stage.reason,
            }
    invocation = latest if latest is not None else fold.failure_invocation
    for key, failure in (fold.failures.get(invocation) or {}).items():
        subject = failure["subject"]
        if subject is not None and subject in failed:
            continue
        failed[subject or key] = dict(failure)
    for failure in failed.values():
        document = documents.get(failure["subject"])
        failure["planned"] = document is not None and document.planned
        if document is not None:
            document.failed = True
            failure["kind"] = document.kind or failure["kind"]
    return list(failed.values())


def _unusable(attempt: Attempt | None) -> int | None:
    """The claims a failed extraction's reason says it could not use:
    every one validation rejected, and the objects the parser could not
    read (chunking.ExtractionFailed), as the anomaly checks read them;
    None for any other stage's state or reason. The reason can quote a
    model's answer, so the number stays with its document, local."""
    reason = attempt.reason if attempt is not None else None
    if (
        attempt is None
        or attempt.status != FAILED
        or not reason
        or not reason.startswith(_FAILED_EXTRACTION)
    ):
        return None
    unusable = sum(map(int, _EVERY_CLAIM_REJECTED.findall(reason)))
    unusable += sum(map(int, _UNREAD_OBJECTS.findall(reason)))
    return unusable or None


def _control(path: Path) -> list[dict] | None:
    """The control file's requests (its start markers left out); None when
    it cannot be read."""
    try:
        requests = read_jsonl(path / CONTROL)
    except (OSError, ValueError):
        return None
    return [
        {
            "at": _text(request.get("at")),
            "action": _text(request.get("action")),
            "scope": _text(request.get("scope")) or "run",
            "by": _text(request.get("by")),
            "reason": _text(request.get("reason")),
        }
        for request in requests
        if request.get("action") != "start"
    ]


def _attempt_record(attempt: Attempt) -> dict[str, Any]:
    completed = attempt.status in (DONE, NEEDS_ATTENTION)
    return {
        "status": attempt.shown_status,
        "how": attempt.how if completed else None,
        "forced": attempt.forced()
        if completed and attempt.how == COMPUTED
        else None,
        "attention": list(attempt.attention),
        "reason": attempt.reason,
        "started": attempt.started,
        "seconds": attempt.seconds,
        "engine": attempt.engine,
        "cached": sum(attempt.hits.values()),
        "hits": dict(attempt.hits),
        "misses": dict(attempt.misses),
        "replays": attempt.replays,
        "calls": attempt.calls,
        "invocation": attempt.invocation,
    }


def _document_record(document: Document) -> dict[str, Any]:
    views = document.views
    batch = views.get("batch")
    return {
        "sha1": document.sha1,
        "kind": document.kind,
        "files": document.files,
        "planned": document.planned,
        "canary": document.canary,
        "directory": document.directory,
        "stages": {
            stage: _attempt_record(attempt)
            for stage, attempt in document.stages.items()
        },
        "transcription": views.get("transcription"),
        "batch": {
            "stage": batch["stage"],
            "entities": dict(batch["entities"]),
            "not_extracted": batch["not_extracted"],
            "claims": dict(batch["claims"]),
            "marriages": dict(batch["marriages"])
            if batch["marriages"] is not None
            else None,
        }
        if batch is not None
        else None,
        "coverage": views.get("coverage"),
        "place_links": views.get("place_links"),
        "critique": {
            key: dict(value) if isinstance(value, Counter) else value
            for key, value in views["critique"].items()
        }
        if "critique" in views
        else None,
        "unread": dict(document.unread),
        "failed": document.failed,
        "unusable": document.unusable,
        "alerts": document.alerts,
        "failures": document.failures,
        "set_aside": document.set_aside,
    }


def _run(
    manifest: Mapping[str, Any],
    fold: _Fold,
    current: InvocationState,
    now: datetime,
) -> dict[str, Any]:
    """The run as report.json holds it: what shaped it, and each
    invocation's span, outcome and reason. Only a verified active latest
    invocation runs to now. Abandoned invocations without a recorded end run
    to their last observed event; unverifiable owners have unknown duration.
    Neither reading creates an end timestamp or changes recorded history."""
    records = invocation_records(manifest)
    invocations = []
    for index, entry in enumerate(records):
        name = invocation_of(entry)
        closing = fold.invocations.closing.get(name) or {}
        start = _time(entry.get("started_at"))
        end = _time(entry.get("ended_at"))
        latest = index == len(records) - 1
        running = latest and current.liveness == "active"
        unverified = latest and current.liveness == UNKNOWN
        abandoned = latest and current.liveness == "abandoned"
        killed = end is None and not latest and not closing
        if end is None:
            end = now if running else fold.invocation_last_at.get(name or "")
            end = end or start
        span = (
            max(0.0, (end - start).total_seconds())
            if start is not None and end is not None and not unverified
            else None
        )
        outcome = _text(entry.get("outcome")) or _text(closing.get("outcome"))
        invocations.append(
            {
                "invocation": name,
                "started_at": _text(entry.get("started_at")),
                "ended_at": _text(entry.get("ended_at")),
                "end": outcome
                or (
                    "running"
                    if running
                    else UNKNOWN
                    if unverified
                    else INTERRUPTED
                    if abandoned
                    else KILLED
                    if killed
                    else "ended"
                ),
                "reason": _text(entry.get("reason"))
                or _text(closing.get("reason"))
                or (current.reason if latest else None),
                "seconds": span,
            }
        )
    if not records:
        # a run.json that records no invocation: its events tell
        marker = fold.invocations.marker or ""
        state = {
            RUN_START: UNKNOWN,
            RUN_END: "finished",
            RUN_INTERRUPTED: "interrupted",
        }.get(marker, "not started")
        reason = current.reason if state == UNKNOWN else None
    else:
        state = invocations[-1]["end"]
        reason = invocations[-1]["reason"]
    scratch = manifest.get("scratch")
    scratch = scratch if isinstance(scratch, dict) else {}

    def section(name: str) -> dict | None:
        value = manifest.get(name)
        return value if isinstance(value, dict) else None

    return {
        "run_id": _text(manifest.get("run_id")),
        "mode": _text(manifest.get("mode")),
        "project_stage": _text(manifest.get("project_stage")),
        "state": state,
        "reason": reason,
        "complete": scratch.get("complete")
        if isinstance(scratch.get("complete"), bool)
        else None,
        "until": _text(scratch.get("until")),
        "past_barrier_only": scratch.get("past_barrier_only") is True,
        "past_barrier_code": scratch.get("code")
        if isinstance(scratch.get("code"), dict)
        else None,
        "corpus_stages": [
            stage
            for stage in _list(scratch.get("corpus_stages"))
            if isinstance(stage, str)
        ],
        "started_at": _text(manifest.get("started_at")),
        "ended_at": _text(manifest.get("ended_at")),
        "seconds": sum(i["seconds"] or 0.0 for i in invocations)
        if invocations and current.liveness != UNKNOWN
        else None,
        "first_event_at": fold.first_at.isoformat() if fold.first_at else None,
        "last_event_at": fold.last_at.isoformat() if fold.last_at else None,
        "events": fold.events,
        "invocations": invocations,
        "code": section("code"),
        "engine": section("engine"),
        "roles": section("roles"),
        "cache": _text(manifest.get("cache")),
        "corpus": section("corpus"),
        "barrier": fold.barrier,
    }


def _written(path: Path) -> dict[str, Any] | None:
    """The write stage's record of what it wrote (yizkr.pipeline.
    scratchwrite), when the run directory holds one it reads."""
    found = _json(path / CORPUS_DIR / WRITE_STAGE / WRITE_RECORD)
    if not isinstance(found, dict) or not isinstance(
        found.get("depicts_left_out"), int
    ):
        return None
    return found


def _depicts(written: Mapping[str, Any] | None) -> dict[str, Any]:
    """The depicts claims the write stage left out of the batches: no
    scratch run writes one (ADR-0025 §1)."""
    if written is None:
        return {
            "status": NOT_AVAILABLE,
            "why": "no write stage of this run has run, and the write "
            "counts the depicts claims it leaves out",
        }
    return {"left_out": _count(written["depicts_left_out"])}


def _aggregate_write(written: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the write stage wrote, in counts alone."""
    if written is None:
        return {
            "status": NOT_AVAILABLE,
            "why": "no write stage of this run has run",
        }
    if written.get("skipped"):
        return {"skipped": True}
    documents = [
        record
        for record in (written.get("documents") or {}).values()
        if isinstance(record, dict)
    ]

    def total(key: str) -> int:
        return sum(
            _count(record.get(key))
            for record in documents
            if isinstance(record.get(key), int)
        )

    counted = {
        "skipped": False,
        "documents_written": len(documents),
        "statements_written": total("written"),
        "statements_referenced": total("referenced"),
        "claims_skipped": total("skipped"),
        "claims_refused": total("refused"),
        "items_minted": total("items_minted"),
        "notes_written": total("notes_written"),
        "batches_refused": len(written.get("refused") or {}),
        "documents_failed": len(written.get("failed") or {}),
        "contents_recorded": bool(written.get("recorded")),
    }
    # of the claims refused, those whose item value is their subject's
    # item (yizkr.pipeline.writer.self_references): a record of a write
    # that did not count them holds none, so the figure is absent, not 0
    if not documents or any(
        isinstance(record.get("self_references"), int) for record in documents
    ):
        counted["claims_self_referencing"] = total("self_references")
    # the claims refused by reason, the reasons of REFUSAL_REASONS in their
    # order (yizkr.pipeline.writer): only when every document's record
    # counts them, so that they sum to the claims refused, and each reason
    # only when every record gives it a count; absent, not 0, otherwise
    by_reason = [record.get("refused_by_reason") for record in documents]
    if all(isinstance(counts, dict) for counts in by_reason):
        counted["claims_refused_by_reason"] = {
            reason: sum(_count(counts[reason]) for counts in by_reason)
            for reason in REFUSAL_REASONS
            if all(
                isinstance(counts.get(reason), int)
                and not isinstance(counts.get(reason), bool)
                for counts in by_reason
            )
        }
    return counted


def _place_stage(path: Path) -> dict[str, Any] | None:
    """The place stage's record (yizkr.pipeline.scratchwrite), when the run
    directory holds one with its counts, or one of a stage that skipped."""
    found = _json(path / CORPUS_DIR / PLACE_STAGE / WRITE_RECORD)
    if not isinstance(found, dict):
        return None
    if found.get("skipped") is True or isinstance(found.get("counts"), dict):
        return found
    return None


def _site_stage(path: Path) -> dict[str, Any] | _Unreadable | None:
    """The site stage's record (yizkr.pipeline.scratchwrite): None when the
    run directory holds none, and an _Unreadable for one that cannot be
    read or holds no JSON object."""
    found = _json(path / CORPUS_DIR / SITE_STAGE / WRITE_RECORD)
    if found is None or isinstance(found, dict | _Unreadable):
        return found
    return _Unreadable("not a JSON object")


def _aggregate_contradictions(
    sited: Mapping[str, Any] | _Unreadable | None, vocabulary: _Vocabulary
) -> dict[str, Any]:
    """The different-source contradictions the site stage counted on the
    written graph: their total and their count by property (its manifest
    key, OTHER for one the manifest does not hold). NOT_AVAILABLE, with
    why, when no site stage has run, its record cannot be read, or it does
    not count them, a count of every property included."""
    if sited is None:
        return {
            "status": NOT_AVAILABLE,
            "why": "no site stage of this run has run to its end, and the "
            "site stage counts them on the written graph",
        }
    if isinstance(sited, _Unreadable):
        return {
            "status": NOT_AVAILABLE,
            "why": "the site stage's record cannot be read",
        }
    counted = sited.get("disagreements")
    if not isinstance(counted, dict):
        counted = {}
    total, by_property = counted.get("total"), counted.get("by_property")
    if (
        _counted(total) is None
        or not isinstance(by_property, dict)
        or any(_counted(count) is None for count in by_property.values())
    ):
        return {
            "status": NOT_AVAILABLE,
            "why": "the run's site stage did not record them",
        }
    return {
        "different_source": _count(total),
        "by_property": _folded(
            {name: _count(count) for name, count in by_property.items()},
            lambda name: _known(name, vocabulary.properties),
        ),
    }


def _aggregate_releases(
    sited: Mapping[str, Any] | _Unreadable | None, vocabulary: _Vocabulary
) -> dict[str, Any]:
    """The possibly-living count and the releases by cause the site stage
    counted on the written graph (ADR-0040 §7): the people it lists, those
    possibly living and those released, the released by each cause
    (staticsite.RELEASE_CAUSES; one person may count under several), the
    people a union's end alone releases, the unknown dates of death by
    the type of their source, and the derived "died by" dates by the type
    of the document each rests on. A type is a manifest key, or OTHER.
    NOT_AVAILABLE, with why, when no site stage has run, its record cannot
    be read, or it does not count them."""
    if sited is None:
        return {
            "status": NOT_AVAILABLE,
            "why": "no site stage of this run has run to its end, and the "
            "site stage counts them on the written graph",
        }
    if isinstance(sited, _Unreadable):
        return {
            "status": NOT_AVAILABLE,
            "why": "the site stage's record cannot be read",
        }
    counted = sited.get("privacy")
    if not isinstance(counted, dict):
        counted = {}
    totals = [
        _counted(counted.get(name))
        for name in (
            "people",
            "possibly_living",
            "released",
            "ended_by_death_of_alone",
        )
    ]
    names = (
        "releases",
        "unknown_date_of_death_by_source",
        "derived_by_source",
    )
    tallies = [_tally(counted.get(name)) for name in names]
    whole = [
        tally is not None and len(tally) == len(counted[name])
        for tally, name in zip(tallies, names, strict=True)
    ]
    if None in totals or not all(whole):
        return {
            "status": NOT_AVAILABLE,
            "why": "the run's site stage did not record them",
        }
    people, living, released, alone = totals
    causes, unknown, derived = tallies

    def kind(value: Any) -> str:
        if value == UNSTATED_KIND:
            return value
        return _known(value, vocabulary.items)

    return {
        "people": people,
        "possibly_living": living,
        "released": released,
        "by_cause": {
            cause: _count(causes.get(cause, 0)) for cause in RELEASE_CAUSES
        },
        "ended_by_death_of_alone": alone,
        "unknown_date_of_death_by_source": _folded(unknown, kind),
        "derived_by_source": _folded(derived, kind),
    }


def _place_cycles(
    placed: Mapping[str, Any] | None, documents: Mapping[str, Document]
) -> list[dict[str, str]]:
    """Each link the place stage refused as it would close a cycle, by the
    labels of its two places and the document that states it: for the
    local report alone, as labels and file names are local-only data."""
    if placed is None or placed.get("skipped"):
        return []
    found = []
    for refused in placed.get("refused") or []:
        if not isinstance(refused, dict):
            continue
        sha1 = refused.get("sha1")
        document = documents.get(sha1) if isinstance(sha1, str) else None
        found.append(
            {
                "place": str(refused.get("child_label") or ""),
                "container": str(refused.get("parent_label") or ""),
                "document": (
                    f"{sha1[:12]} {document.files[0]}"
                    if document is not None and document.files
                    else str(sha1 or "")[:12]
                ),
            }
        )
    return found


def _aggregate_places(placed: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the place stage asked and wrote, in counts alone."""
    if placed is None:
        return {
            "status": NOT_AVAILABLE,
            "why": "no place stage of this run has run to its end",
        }
    if placed.get("skipped"):
        return {"skipped": True}
    counts = placed["counts"]
    return {
        "skipped": False,
        **{
            shown: _count(counts.get(key))
            for key, shown in PLACE_COUNTS.items()
        },
        "contents_recorded": bool(placed.get("recorded")),
    }


def _clusters(path: Path, fold: _Fold) -> dict[str, Any]:
    """The clustering stage: its state, and the counts the summary of its
    identity map gives, when the run directory holds a map of the format
    the report reads; NOT_RUN when the run has no such stage."""
    attempt = fold.corpus.get(CLUSTERING)
    found = _json(path / CORPUS_DIR / CLUSTERING / IDENTITY_MAP)
    record: dict[str, Any] = {
        "status": attempt.shown_status if attempt is not None else NOT_RUN
    }
    if found is None:
        if attempt is not None:
            record["map"] = "missing"
        return record
    summary = found.get("summary") if isinstance(found, dict) else None
    if (
        not isinstance(found, dict)
        or found.get("format") != IDENTITY_MAP_FORMAT
        or not isinstance(summary, dict)
    ):
        record["map"] = "unreadable"
        return record

    def number(*keys: str) -> int | None:
        value: Any = summary
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return _count(value) if isinstance(value, int) else None

    record["map"] = "read"
    record["counts"] = {
        "documents": number("documents"),
        "mentions": number("mentions"),
        "clustered mentions": number("clustered_mentions"),
        "unclustered mentions": number("unclustered_mentions"),
        "recordless mentions": number("recordless_mentions"),
        "identity clusters": number("identity_clusters"),
        "confident merges": number("clusters", "confident"),
        "mentions merged": number("cluster_mentions", "confident"),
        "confident component merges": number(
            "clusters", "confident_component"
        ),
        "mentions merged by confident component": number(
            "cluster_mentions", "confident_component"
        ),
        "adjudicated merges": number("clusters", "adjudicated"),
        "mentions merged by adjudication": number(
            "cluster_mentions", "adjudicated"
        ),
        "members adjudicated apart": number("adjudicated_apart"),
        "ambiguous, left split": number("clusters", "ambiguous"),
        "ambiguous mentions": number("cluster_mentions", "ambiguous"),
        "conflicting": number("clusters", "conflicting"),
        "conflicting mentions": number("cluster_mentions", "conflicting"),
        "conflicting, hard": number("conflicting_hard"),
        "singletons": number("singletons"),
        "candidate pairs": number("candidate_pairs"),
        "confident pairs": number("confident_pairs"),
        "ambiguous pairs": number("ambiguous_pairs"),
        "adjudication calls": number("adjudication", "calls_ambiguous_pairs"),
        "pairs adjudicated": number("adjudication", "asked_pairs"),
        "pairs not asked, a same cannot merge": number(
            "adjudication", "unmergeable_pairs_not_asked"
        ),
        "adjudication calls made": number("adjudication", "calls"),
        "verdicts same": number("adjudication", "verdicts", "same"),
        "verdicts different": number("adjudication", "verdicts", "different"),
        "verdicts uncertain": number("adjudication", "verdicts", "uncertain"),
        "pairs without a verdict": number("adjudication", "unanswered_pairs"),
        "adjudication lines refused": number("adjudication", "rejected_lines"),
        "adjudication calls refused": number("adjudication", "refused_calls"),
        "adjudication answers in conflict": number(
            "adjudication", "conflicting_answers"
        ),
        "hub keys, not blocked on": number("hub_keys"),
        "mentions holding them": number("hub_mentions"),
    }
    by_kind = summary.get("clustered_by_kind")
    record["by_kind"] = (
        {k: _count(v) for k, v in by_kind.items() if isinstance(k, str)}
        if isinstance(by_kind, dict)
        else {}
    )
    return record


def _flags(path: Path) -> dict[str, Any]:
    """Flag counts by tier and class. No stage of a run makes flags yet,
    so there are none to read: the report says they are not available,
    rather than count none. This is where the report reads the flags a
    stage keeps among its outputs in the run directory at `path`, once
    one does."""
    return {"status": NOT_AVAILABLE, "why": "no stage of this run makes flags"}


# -- the aggregates -----------------------------------------------------------


@dataclass(frozen=True)
class _Vocabulary:
    """The stages the aggregates may name (the per-document ones, the
    corpus stages registered, and those the run records), and the model
    manifest's properties and item keys."""

    stages: frozenset[str]
    properties: frozenset[str]
    items: frozenset[str]

    @classmethod
    def of(cls, manifest: Mapping[str, Any]) -> _Vocabulary:
        scratch = manifest.get("scratch")
        recorded = (
            scratch.get("corpus_stages") if isinstance(scratch, dict) else None
        )
        corpus = {stage.name for stage in CORPUS_STAGES} | {CLUSTERING}
        corpus |= {
            stage
            for stage in (recorded if isinstance(recorded, list) else [])
            if isinstance(stage, str) and _STAGE.fullmatch(stage)
        }
        properties, items = load_vocabulary()
        return cls(
            stages=DOCUMENT_STAGE_NAMES | frozenset(corpus),
            properties=frozenset(properties),
            items=frozenset(items),
        )

    def stage(self, name: Any) -> str:
        return _known(name, self.stages)


def _known(value: Any, names: Iterable[str]) -> str:
    """`value` when it is one of `names`, else OTHER."""
    return value if isinstance(value, str) and value in names else OTHER


def _kind(value: Any) -> str:
    return _known(value, KINDS)


def _joined(value: Any, names: Iterable[str]) -> str:
    """Reasons joined by ` + ` (`adopted + key match`), when each is one
    of `names`; else OTHER."""
    names = frozenset(names)
    if isinstance(value, str) and all(
        part in names for part in value.split(" + ")
    ):
        return value
    return OTHER


def _language(value: Any) -> str:
    if isinstance(value, str) and _LANGUAGE.fullmatch(value):
        return value
    return OTHER


def _attention_label(reason: Any) -> str:
    return _known(reason_label(reason), ATTENTION_LABELS)


def _exception(name: Any) -> str | None:
    """The class an exception's name names, without the module path
    before it (`ExtractionFailed` for `yizkr.pipeline.chunking.
    ExtractionFailed`); None when `name` is no exception's name
    (monitor._exception_name)."""
    if not isinstance(name, str) or not _exception_name(name):
        return None
    return _CLASS_NAME.fullmatch(name).group(1)


def _failure_label(reason: Any) -> str:
    """A failure as the aggregates show it: the class of the exception it
    names, or the label of a document's failure outside its stages; else
    OTHER."""
    label = failure_label(reason)
    if label in FAILURE_LABELS:
        return label
    return _exception(label) or OTHER


def _stop_reason(reason: Any, vocabulary: _Vocabulary) -> str | None:
    """Why an invocation ended short, as the aggregates show it: the
    class of the exception it names, or the slices that stopped it
    (`kind:media aborted`), each of a known stage or kind, or a fixed
    liveness explanation; else OTHER. None for no reason."""
    if not isinstance(reason, str) or not reason:
        return None
    if reason in LIVENESS_REASONS:
        return reason
    found = _exception(reason)
    if found is not None:
        return found
    for part in reason.split("; "):
        match = _STOP.fullmatch(part)
        what, _, name = (match.group(1) if match else "").partition(":")
        if (
            match is None
            or (what == "stage" and name not in vocabulary.stages)
            or (what == "kind" and name not in KINDS)
        ):
            return OTHER
    return reason


def _share(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


def _mean(total: float, count: int) -> float | None:
    return round(total / count, 3) if count else None


def _by_count(counter: Mapping[str, int]) -> dict[str, int]:
    return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))


def _folded(
    counter: Mapping[Any, int], known: Callable[[Any], str]
) -> dict[str, int]:
    """A counter with each name as `known` shows it (OTHER for a name it
    does not know), the most frequent first."""
    shown: Counter = Counter()
    for name, count in counter.items():
        shown[known(name)] += count
    return _by_count(shown)


def _aggregate(
    *,
    run: Mapping[str, Any],
    fold: _Fold,
    documents: dict[str, Document],
    entries: int,
    failed: list[dict],
    alerts: _Alerts | None,
    control: list[dict] | None,
    clusters: Mapping[str, Any],
    flags: Mapping[str, Any],
    vocabulary: _Vocabulary,
    now: datetime,
    written: Mapping[str, Any] | None = None,
    placed: Mapping[str, Any] | None = None,
    sited: Mapping[str, Any] | _Unreadable | None = None,
) -> dict[str, Any]:
    """The report's aggregates, which report.md shows all of but the
    documents per language: counts, rates and times, keyed by names of
    the vocabulary alone, with OTHER for any name it does not hold. No
    document, file, path, label, excerpt, quote or free-text reason is
    ever put in them."""
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "run": _aggregate_run(run, vocabulary),
        "documents": _aggregate_documents(documents, entries, failed, fold),
        "stages": _aggregate_stages(documents, fold, vocabulary),
        "corpus_stages": _aggregate_corpus(fold, run, vocabulary),
        "anomalies": _aggregate_alerts(alerts, fold, vocabulary),
        "content": _aggregate_content(
            documents, clusters, flags, vocabulary, written, placed, sited
        ),
        "assignment_admission": _aggregate_admission(documents),
        "calls": _aggregate_calls(fold, vocabulary),
        "control": _aggregate_control(control, vocabulary),
    }


def _hexed(value: Any) -> str | None:
    if isinstance(value, str) and _HEX.fullmatch(value):
        return value[:12]
    return None


def _version(value: Any) -> str | None:
    if isinstance(value, str) and _VERSION.fullmatch(value):
        return value
    return None


def _aggregate_run(
    run: Mapping[str, Any], vocabulary: _Vocabulary
) -> dict[str, Any]:
    code = run.get("code") or {}
    engine = run.get("engine") or {}
    past = run.get("past_barrier_code") or {}
    roles = {}
    for role, settings in (run.get("roles") or {}).items():
        name = _known(role, ROLES)
        if not isinstance(settings, dict) or name in roles:
            continue
        client = settings.get("client")
        client = client if isinstance(client, dict) else {}
        model = (client or settings).get("model")
        effort = (client or settings).get("effort")
        epoch = settings.get("epoch")
        roles[name] = {
            "model": (
                model
                if isinstance(model, str) and _MODEL.fullmatch(model)
                else OTHER
            )
            if model
            else None,
            "effort": _known(effort, EFFORTS) if effort else None,
            "epoch": epoch
            if isinstance(epoch, int) and not isinstance(epoch, bool)
            else None,
            "refresh": settings.get("refresh") is True,
            "config": _hexed(client.get("config_hash")),
        }
    invocations = run.get("invocations") or []
    barrier = run.get("barrier")
    return {
        "run_id": run["run_id"]
        if isinstance(run.get("run_id"), str)
        and _RUN_ID.fullmatch(run["run_id"])
        else None,
        "mode": _known(run.get("mode"), MODES) if run.get("mode") else None,
        "project_stage": _known(run.get("project_stage"), PROJECT_STAGES)
        if run.get("project_stage")
        else None,
        "state": _known(run.get("state"), RUN_STATES),
        "reason": _stop_reason(run.get("reason"), vocabulary),
        "complete": run.get("complete"),
        "until": vocabulary.stage(run["until"]) if run.get("until") else None,
        "past_barrier_only": bool(run.get("past_barrier_only")),
        "invocations": len(invocations),
        "ends": _folded(
            Counter(invocation["end"] for invocation in invocations),
            lambda value: _known(value, INVOCATION_ENDS),
        ),
        "started_at": _iso(run.get("started_at")),
        "ended_at": _iso(run.get("ended_at")),
        "seconds": run.get("seconds"),
        "barrier": {
            "documents": barrier["documents"],
            "failed": barrier["failed"],
        }
        if isinstance(barrier, dict)
        else None,
        "code": {
            "version": _version(code.get("version")),
            "commit": _hexed(code.get("commit")),
            # only whether the code differed from its commit: the hash of
            # a small difference would confirm a guess at it
            "dirty": code.get("dirty")
            if isinstance(code.get("dirty"), bool)
            else None,
            "past_barrier_commit": _hexed(past.get("commit")),
        },
        "engine": {
            "name": _known(engine.get("name"), ENGINES)
            if engine.get("name")
            else None,
            "cli_version": _version(engine.get("cli_version")),
        },
        "roles": dict(sorted(roles.items())),
    }


def _iso(value: Any) -> str | None:
    moment = _time(value)
    return moment.isoformat() if moment is not None else None


def _aggregate_documents(
    documents: dict[str, Document],
    entries: int,
    failed: list[dict],
    fold: _Fold,
) -> dict[str, Any]:
    planned = [document for document in documents.values() if document.planned]
    languages: Counter = Counter()
    language_kinds: dict[str, Counter] = {}
    routes: Counter = Counter()
    resolved: Counter = Counter()
    page_methods: Counter = Counter()
    annotated_pages = 0
    slide_states: Counter = Counter()
    slide_routes: Counter = Counter()
    slide_reasons: Counter = Counter()
    slide_limitations: Counter = Counter()
    # each container's derived images, by the container's route (a PDF
    # read page by page, a deck): how many containers place how many
    # images, and the images themselves, each once however many place it
    images_per: dict[str, Counter] = {"pdf-pages": Counter(), DECK: Counter()}
    images: dict[str, set[str]] = {"pdf-pages": set(), DECK: set()}
    untranscribed = 0
    for document in planned:
        if "transcription" not in document.stages:
            continue
        transcription = document.views.get("transcription")
        if transcription is None:
            untranscribed += 1
            continue
        language = _language(transcription["language"])
        languages[language] += 1
        language_kinds.setdefault(language, Counter())[
            _kind(document.kind)
        ] += 1
        routes[_known(transcription["route"], ROUTES)] += 1
        if transcription["resolved"]:
            resolved[_known(transcription["resolved"], RESOLUTIONS)] += 1
        container = transcription["route"]
        if container not in images:
            continue
        if container == "pdf-pages":
            page_methods.update(transcription.get("page_methods") or {})
            annotated_pages += transcription.get("annotated_pages") or 0
        elif container == DECK:
            routing = transcription["slide_routing"]
            slide_states[routing["status"]] += 1
            for slide in routing.get("slides", ()):
                slide_routes[slide["route"]] += 1
                slide_reasons[slide["reason"]] += 1
                slide_limitations.update(slide["limitations"])
        placed = transcription.get("images") or []
        if placed:
            images_per[container][str(len(placed))] += 1
            images[container].update(placed)
    return {
        "planned": len(planned),
        "files": entries,
        "duplicates": max(0, entries - len(planned)),
        "canaries": sum(document.canary for document in planned),
        "not_planned": len(documents) - len(planned),
        "by_kind": _folded(Counter(d.kind for d in planned), _kind),
        "languages": {
            language: {
                "documents": count,
                "by_kind": _by_count(language_kinds[language]),
            }
            for language, count in _by_count(languages).items()
        },
        "untranscribed": untranscribed,
        "routes": _by_count(routes),
        "language_resolved": _by_count(resolved),
        # the pages of the PDFs read page by page, by the method that read
        # each, and those of their text-layer pages that show annotations
        # the text layer leaves unread
        "pdf_pages": _by_count(page_methods),
        "pdf_pages_annotated": annotated_pages,
        "slide_routing": {
            "recorded_documents": slide_states["recorded"],
            "unavailable_documents": slide_states["unavailable"],
            "invalid_documents": slide_states["invalid"],
            "by_route": _by_count(slide_routes),
            "by_reason": _by_count(slide_reasons),
            "limitations": _by_count(slide_limitations),
        },
        # the images placed within the pages of the PDFs read page by page
        # and read on their own, per PDF (ADR-0008): the PDFs that place
        # any, the images they place (an image counted once per PDF), the
        # distinct images (once however many PDFs place one), and how many
        # PDFs place how many; and the same of the images the decks embed
        # on their slides and read on their own
        "pdf_images": _placed(images_per["pdf-pages"], images["pdf-pages"]),
        "deck_images": _placed(images_per[DECK], images[DECK], "deck"),
        # the images of either that are documents of their own, excerpts
        "excerpts": sum(d.kind == EXCERPT for d in planned),
        "failed": len(failed),
        # the planned documents that failed, by the kind the plan gives
        # each; the others (a source that could not be read has no SHA-1
        # to plan) by the kind their events give
        "failed_by_kind": _folded(
            Counter(f["kind"] for f in failed if f["planned"]), _kind
        ),
        "failed_unplanned": sum(not f["planned"] for f in failed),
        "failed_unplanned_by_kind": _folded(
            Counter(f["kind"] for f in failed if not f["planned"]), _kind
        ),
        "failed_unread": sum(f["subject"] is None for f in failed),
        "failed_by_label": _folded(
            Counter(f["reason"] for f in failed), _failure_label
        ),
        "set_aside": _by_count(
            Counter(
                "transcription views" if record["stage"] else "directories"
                for record in fold.set_aside
            )
        ),
        "views_not_read": sum(bool(d.unread) for d in planned),
    }


def _placed(
    per: Counter, images: set[str], container: str = "pdf"
) -> dict[str, Any]:
    """The images a kind of container places and reads on their own, as
    the documents' aggregates give them (_aggregate_documents)."""
    return {
        f"{container}s": sum(per.values()),
        "placed": sum(int(n) * c for n, c in per.items()),
        "distinct": len(images),
        f"per_{container}": dict(
            sorted(per.items(), key=lambda item: int(item[0]))
        ),
    }


# the stage table's columns, which partition a stage's documents
STAGE_COLUMNS = (
    PENDING,
    HELD,
    RUNNING,
    UNKNOWN,
    INTERRUPTED,
    CANCELLED,
    COMPUTED,
    REUSED,
    NEEDS_ATTENTION,
    FAILED,
)


def _aggregate_stages(
    documents: dict[str, Document], fold: _Fold, vocabulary: _Vocabulary
) -> list[dict[str, Any]]:
    """One row per stage, in the order the plan gives them, then any other
    stage the events name: its documents by status, how its completed
    ones came about, what forced its computed ones to the engine, its
    attention and failure labels, its calls and its time."""
    rows: dict[str, dict[str, Any]] = {}
    for document in documents.values():
        for stage, attempt in document.stages.items():
            name = vocabulary.stage(stage)
            row = rows.get(name)
            if row is None:
                row = rows[name] = {
                    "documents": 0,
                    **dict.fromkeys(STAGE_COLUMNS, 0),
                    "reused_by": Counter(),
                    "attention_by": Counter(),
                    "attention_labels": Counter(),
                    "failure_labels": Counter(),
                    "forced": Counter(),
                    "views_not_read": 0,
                    "totals": _StageTotals(),
                }
            row["documents"] += 1
            status = attempt.shown_status
            if status in (DONE, NEEDS_ATTENTION):
                how = attempt.how or COMPUTED
                came = COMPUTED if how == COMPUTED else REUSED
                if how == COMPUTED:
                    row["forced"][_joined(attempt.forced(), FORCED)] += 1
                if status == NEEDS_ATTENTION:
                    row[NEEDS_ATTENTION] += 1
                    row["attention_by"][came] += 1
                    for reason in attempt.attention:
                        row["attention_labels"][_attention_label(reason)] += 1
                else:
                    row[came] += 1
                    if came == REUSED:
                        row["reused_by"][_joined(how, REUSE_REASONS)] += 1
                row["views_not_read"] += stage in document.unread
            elif status == FAILED:
                row[FAILED] += 1
                row["failure_labels"][_failure_label(attempt.reason)] += 1
            else:
                row[status] += 1
    for stage, totals in fold.stages.items():
        row = rows.get(vocabulary.stage(stage))
        if row is not None and stage not in fold.corpus:
            shown = row["totals"]
            shown.engine += totals.engine
            shown.cached += totals.cached
            shown.calls += totals.calls
            shown.seconds += totals.seconds
            shown.timed += totals.timed
    by_cache = fold.calls.cache_events > 0
    return [_stage_row(name, row, by_cache) for name, row in rows.items()]


def _stage_row(
    name: str, row: dict[str, Any], by_cache: bool
) -> dict[str, Any]:
    """A stage's row. Its engine calls are the cache's misses and replays
    when the run has the cache's events (`by_cache`), and else the
    engine's call events, as the live monitor counts them."""
    totals = row.pop("totals")
    completed = row[COMPUTED] + row[REUSED] + row[NEEDS_ATTENTION]
    engine = totals.engine if by_cache else totals.calls
    return {
        "name": name,
        **{
            key: _by_count(value) if isinstance(value, Counter) else value
            for key, value in row.items()
        },
        "failure_rate": _share(row[FAILED], row["documents"]),
        "attention_rate": _share(row[NEEDS_ATTENTION], completed),
        "engine_calls": engine,
        "cached_calls": totals.cached,
        "cache_share": _share(totals.cached, engine + totals.cached)
        if by_cache
        else None,
        "call_events": totals.calls,
        "timed": totals.timed,
        "seconds": round(totals.seconds, 3),
        "mean_seconds": _mean(totals.seconds, totals.timed),
    }


def _aggregate_corpus(
    fold: _Fold, run: Mapping[str, Any], vocabulary: _Vocabulary
) -> list[dict[str, Any]]:
    """Each corpus stage the run records or the events name: its state
    (NOT_RUN for one no event names), its attention labels, each once and
    never counted, and its failure."""
    names = dict.fromkeys(run.get("corpus_stages") or [])
    names.update(dict.fromkeys(fold.corpus))
    shown = []
    for stage in names:
        attempt = fold.corpus.get(stage)
        shown.append(
            {
                "name": vocabulary.stage(stage),
                "state": attempt.shown_status if attempt else NOT_RUN,
                "attention": sorted(
                    set(map(_attention_label, attempt.attention))
                    if attempt
                    else ()
                ),
                "failure": _failure_label(attempt.reason)
                if attempt is not None and attempt.status == FAILED
                else None,
                "seconds": attempt.seconds if attempt else None,
            }
        )
    return shown


def _aggregate_alerts(
    alerts: _Alerts | None, fold: _Fold, vocabulary: _Vocabulary
) -> dict[str, Any]:
    if alerts is None:
        return {"status": NOT_AVAILABLE, "why": f"{ALERTS} cannot be read"}
    by_check: dict[str, Counter] = {}
    by_stage: dict[str, Counter] = {}
    for (_subject, stage, check), status in alerts.findings.items():
        by_check.setdefault(_known(check, CHECKS), Counter())[status] += 1
        # an alert on the run as a whole (its thresholds) names no stage
        shown = stage if stage in (RUN, WRITE) else vocabulary.stage(stage)
        by_stage.setdefault(shown, Counter())[status] += 1
    lines = _folded(alerts.by_check, lambda value: _known(value, CHECKS))
    statuses = Counter(alerts.findings.values())
    return {
        "alerts": alerts.lines,
        "findings": len(alerts.findings),
        "new": statuses["new"],
        "carried": statuses["carried"],
        "by_check": {
            check: {
                "new": counts["new"],
                "carried": counts["carried"],
                "alerts": lines.get(check, 0),
            }
            for check, counts in sorted(by_check.items())
        },
        "by_stage": {
            stage: {"new": counts["new"], "carried": counts["carried"]}
            for stage, counts in sorted(by_stage.items())
        },
        "check_errors": fold.anomaly_errors,
        "rechecks": fold.rechecks,
    }


def _aggregate_content(
    documents: dict[str, Document],
    clusters: Mapping[str, Any],
    flags: Mapping[str, Any],
    vocabulary: _Vocabulary,
    written: Mapping[str, Any] | None = None,
    placed: Mapping[str, Any] | None = None,
    sited: Mapping[str, Any] | _Unreadable | None = None,
) -> dict[str, Any]:
    entities: Counter = Counter()
    claims: Counter = Counter()
    zero_claims: Counter = Counter()
    # the `name` claims, name forms of no stated type (ADR-0011), by the
    # kind of the document that gives them
    untyped_names: Counter = Counter()
    # the document-subject claims by the form of their subject
    # (claims.SUBJECT_FORMS)
    subject_forms: Counter = Counter()
    fallbacks: Counter = Counter()
    by_axis: Counter = Counter()
    by_category: Counter = Counter()
    set_aside: Counter = Counter()
    # the readings that set nothing aside (READING_REASONS)
    readings: Counter = Counter()
    statuses: Counter = Counter()
    notes: Counter = Counter()
    absent: Counter = Counter()
    # the rejects by reason code (claims.REJECT_REASONS), and the
    # extractions whose coverage counts none
    by_reason: Counter = Counter()
    reasons_absent = 0
    # the entity-manifest answers refused for naming an artifact kind
    # (ADR-0039 §10.1(b)), and the extractions whose coverage counts none
    manifest_artifact_kind = artifact_kind_absent = 0
    # the claims of unknown value, by property and by source kind, and the
    # manifest entities dropped for a kind only a curator makes (ADR-0040
    # §2.2, §7), with the extractions whose coverage counts none
    unknown_values: Counter = Counter()
    unknown_by_kind: Counter = Counter()
    vital_kinds: Counter = Counter()
    vital_kind_absent = 0
    record_extractions = records_given = recordless = notes_set_aside = 0
    records_set_aside = unsplit_forms = appellation_labels = 0
    appellation_parts = containers_checked = 0
    # the place containers dropped alone from records that stand, by
    # reason (claims.drop_containers)
    containers_dropped: Counter = Counter()
    # the claims whose excerpt their transcription does not hold, by
    # property (chunking.excerpt_audit), and the extractions that count
    # them, hold a miss, or give no count
    quotes_missing: Counter = Counter()
    quote_extractions = quotes_checked = quotes_without = 0
    quote_documents = quotes_absent = quotes_not_in_source = 0
    # the trailing commas the extractions' answers were read past
    # (extract.scan_json_answer), the extractions with one, and those
    # whose coverage gives no count
    trailing_commas = trailing_extractions = trailing_absent = 0
    # the readings of what documents say of their preparation
    # (yizkr.pipeline.preparation), counted by what they found and
    # marked, and the extractions whose coverage gives no count
    assisted: Counter = Counter()
    # the claims whose excerpt's language was moved in from `source`
    # (extract._normalize_claim_shape), the extractions with one, and
    # those whose coverage gives no count
    languages_moved = moved_extractions = moved_absent = 0
    batches = not_extracted = zero_entities = 0
    not_extracted_by_kind: Counter = Counter()
    # the extractions' marriages by their weddings (`_marriages`)
    marriages: Counter = Counter()
    marriage_extractions = 0
    extractions = chunks = rejected = unread = with_rejects = given = 0
    # the chunks asked again for a missing required field, the extractions
    # that asked one, and those whose coverage predates the count
    retried = retried_extractions = retried_absent = 0
    failed_rejecting = critiques = with_findings = findings = invalid = 0
    for document in documents.values():
        if not document.planned:
            continue
        batch = document.views.get("batch")
        if batch is not None:
            batches += 1
            entities.update(batch["entities"])
            claims.update(batch["claims"])
            unknown_values.update(batch["unknown_values"])
            if batch["unknown_values"]:
                unknown_by_kind[_kind(document.kind)] += batch[
                    "unknown_values"
                ].total()
            subject_forms.update(batch["subject_forms"])
            not_extracted += batch["not_extracted"]
            not_extracted_by_kind.update(batch["not_extracted_by_kind"])
            # a batch whose claims the merge derived, all of them, from
            # the place records holds none the model's answers gave
            if batch["claims"].total() <= batch["derived_claims"]:
                zero_claims[_kind(document.kind)] += 1
            if batch["claims"].get("name"):
                untyped_names[_kind(document.kind)] += batch["claims"]["name"]
            zero_entities += not batch["entities"].total()
            if batch["marriages"] is not None:
                marriage_extractions += 1
                marriages.update(batch["marriages"])
        coverage = document.views.get("coverage")
        if coverage is not None and batch is not None:
            extractions += 1
            chunks += coverage["chunks"]
            if coverage.get("retried_chunks") is None:
                retried_absent += 1
            else:
                retried += coverage["retried_chunks"]
                retried_extractions += bool(coverage["retried_chunks"])
            rejected += coverage["rejected_claims"]
            unread += coverage["unread_objects"]
            given += max(0, batch["claims"].total() - batch["derived_claims"])
            with_rejects += bool(
                coverage["rejected_claims"] or coverage["unread_objects"]
            )
            if coverage.get("rejected_by_reason") is None:
                reasons_absent += 1
            else:
                by_reason.update(coverage["rejected_by_reason"])
            if coverage.get("manifest_artifact_kind") is None:
                artifact_kind_absent += 1
            else:
                manifest_artifact_kind += coverage["manifest_artifact_kind"]
            if coverage.get("manifest_vital_kind") is None:
                vital_kind_absent += 1
            else:
                vital_kinds.update(coverage["manifest_vital_kind"])
            fallbacks.update(
                _known(tier, FALLBACK_TIERS) for tier in coverage["fallback"]
            )
            commas = coverage.get("trailing_commas")
            if commas is None:
                trailing_absent += 1
            else:
                trailing_commas += commas
                trailing_extractions += bool(commas)
            reading = coverage.get("machine_assisted")
            if reading is None:
                assisted["absent"] += 1
            else:
                assisted["extractions"] += 1
                assisted["unread"] += not reading["read"]
                assisted["statements"] += reading["statement"]
                assisted["pointed"] += reading["pointed"]
                assisted["all"] += reading["covers"] == "all"
                for count in ("marked", "straddling", "unlocated", "dropped"):
                    assisted[count] += reading[count]
            moved = coverage.get("excerpt_language_moved")
            if moved is None:
                moved_absent += 1
            else:
                languages_moved += moved
                moved_extractions += bool(moved)
            quotes = coverage.get("quotes")
            if quotes is None:
                quotes_absent += 1
            else:
                quote_extractions += 1
                quotes_checked += quotes["checked"]
                quotes_without += quotes["without_excerpt"]
                quote_documents += bool(quotes["not_in_source"])
                quotes_not_in_source += quotes["not_in_source"]
                quotes_missing.update(quotes["by_property"])
            records, noted = coverage["records"], coverage["notes"]
            if records is None:
                absent[_uncounted(coverage)] += 1
            else:
                record_extractions += 1
                records_given += records["given"]
                recordless += records["recordless"]
                statuses.update(records["by_status"])
                if records["set_aside_records"] is None:
                    absent["set_aside_records"] += 1
                else:
                    records_set_aside += records["set_aside_records"]
                if records["unsplit_forms"] is None:
                    absent["unsplit_forms"] += 1
                else:
                    unsplit_forms += records["unsplit_forms"]
                if records["appellation_labels"] is None:
                    absent["appellation_labels"] += 1
                else:
                    appellation_labels += records["appellation_labels"]
                if records["appellation_parts"] is None:
                    absent["appellation_parts"] += 1
                else:
                    appellation_parts += records["appellation_parts"]
                set_aside.update(records["set_aside_by_reason"])
                readings.update(records["readings_by_reason"])
                if records["containers_dropped_by_reason"] is None:
                    absent["containers"] += 1
                else:
                    containers_dropped.update(
                        records["containers_dropped_by_reason"]
                    )
                    containers_checked += records["containers_checked"] or 0
                notes.update(noted["by_category"])
                notes_set_aside += noted["set_aside"]
        failed_rejecting += document.unusable is not None
        if "critique" in document.views:
            critique = document.views["critique"]
            critiques += 1
            findings += critique["findings"]
            invalid += critique["invalid"]
            by_axis.update(critique["by_axis"])
            by_category.update(critique["by_category"])
            with_findings += bool(critique["findings"])
    return {
        "batches": batches,
        "entities": {
            "total": entities.total(),
            "not_extracted": not_extracted,
            "not_extracted_by_kind": _folded(
                not_extracted_by_kind,
                lambda value: _known(value, vocabulary.items),
            ),
            "per_batch": _mean(entities.total(), batches),
            "by_kind": _folded(
                entities, lambda value: _known(value, vocabulary.items)
            ),
        },
        "claims": {
            "total": claims.total(),
            "per_batch": _mean(claims.total(), batches),
            "by_property": _folded(
                claims, lambda value: _known(value, vocabulary.properties)
            ),
            "untyped_names_by_kind": _by_count(untyped_names),
            "unknown_values_by_property": _folded(
                unknown_values,
                lambda value: _known(value, vocabulary.properties),
            ),
            "unknown_values_by_kind": _by_count(unknown_by_kind),
        },
        "rejects": {
            "extractions": extractions,
            "rejected_claims": rejected,
            "unread_objects": unread,
            "documents": with_rejects,
            "rate": _share(rejected + unread, rejected + unread + given),
            "failed_extractions": failed_rejecting,
            "by_reason": _folded(
                by_reason, lambda value: _known(value, REJECT_REASONS)
            ),
            "by_reason_absent": reasons_absent,
            "manifest_artifact_kind": manifest_artifact_kind,
            "manifest_artifact_kind_absent": artifact_kind_absent,
            "manifest_vital_kind_by_kind": _folded(
                vital_kinds, lambda value: _known(value, vocabulary.items)
            ),
            "manifest_vital_kind_absent": vital_kind_absent,
        },
        "quotes": {
            "extractions": quote_extractions,
            "checked": quotes_checked,
            "without_excerpt": quotes_without,
            "not_in_source": quotes_not_in_source,
            "documents_with_miss": quote_documents,
            "rate": _share(quotes_not_in_source, quotes_checked),
            "not_in_source_by_property": _folded(
                quotes_missing,
                lambda value: _known(value, vocabulary.properties),
            ),
            "absent": quotes_absent,
        },
        "container_claims": _container_claims(
            claims, subject_forms, vocabulary
        ),
        "zero_claims": {
            "documents": zero_claims.total(),
            "share": _share(zero_claims.total(), batches),
            "by_kind": _by_count(zero_claims),
        },
        "zero_entities": zero_entities,
        "marriages": {
            "extractions": marriage_extractions,
            "total": marriages.total(),
            "dated_wedding": marriages["dated_wedding"],
            "undated_wedding": marriages["undated_wedding"],
            "no_wedding": marriages["no_wedding"],
        },
        "chunks": chunks,
        "retried_chunks": {
            "chunks": retried,
            "extractions": retried_extractions,
            "absent": retried_absent,
        },
        "fallbacks": _by_count(fallbacks),
        "trailing_commas": {
            "read": trailing_commas,
            "extractions": trailing_extractions,
            "absent": trailing_absent,
        },
        "machine_assisted": {
            key: assisted[key]
            for key in (
                "extractions",
                "unread",
                "statements",
                "pointed",
                "all",
                "marked",
                "straddling",
                "unlocated",
                "dropped",
                "absent",
            )
        },
        "excerpt_language_moved": {
            "moved": languages_moved,
            "extractions": moved_extractions,
            "absent": moved_absent,
        },
        "records": {
            "extractions": record_extractions,
            "given": records_given,
            "recordless": recordless,
            # each document's names are folded already (`_records`)
            "by_status": _by_count(statuses),
            "unsplit_forms": unsplit_forms,
            "set_aside_records": records_set_aside,
            "appellation_labels": appellation_labels,
            "appellation_parts": appellation_parts,
            "set_aside_reasons": set_aside.total(),
            "set_aside_by_reason": _by_count(set_aside),
            "readings": readings.total(),
            "readings_by_reason": _by_count(readings),
            "containers_checked": containers_checked,
            "containers_dropped": containers_dropped.total(),
            "containers_dropped_by_reason": _by_count(containers_dropped),
            "absent": {
                "predating": absent["predating"],
                "line_range": absent["line_range"],
                "set_aside_records": absent["set_aside_records"],
                "unsplit_forms": absent["unsplit_forms"],
                "appellation_labels": absent["appellation_labels"],
                "appellation_parts": absent["appellation_parts"],
                "containers": absent["containers"],
            },
        },
        "notes": {
            "total": notes.total(),
            "by_category": _by_count(notes),
            "set_aside": notes_set_aside,
        },
        "critic": {
            "critiques": critiques,
            "findings": findings,
            "invalid": invalid,
            "documents": with_findings,
            "per_critique": _mean(findings, critiques),
            "by_axis": _folded(by_axis, lambda value: _known(value, AXES)),
            "by_category": _folded(
                by_category, lambda value: _known(value, CATEGORIES)
            ),
        },
        "place_links": _aggregate_place_links(documents),
        "clusters": _aggregate_clusters(clusters, vocabulary),
        "depicts": _depicts(written),
        "write": _aggregate_write(written),
        "place_hierarchy": _aggregate_places(placed),
        "contradictions": _aggregate_contradictions(sited, vocabulary),
        "releases": _aggregate_releases(sited, vocabulary),
        "flags": {
            key: flags[key] for key in ("status", "why") if key in flags
        },
    }


def _aggregate_place_links(documents: dict[str, Document]) -> dict[str, Any]:
    """The container mentions and link claims the planned documents'
    extractions derived from the place records, summed over those whose
    coverage counts them (`_place_links`): the extractions counted and
    those that derived a claim, the coverage's five counts and its links
    left out by reason, and the extractions not counted, by why
    (LINKS_UNCOUNTED), never as 0. The extractions counted whose side
    output does not list the rows they derived (`unlisted`) are in neither
    join; of the others, the critique's findings on the rows derived, by
    category, in those with a critique view whose views the join reads
    (`_derived_findings`), and the rows derived by what
    the assignment path's own checks make of them, in those whose views
    the checks observed. A run none of whose extractions counts them gives
    the section as not available, with the extractions not counted."""
    sums: Counter = Counter()
    reasons: Counter = Counter()
    absent: Counter = Counter()
    joined = {
        name: Counter()
        for name in (
            "derived_claims_by_category",
            "added_containers_by_category",
            "added_mentions_by_outcome",
            "derived_claims_by_outcome",
        )
    }
    extractions = deriving = unlisted = critiques = observed = 0
    for document in documents.values():
        if not document.planned:
            continue
        view = document.views.get("place_links")
        if view is None:
            continue
        if "absent" in view:
            absent[view["absent"]] += 1
            continue
        extractions += 1
        sums.update({key: view[key] for key in LINK_COUNTS})
        deriving += bool(view["claims_derived"])
        reasons.update(view["left_out_by_reason"])
        unlisted += not view["listed"]
        for part in ("critique", "admission"):
            if view[part] is not None:
                for name, counts in view[part].items():
                    joined[name].update(counts)
        critiques += view["critique"] is not None
        observed += view["admission"] is not None
    uncounted = {why: absent[why] for why in LINKS_UNCOUNTED}
    if not extractions:
        return {
            "status": NOT_AVAILABLE,
            "why": "no extraction's coverage counts them ("
            f"{uncounted['predating']} written before the counts, "
            f"{uncounted['line_range']} fell back to line ranges, "
            f"{uncounted['empty_container']} of an empty container)",
            "absent": uncounted,
        }
    return {
        "extractions": extractions,
        "documents_deriving": deriving,
        **{key: sums[key] for key in LINK_COUNTS},
        "left_out_by_reason": _by_count(reasons),
        "absent": uncounted,
        "unlisted": unlisted,
        "critique": {
            "extractions": critiques,
            "derived_claims": joined["derived_claims_by_category"].total(),
            "derived_claims_by_category": _by_count(
                joined["derived_claims_by_category"]
            ),
            "added_containers": joined["added_containers_by_category"].total(),
            "added_containers_by_category": _by_count(
                joined["added_containers_by_category"]
            ),
        },
        "admission": {
            "extractions": observed,
            "added_mentions_by_outcome": _by_count(
                joined["added_mentions_by_outcome"]
            ),
            "derived_claims_by_outcome": _by_count(
                joined["derived_claims_by_outcome"]
            ),
        },
    }


def _admission_row(
    states: Counter,
    mentions: Counter,
    claims: Counter,
    references: Counter,
    located: Counter,
) -> dict[str, Any]:
    """One kind's figures of the assignment admission, or all kinds'."""
    return {
        "documents": states.total(),
        **{state: states[state] for state in ADMISSION_STATES},
        "mentions": mentions.total(),
        "mentions_by_outcome": _by_count(mentions),
        "anchored_share": _share(mentions[ANCHORED], mentions.total()),
        "claims": claims.total(),
        "claims_by_outcome": _by_count(claims),
        "located_share": _share(claims[LOCATED], claims.total()),
        "claims_by_references": {
            state: references[state] for state in REFERENCE_STATES
        },
        "located_by_references": {
            state: located[state] for state in REFERENCE_STATES
        },
        # the located claims none of whose local references is unanchored:
        # at most the claims the assignment path can admit
        "upper_bound": located["anchored"] + located["no_local_reference"],
    }


def _aggregate_admission(documents: dict[str, Document]) -> dict[str, Any]:
    """What the assignment path's own checks make of each planned
    document's saved views (`_admission`), by the document's kind and for
    all kinds: every planned document is counted under how it stands for
    them (ADMISSION_STATES), one with no directory to read as UNREADABLE
    when its batch's stage completed and as NO_BATCH otherwise, and only an
    observed one counts mentions and claims."""
    parts = ("states", "mentions", "claims", "references", "located")
    kinds: dict[str, dict[str, Counter]] = {}
    for document in documents.values():
        if not document.planned:
            continue
        admission = document.views.get("admission") or {
            "status": UNREADABLE if _batch_stage(document) else NO_BATCH
        }
        counts = kinds.setdefault(
            _kind(document.kind), {part: Counter() for part in parts}
        )
        counts["states"][admission["status"]] += 1
        if admission["status"] == OBSERVED:
            counts["mentions"].update(admission["mentions"])
            counts["claims"].update(admission["claims"])
            counts["references"].update(admission["references"])
            counts["located"].update(admission["located_references"])
    every = {part: Counter() for part in parts}
    for counts in kinds.values():
        for part in parts:
            every[part].update(counts[part])
    ordered = sorted(
        kinds.items(), key=lambda item: (-item[1]["states"].total(), item[0])
    )
    return {
        "all": _admission_row(*(every[part] for part in parts)),
        "by_kind": {
            kind: _admission_row(*(counts[part] for part in parts))
            for kind, counts in ordered
        },
    }


def _subject_forms(claims: list[dict], entities: list[dict]) -> Counter:
    """A batch's document-subject claims by the form of their subject
    (claims.SUBJECT_FORMS, ADR-0039 §10.1), read from the claims as the
    batch view holds them: an artifact subject is its source, or else an
    artifact the source places, which validation let through; a local
    subject is the artifact a structured record makes when its kind
    (its entity's, or its own `instance_of`) is an artifact kind, and the
    source's mention of an artifact when it is an unclassified entity; a
    QID subject is the existing item a curator confirmed one of those as
    when the claim records that local subject (`confirmed_from`) and its
    kind is one of those (claims.confirmed_kind). A subject of any other
    form, which validation refuses, is `other`. The counts name no
    document."""
    acceptance = load_acceptance()
    kinds = {_text(e.get("id")): _text(e.get("kind")) for e in entities if e}
    qids = {_text(e.get("id")): _text(e.get("qid")) for e in entities if e}
    forms: Counter = Counter()
    for claim in claims:
        if _text(claim.get("property")) not in acceptance.document_subjects:
            continue
        subject = claim.get("subject")
        subject = subject if isinstance(subject, dict) else {}
        source = claim.get("source")
        artifact = source.get("artifact") if isinstance(source, dict) else None
        own = artifact.get("sha1") if isinstance(artifact, dict) else None
        if subject.get("kind") == "artifact":
            form = SOURCE_FORM if subject.get("sha1") == own else PLACED_FORM
        elif subject.get("kind") == "local":
            kind = kinds.get(
                _text(subject.get("local_id")),
                _text(subject.get("instance_of")),
            )
            form = (
                RECORD_FORM
                if kind in acceptance.artifact_kinds
                else MENTION_FORM
                if kind == MENTION_KIND
                else "other"
            )
        elif subject.get("kind") == "qid":
            former = claim.get("confirmed_from")
            former = former if isinstance(former, dict) else {}
            local_id = _text(former.get("local_id"))
            kind = (
                None
                if local_id is None
                else _text(former.get("instance_of"))
                if local_id not in kinds
                else kinds[local_id]
                if qids[local_id] == _text(subject.get("qid"))
                else None
            )
            form = (
                CONFIRMED_FORM
                if kind in acceptance.artifact_kinds or kind == MENTION_KIND
                else "other"
            )
        else:
            form = "other"
        forms[form] += 1
    return forms


def _container_claims(
    claims: Mapping[str, int],
    subject_forms: Mapping[str, int],
    vocabulary: _Vocabulary,
) -> dict[str, Any]:
    """What sources say of the artifacts themselves (ADR-0039), from the
    batches' claims by property: the captions given, a container's words
    about an image it places (`placed_subject`), the document-subject
    claims by property (`document_subject`), and those claims by the form
    of their subject (claims.SUBJECT_FORMS, ADR-0039 §10.1): about the
    source itself, an artifact it places, the artifact its structured
    record makes, its mention of an artifact it only writes about, or
    the existing item a curator confirmed either of those two as (each
    counted, 0 included), and `other` for any other subject. The
    properties are the manifest's own, so the counts name no document."""
    acceptance = load_acceptance()
    return {
        "captions": sum(
            claims.get(key, 0) for key in sorted(acceptance.placed_subjects)
        ),
        "document_subject_by_property": _folded(
            {
                key: claims[key]
                for key in sorted(acceptance.document_subjects)
                if claims.get(key)
            },
            lambda value: _known(value, vocabulary.properties),
        ),
        "document_subject_by_form": {
            **{form: subject_forms.get(form, 0) for form in SUBJECT_FORMS},
            **(
                {"other": subject_forms["other"]}
                if subject_forms.get("other")
                else {}
            ),
        },
    }


# how report.md names each subject form (claims.SUBJECT_FORMS)
SUBJECT_FORM_NAMES = {
    SOURCE_FORM: "the source itself",
    PLACED_FORM: "an artifact it places",
    RECORD_FORM: "an artifact its record makes",
    MENTION_FORM: "an artifact it mentions",
    CONFIRMED_FORM: "an item its mention or record is confirmed as",
    "other": "other",
}


def _subject_form_counts(forms: Mapping[str, int]) -> str:
    """The document-subject claims by subject form, each named
    (SUBJECT_FORM_NAMES) with its count, in SUBJECT_FORMS order."""
    return ", ".join(
        f"{SUBJECT_FORM_NAMES.get(form, form)} {_n(count)}"
        for form, count in forms.items()
    )


def _aggregate_clusters(
    clusters: Mapping[str, Any], vocabulary: _Vocabulary
) -> dict[str, Any]:
    shown: dict[str, Any] = {
        "status": _known(clusters.get("status"), STATUSES)
    }
    if "map" in clusters:
        shown["map"] = _known(clusters["map"], MAP_STATES)
    if clusters.get("map") == "read":
        shown["counts"] = dict(clusters["counts"])
        shown["by_kind"] = _folded(
            clusters.get("by_kind") or {},
            lambda value: _known(value, vocabulary.items),
        )
    return shown


def _aggregate_calls(fold: _Fold, vocabulary: _Vocabulary) -> dict[str, Any]:
    """The calls: those that reached the engine and those the cache
    answered. The engine's are the cache's misses and replays when the
    run has the cache's events, and else its call events (a run made
    without the cache), as the live monitor counts them."""
    calls = fold.calls
    by_cache = calls.cache_events > 0
    engine = calls.engine if by_cache else calls.events
    roles: dict[str, Counter] = {}
    for role, counts in calls.roles.items():
        shown = roles.setdefault(_known(role, ROLES), Counter())
        for key in ("engine", "cached", "rejected", "replayed", "resumed"):
            shown[key] += counts[key]
    return {
        "cache_events": calls.cache_events,
        "engine": engine,
        "cached": calls.cached,
        "cache_share": _share(calls.cached, engine + calls.cached)
        if by_cache
        else None,
        "hits_by_reason": _folded(
            calls.hits, lambda value: _known(value, HIT_REASONS)
        ),
        "misses_by_reason": _folded(
            calls.misses, lambda value: _known(value, MISS_REASONS)
        ),
        "resumes": calls.resumes,
        "replays": calls.replays,
        "replays_changed": calls.changed,
        "rejections": calls.rejects,
        "adoptions": calls.adopts,
        "by_role": {
            role: dict(counts) for role, counts in sorted(roles.items())
        },
        "engine_calls": {
            "count": calls.events,
            "by_role": _folded(
                calls.event_roles, lambda value: _known(value, ROLES)
            ),
            "outcomes": _folded(
                calls.outcomes, lambda value: _known(value, CALL_OUTCOMES)
            ),
            "seconds": round(calls.seconds, 3),
            "mean_seconds": _mean(calls.seconds, calls.timed),
            "waited_seconds": round(calls.waited, 1),
            "waits": calls.waits,
            "refused": calls.refused,
            "holds": _folded(calls.holds, lambda value: _known(value, HOLDS)),
            "errors": _folded(
                calls.errors, lambda value: _exception(value) or OTHER
            ),
            "models": _folded(
                calls.models,
                lambda value: value if _MODEL.fullmatch(value) else OTHER,
            ),
        },
        "usage": _aggregate_usage(calls, vocabulary),
        "output_limit_stops": _aggregate_limit_stops(calls, vocabulary),
        "give_ups_replayed": _folded(calls.gave_up_hits, vocabulary.stage),
    }


def _aggregate_limit_stops(
    calls: _Calls, vocabulary: _Vocabulary
) -> dict[str, Any]:
    """Per stage the call events name, the calls stopped at the output
    limit: cut off there, and given up on. Counts only. RECORDED false
    when no call event of the run records why its call stopped."""
    if not calls.stops_recorded:
        return {RECORDED: False}
    rows: dict[str, Counter] = {}
    for stage, stops in calls.limit_stops.items():
        rows.setdefault(vocabulary.stage(stage), Counter()).update(stops)
    return {
        stage: {stop: rows[stage][stop] for stop in ("cut_off", "gave_up")}
        for stage in sorted(rows)
    }


def _aggregate_usage(calls: _Calls, vocabulary: _Vocabulary) -> dict[str, Any]:
    """What the calls that reached the engine reported they used, per
    stage and role as their call events name them, and in all: their
    calls, those whose stream reported their usage, and the tokens
    reported. The sums are of what was reported, so they fall short of
    what was used by the calls that reported nothing. RECORDED false when
    no call event of the run carries its usage."""
    rows: dict[tuple[str, str], Counter] = {}
    for (stage, role), used in calls.usage.items():
        key = (vocabulary.stage(stage), _known(role, ROLES))
        rows.setdefault(key, Counter()).update(used)
    total: Counter = Counter()
    for used in rows.values():
        total.update(used)
    if not total["reported"]:
        return {RECORDED: False}
    fields = ("calls", "reported", *USAGE_TOKENS)
    return {
        RECORDED: True,
        "by_stage": [
            {"stage": stage, "role": role}
            | {name: rows[(stage, role)][name] for name in fields}
            for stage, role in sorted(rows)
        ],
        "total": {name: total[name] for name in fields},
    }


def _aggregate_control(
    control: list[dict] | None, vocabulary: _Vocabulary
) -> dict[str, Any]:
    if control is None:
        return {"status": NOT_AVAILABLE, "why": f"{CONTROL} cannot be read"}

    def scope(value: Any) -> str:
        what, _, name = str(value).partition(":")
        if value == "run":
            return "run"
        if what == "stage" and name in vocabulary.stages:
            return value
        if what == "kind" and name in KINDS:
            return value
        return OTHER

    def of(action: str) -> dict[str, int]:
        return _folded(
            Counter(r["scope"] for r in control if r["action"] == action),
            scope,
        )

    return {
        "requests": len(control),
        "by_action": _folded(
            Counter(r["action"] for r in control),
            lambda value: _known(value, ACTIONS),
        ),
        "by_requester": _folded(
            Counter(r["by"] for r in control),
            lambda value: _known(value, REQUESTERS),
        ),
        "pauses": of("pause"),
        "aborts": of("abort"),
    }


# -- the sections both pages show ---------------------------------------------


@dataclass(frozen=True)
class _Table:
    head: tuple[str, ...]
    rows: list[tuple[str, ...]]
    # the columns of counts, right-aligned
    numbers: frozenset[int] = frozenset()


@dataclass(frozen=True)
class _Section:
    title: str
    blocks: list[Any]
    level: int = 2


def _n(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def _pct(share: float | None) -> str:
    return "-" if share is None else f"{100 * share:.1f}%"


def _time_of(seconds: float | None) -> str:
    return "-" if seconds is None else _duration(seconds)


def _absent(count: int | None) -> str:
    """A document's count, or why it has none: its coverage gives none
    (it predates the count, or what it gives is no count)."""
    if count is None:
        return "not counted (its coverage gives no count of it)"
    return _n(count)


def _listed(counts: Mapping[str, int], none: str = "none") -> str:
    return (
        ", ".join(f"{name} {_n(count)}" for name, count in counts.items())
        or none
    )


def _table(
    head: Iterable[str], rows: Iterable[Iterable[Any]], numbers=()
) -> _Table:
    return _Table(
        tuple(head),
        [tuple(_n(cell) for cell in row) for row in rows],
        frozenset(numbers),
    )


def _sections(aggregate: Mapping[str, Any], *, local: bool) -> list[_Section]:
    """The aggregates as sections of paragraphs, lists and tables, which
    report.md renders as Markdown and report.html (`local`) as HTML."""
    return [
        _run_section(aggregate["run"]),
        _documents_section(aggregate["documents"], local=local),
        *_stage_sections(aggregate["stages"], aggregate["corpus_stages"]),
        _anomalies_section(aggregate["anomalies"]),
        *_content_sections(aggregate["content"]),
        _admission_section(aggregate["assignment_admission"]),
        *_calls_sections(aggregate["calls"]),
        _control_section(aggregate["control"]),
    ]


def _run_section(run: Mapping[str, Any]) -> _Section:
    state = run["state"]
    if run["reason"]:
        state += f": {run['reason']}"
    if run["complete"] is not None:
        state += (
            "; went through every stage"
            if run["complete"]
            else "; not through every stage"
        )
    code = run["code"]
    engine = run["engine"]
    barrier = run["barrier"]
    rows = [
        (
            "Mode",
            ", ".join(
                part
                for part in (
                    run["mode"],
                    f"{run['project_stage']} stage"
                    if run["project_stage"]
                    else None,
                )
                if part
            )
            or "-",
        ),
        ("State", state),
        (
            "Invocations",
            f"{_n(run['invocations'])}: {_listed(run['ends'])}",
        ),
        ("Wall time", _time_of(run["seconds"]) + ", summed over invocations"),
        ("Started", run["started_at"] or "-"),
        ("Ended", run["ended_at"] or "-"),
        ("Stops after", run["until"] or "every stage"),
        (
            "Barrier",
            f"passed: {_n(barrier['documents'])} documents completed their "
            f"stages, {_n(barrier['failed'])} failed"
            if barrier
            else "not reached",
        ),
        (
            "Code",
            (code["commit"] or "unknown")
            + (", dirty" if code["dirty"] else "")
            + (f", version {code['version']}" if code["version"] else "")
            + (
                f"; past the barrier on {code['past_barrier_commit']}"
                if code["past_barrier_commit"]
                else ""
            ),
        ),
        (
            "Engine",
            (engine["name"] or "-")
            + (
                f", CLI {engine['cli_version']}"
                if engine["cli_version"]
                else ""
            ),
        ),
    ]
    blocks: list[Any] = [_table(("", ""), rows)]
    if run["state"] == "running":
        blocks.append(
            "The run is still running: every count is as the run "
            "directory held it when the report was made."
        )
    elif run["state"] == UNKNOWN:
        blocks.append(
            "The latest invocation's liveness cannot be verified. "
            "Unfinished work and elapsed time are unknown; no end timestamp "
            "has been inferred."
        )
    if run["roles"]:
        blocks.append(
            _table(
                ("Role", "Model", "Effort", "Epoch", "Refresh", "Config"),
                [
                    (
                        role,
                        settings["model"] or "engine default",
                        settings["effort"],
                        settings["epoch"],
                        settings["refresh"],
                        settings["config"] or "not started",
                    )
                    for role, settings in run["roles"].items()
                ],
            )
        )
    title = "Run report" + (f" {run['run_id']}" if run["run_id"] else "")
    return _Section(title, blocks, level=1)


def _documents_section(
    documents: Mapping[str, Any], *, local: bool
) -> _Section:
    """The documents: by kind, failed, and, in the local report alone, by
    language; report.md says where the counts per language are, and
    names no language."""
    line = (
        f"{_n(documents['planned'])} documents planned, from "
        f"{_n(documents['files'])} files ({_n(documents['duplicates'])} "
        f"with another's bytes); {_n(documents['canaries'])} canaries."
    )
    if documents["not_planned"]:
        line += (
            f" {_n(documents['not_planned'])} more that the events name and "
            "the plan does not."
        )
    blocks: list[Any] = [
        line,
        _table(
            ("Kind", "Documents", "Failed"),
            [
                (kind, count, documents["failed_by_kind"].get(kind, 0))
                for kind, count in documents["by_kind"].items()
            ],
            numbers=(1, 2),
        ),
    ]
    items = [
        f"Failed: {_n(documents['failed'])}; by reason: "
        f"{_listed(documents['failed_by_label'])}",
        f"Of them not planned: {_n(documents['failed_unplanned'])} "
        f"({_listed(documents['failed_unplanned_by_kind'])}), "
        f"{_n(documents['failed_unread'])} of them before their source "
        "could be read",
        f"Set aside to be made again: {_listed(documents['set_aside'])}",
        "Documents with a view that could not be read: "
        f"{_n(documents['views_not_read'])}",
    ]
    blocks.append(items)
    languages = documents["languages"]
    if not local:
        # the codes would list the corpus's languages, which stay private
        blocks.append(
            "Documents per language: in the local report alone "
            "(report.html, report.json)."
        )
    elif languages:
        blocks.append(
            _table(
                ("Language", "Documents", "By kind"),
                [
                    (language, entry["documents"], _listed(entry["by_kind"]))
                    for language, entry in languages.items()
                ],
                numbers=(1,),
            )
        )
    else:
        blocks.append("No transcription read.")
    blocks.append(
        [
            "Not transcribed, or its transcription not read: "
            f"{_n(documents['untranscribed'])}",
            f"Transcription routes: {_listed(documents['routes'])}",
            "Pages of PDFs read page by page, by method: "
            f"{_listed(documents['pdf_pages'])}; with annotations the text "
            f"layer leaves unread: {_n(documents['pdf_pages_annotated'])}",
            _images_line(documents),
            f"Language resolved: {_listed(documents['language_resolved'])}",
        ]
    )
    routing = documents["slide_routing"]
    blocks.append(
        [
            "PPTX layout routing: "
            f"{_n(routing['recorded_documents'])} documents recorded; "
            f"{_n(routing['unavailable_documents'])} unavailable; "
            f"{_n(routing['invalid_documents'])} invalid",
            f"Slide routes: {_listed(routing['by_route'])}; "
            f"reasons: {_listed(routing['by_reason'])}; "
            f"visual limitations: {_listed(routing['limitations'])}",
        ]
    )
    return _Section("Documents", blocks)


def _images_line(documents: Mapping[str, Any]) -> str:
    """The derived images of the PDFs read page by page and of the decks,
    and the excerpts among them, as one line."""
    parts = []
    for key, where, container, name in (
        ("pdf_images", "placed within PDFs read page by page", "pdf", "PDF"),
        ("deck_images", "embedded in decks", "deck", "deck"),
    ):
        images = documents[key]
        per = ", ".join(
            f"{count} in {_n(n)}"
            for count, n in images[f"per_{container}"].items()
        )
        parts.append(
            f"{'images' if parts else 'Images'} {where} and read on their "
            "own: "
            f"{_n(images['placed'])} in {_n(images[f'{container}s'])} "
            f"{name}s ({_n(images['distinct'])} distinct; images per "
            f"{name}: {per or 'none'})"
        )
    return (
        "; ".join(parts)
        + f"; documents of their own (excerpts): {_n(documents['excerpts'])}"
    )


def _stage_sections(
    stages: list[Mapping[str, Any]], corpus: list[Mapping[str, Any]]
) -> list[_Section]:
    head = (
        "Stage",
        "Documents",
        "Pending",
        "Held",
        "Running",
        "Unknown",
        "Interrupted",
        "Cancelled",
        "Computed",
        "Reused",
        "Needs attention",
        "Failed",
    )
    counts = _table(
        head,
        [
            (row["name"], row["documents"], *(row[c] for c in STAGE_COLUMNS))
            for row in stages
        ],
        numbers=range(1, len(head)),
    )
    how = _table(
        ("Stage", "Reused, by reason", "Computed: what sent it to the engine",
         "Needs attention", "Failed"),
        [
            (
                row["name"],
                _listed(row["reused_by"]),
                _listed(row["forced"]),
                _listed(row["attention_labels"])
                + (
                    f"; {_listed(row['attention_by'])}"
                    if row["attention_by"]
                    else ""
                ),
                _listed(row["failure_labels"]),
            )
            for row in stages
        ],
    )  # fmt: skip
    calls = _table(
        ("Stage", "Engine calls", "Cache hits", "Cache share", "Call events",
         "Attempts timed", "Time", "Mean", "Failure rate", "Attention rate"),
        [
            (
                row["name"],
                row["engine_calls"],
                row["cached_calls"],
                _pct(row["cache_share"]),
                row["call_events"],
                row["timed"],
                _time_of(row["seconds"]),
                _time_of(row["mean_seconds"]),
                _pct(row["failure_rate"]),
                _pct(row["attention_rate"]),
            )
            for row in stages
        ],
        numbers=range(1, 10),
    )  # fmt: skip
    unread = sum(row["views_not_read"] for row in stages)
    blocks: list[Any] = [counts] if stages else ["No stage planned or seen."]
    if stages:
        blocks.append(
            "Computed: the engine answered at least one of the stage's "
            "calls, or it makes none. Reused: its view was current and "
            "stands, or the LLM cache answered every call it made. A "
            "completed stage with attention reasons counts under needs "
            "attention, however it came about."
        )
    sections = [_Section("Stages", blocks)]
    if stages:
        explained = (
            "What sent a computed stage to the engine is what the cache's "
            "events record of its calls: absent (the cache held no answer "
            "under the call's key), rejected (a caller rejected the answer "
            "it held), refresh (the role was refreshed), replay (a "
            "conversation's opening turn asked again for its forks; replay "
            "changed when it answered otherwise); no call for a stage that "
            "makes none, and no cache for calls made without the cache. "
            "Which component of an absent call's key changed is kept by the "
            "cache's entries, and shows only against a baseline run."
        )
        if unread:
            explained += (
                " Completed stages whose view could not be read: "
                f"{_n(unread)}."
            )
        sections.append(
            _Section("How each stage came about", [how, explained], 3)
        )
        sections.append(_Section("Calls and time per stage", [calls], 3))
    blocks: list[Any] = [
        _table(
            ("Stage", "State", "Needs attention", "Failed", "Time"),
            [
                (
                    stage["name"],
                    stage["state"],
                    ", ".join(stage["attention"]) or "none",
                    stage["failure"] or "no",
                    _time_of(stage["seconds"]),
                )
                for stage in corpus
            ],
        )
        if corpus
        else "No corpus stage in this run."
    ]
    if any(stage["attention"] for stage in corpus):
        blocks.append(
            "A corpus stage's attention reasons are listed by label alone, "
            "with no count: the clustering stage's clusters and pairs are "
            "counted in the Clusters section."
        )
    sections.append(_Section("Corpus stages", blocks, 3))
    return sections


def _anomalies_section(anomalies: Mapping[str, Any]) -> _Section:
    if "status" in anomalies:
        return _Section(
            "Anomalies", [f"{anomalies['status']}: {anomalies['why']}."]
        )
    blocks: list[Any] = [
        f"{_n(anomalies['alerts'])} alerts, of {_n(anomalies['findings'])} "
        "findings (a document or the run, a stage and a check): "
        f"{_n(anomalies['new'])} new and {_n(anomalies['carried'])} carried. "
        f"Checks that failed: {_n(anomalies['check_errors'])}; rechecks: "
        f"{_n(anomalies['rechecks'])}."
    ]
    if anomalies["by_check"]:
        blocks.append(
            _table(
                ("Check", "New", "Carried", "Alerts"),
                [
                    (check, row["new"], row["carried"], row["alerts"])
                    for check, row in anomalies["by_check"].items()
                ],
                numbers=(1, 2, 3),
            )
        )
        blocks.append(
            _table(
                ("Stage", "New", "Carried"),
                [
                    (stage, row["new"], row["carried"])
                    for stage, row in anomalies["by_stage"].items()
                ],
                numbers=(1, 2),
            )
        )
    return _Section("Anomalies", blocks)


def _content_sections(content: Mapping[str, Any]) -> list[_Section]:
    entities, claims = content["entities"], content["claims"]
    rejects, zero = content["rejects"], content["zero_claims"]
    critic, clusters = content["critic"], content["clusters"]
    sections = [
        _Section(
            "Content",
            [
                f"{_n(content['batches'])} batches read, from completed "
                f"extractions and GEDCOM adapters; {_n(content['chunks'])} "
                "chunks.",
                _retried_line(content["retried_chunks"]),
                _trailing_commas_line(content["trailing_commas"]),
                _machine_assisted_line(content["machine_assisted"]),
                _language_moved_line(content["excerpt_language_moved"]),
            ],
        ),
        _Section(
            "Entities by kind",
            [
                f"{_n(entities['total'])} entities, "
                f"{_n(entities['per_batch'])} a batch; "
                f"{_n(entities['not_extracted'])} not extracted (by kind: "
                f"{_listed(entities['not_extracted_by_kind'])}).",
                _table(
                    ("Kind", "Entities"),
                    entities["by_kind"].items(),
                    numbers=(1,),
                ),
            ],
            3,
        ),
        _Section(
            "Claims by property",
            [
                f"{_n(claims['total'])} claims, {_n(claims['per_batch'])} a "
                "batch. Name forms of no stated type (`name`) by source "
                f"kind: {_listed(claims['untyped_names_by_kind'])}. Claims "
                "of unknown value by property: "
                f"{_listed(claims['unknown_values_by_property'])}; by source "
                f"kind: {_listed(claims['unknown_values_by_kind'])}.",
                _table(
                    ("Property", "Claims"),
                    claims["by_property"].items(),
                    numbers=(1,),
                ),
            ],
            3,
        ),
        _Section(
            "Rejects",
            [
                [
                    f"Claims rejected by validation: "
                    f"{_n(rejects['rejected_claims'])}; objects the parser "
                    f"could not read: {_n(rejects['unread_objects'])}; in "
                    f"{_n(rejects['documents'])} of "
                    f"{_n(rejects['extractions'])} extractions",
                    f"Rate: {_pct(rejects['rate'])} of the claims given",
                    "Extractions that failed with every claim rejected or "
                    f"unread: {_n(rejects['failed_extractions'])}",
                    "Rejects by reason: "
                    f"{_listed(rejects['by_reason'])}"
                    + (
                        f" (extractions that count none: "
                        f"{_n(rejects['by_reason_absent'])})"
                        if rejects["by_reason_absent"]
                        else ""
                    ),
                    "Entity-manifest answers refused for naming an "
                    f"artifact kind: {_n(rejects['manifest_artifact_kind'])}"
                    + (
                        f" (extractions that count none: "
                        f"{_n(rejects['manifest_artifact_kind_absent'])})"
                        if rejects["manifest_artifact_kind_absent"]
                        else ""
                    ),
                    "Entity-manifest entities dropped for a kind only a "
                    "curator makes: "
                    f"{_listed(rejects['manifest_vital_kind_by_kind'])}"
                    + (
                        f" (extractions that count none: "
                        f"{_n(rejects['manifest_vital_kind_absent'])})"
                        if rejects["manifest_vital_kind_absent"]
                        else ""
                    ),
                    f"Fallback tiers taken: {_listed(content['fallbacks'])}",
                ]
            ],
            3,
        ),
        _Section(
            "Excerpts not in their source",
            _quote_blocks(content["quotes"]),
            3,
        ),
        _Section(
            "What sources say of the artifacts themselves",
            [
                f"Captions given, a container's words about an image it "
                f"places: {_n(content['container_claims']['captions'])}. "
                "Claims of what an artifact is, by property: "
                + _listed(
                    content["container_claims"]["document_subject_by_property"]
                )
                + "; by their subject: "
                + _subject_form_counts(
                    content["container_claims"]["document_subject_by_form"]
                )
                + "."
            ],
            3,
        ),
        _Section(
            "Mention records and judgement notes",
            _records_blocks(content["records"], content["notes"]),
            3,
        ),
        _Section(
            "Zero-claim documents",
            [
                f"{_n(zero['documents'])} of {_n(content['batches'])} batches "
                f"({_pct(zero['share'])}) hold no claim: "
                f"{_listed(zero['by_kind'])}. Batches with no entity: "
                f"{_n(content['zero_entities'])}."
            ],
            3,
        ),
        _Section(
            "Marriages and their weddings",
            [
                f"{_n(content['marriages']['total'])} marriages in "
                f"{_n(content['marriages']['extractions'])} extractions: "
                f"{_n(content['marriages']['dated_wedding'])} started by a "
                "dated wedding, "
                f"{_n(content['marriages']['undated_wedding'])} by an "
                "undated one, "
                f"{_n(content['marriages']['no_wedding'])} with no wedding."
            ],
            3,
        ),
        _Section(
            "Critic findings by axis and category",
            [
                f"{_n(critic['findings'])} findings from "
                f"{_n(critic['critiques'])} critiques "
                f"({_n(critic['per_critique'])} a critique), in "
                f"{_n(critic['documents'])} documents; "
                f"{_n(critic['invalid'])} failed their checks and are "
                f"kept as given.",
                _table(
                    ("Axis", "Findings"),
                    critic["by_axis"].items(),
                    numbers=(1,),
                ),
                _table(
                    ("Category", "Findings"),
                    critic["by_category"].items(),
                    numbers=(1,),
                ),
            ],
            3,
        ),
        *_place_links_sections(content["place_links"]),
        _Section("Clusters", _cluster_blocks(clusters), 3),
        *_write_sections(content),
        *_contradiction_sections(content),
        *_release_sections(content),
        _Section(
            "Not available",
            [
                [
                    f"{what}: {content[key]['status']}: {content[key]['why']}"
                    for what, key in (
                        (
                            "Container mentions and links derived in "
                            "extraction",
                            "place_links",
                        ),
                        ("Depicts claims left out", "depicts"),
                        ("The write", "write"),
                        (
                            "Place questions and links",
                            "place_hierarchy",
                        ),
                        ("Different-source contradictions", "contradictions"),
                        ("Releases by cause", "releases"),
                        ("Flags by tier and class", "flags"),
                    )
                    if content[key].get("status") == NOT_AVAILABLE
                ]
            ],
            3,
        ),
    ]
    return sections


def _admission_section(admission: Mapping[str, Any]) -> _Section:
    """The assignment admission (`_aggregate_admission`): its documents,
    mentions and claims by kind, and for all kinds."""
    rows = [*admission["by_kind"].items(), ("all", admission["all"])]
    return _Section(
        "Assignment admission",
        [
            "What the assignment path's own checks make of the planned "
            "documents' saved views, read as the models it reads them as: "
            "each mention as `review_mentions.observe_mentions` observes it, "
            "and each claim as claim review's source-location check "
            "(`claim_review.locate_support`) locates its source and then its "
            "circumstance source in the reading, or `no_reading` with none. "
            "An upper bound: registration, accepted assignments, identity "
            "review and claim review's other checks are not applied, and "
            "reviewed ingestion admits the saved products of text and media "
            "sources alone. A view not readable is missing, cannot be read, "
            "or is not of the models' current shape, as a view an older run "
            "made may not be. An excerpt is located only where the reading "
            "holds it exactly and once, so the claims not located are not "
            "those of Excerpts not in their source, which compares folded "
            "text.",
            _table(
                (
                    "Kind",
                    "Documents",
                    "Observed",
                    "No completed batch",
                    "Views not readable",
                    "Mentions not observable",
                ),
                [
                    (
                        kind,
                        row["documents"],
                        row[OBSERVED],
                        row[NO_BATCH],
                        row[UNREADABLE],
                        row[UNOBSERVABLE],
                    )
                    for kind, row in rows
                ],
                numbers=(1, 2, 3, 4, 5),
            ),
            _table(
                (
                    "Kind",
                    "Mentions",
                    "Anchored",
                    "Share",
                    "Not anchored, by limitation",
                ),
                [
                    (
                        kind,
                        row["mentions"],
                        row["mentions_by_outcome"].get(ANCHORED, 0),
                        _pct(row["anchored_share"]),
                        _listed(
                            {
                                name: count
                                for name, count in row[
                                    "mentions_by_outcome"
                                ].items()
                                if name != ANCHORED
                            }
                        ),
                    )
                    for kind, row in rows
                ],
                numbers=(1, 2, 3),
            ),
            _table(
                (
                    "Kind",
                    "Claims",
                    "Located",
                    "Share",
                    "Not located, by reason",
                    "Every local reference anchored",
                    "No local reference",
                    "Upper bound",
                ),
                [
                    (
                        kind,
                        row["claims"],
                        row["claims_by_outcome"].get(LOCATED, 0),
                        _pct(row["located_share"]),
                        _listed(
                            {
                                name: count
                                for name, count in row[
                                    "claims_by_outcome"
                                ].items()
                                if name != LOCATED
                            }
                        ),
                        row["claims_by_references"]["anchored"],
                        row["claims_by_references"]["no_local_reference"],
                        row["upper_bound"],
                    )
                    for kind, row in rows
                ],
                numbers=(1, 2, 3, 5, 6, 7),
            ),
            "A claim's local references are its subject, item value and "
            "item-valued qualifiers, the roles claim review assigns. A claim "
            "with none, whose roles are artifacts, vocabulary items or bare "
            "QIDs, is counted apart: claim review refuses a bare QID and "
            "checks an artifact's registration, neither of which is counted "
            "here. Upper bound: the claims located none of whose local "
            "references is unanchored, those with none among them.",
        ],
    )


# how the report names each reason the writer refuses a claim for
# (yizkr.pipeline.writer.REFUSAL_REASONS)
_REFUSAL_NAMES = {
    "retired_or_reference_property": "a retired or reference property",
    "vital_rule": "the rules of deaths and births on the person",
    "subject_rule": "the subject rules",
    "text": "a text the instance cannot hold",
    "side_rule": "an entity the side rule blocks",
    "self_reference": "an item value that is the subject's item",
}


def _refused_by_reason(write: Mapping[str, Any]) -> str:
    """The claims refused by reason, each reason counted in its order, as
    the write's line gives them; for a write that did not count them, those
    whose item value is their subject's item when it counted those, and
    otherwise nothing."""
    counts = write.get("claims_refused_by_reason")
    if not isinstance(counts, Mapping):
        if "claims_self_referencing" in write:
            return (
                f", {_n(write['claims_self_referencing'])} of them for an "
                "item value that is their subject's item"
            )
        return ""
    return ": " + ", ".join(
        f"{_n(counts[reason])} for {_REFUSAL_NAMES[reason]}"
        for reason in REFUSAL_REASONS
        if reason in counts
    )


def _write_sections(content: Mapping[str, Any]) -> list[_Section]:
    """The write stage's counts, when it ran."""
    write, depicts = content["write"], content["depicts"]
    if write.get("status") == NOT_AVAILABLE:
        return []
    if write.get("skipped"):
        lines = [
            "The instance held what this run's write key makes: no reset, "
            "and nothing written."
        ]
    else:
        lines = [
            f"{_n(write['documents_written'])} documents written: "
            f"{_n(write['statements_written'])} statements new, "
            f"{_n(write['statements_referenced'])} gained a reference, "
            f"{_n(write['claims_skipped'])} claims already there, "
            f"{_n(write['claims_refused'])} refused"
            + _refused_by_reason(write)
            + f"; {_n(write['items_minted'])} items minted, "
            f"{_n(write.get('notes_written', 0))} judgement notes written. "
            f"{_n(write['batches_refused'])} batches refused whole, "
            f"{_n(write['documents_failed'])} documents failed; the "
            "instance-contents key is "
            + ("recorded." if write["contents_recorded"] else "not recorded.")
        ]
    lines.append(
        f"Depicts claims left out, never written: {_n(depicts['left_out'])}."
    )
    sections = [_Section("Write", [lines], 3)]
    places = content["place_hierarchy"]
    if places.get("status") == NOT_AVAILABLE:
        return sections
    if places.get("skipped"):
        shown = [
            "The instance held what this run's key makes: no place was "
            "reconciled again."
        ]
    else:
        shown = [
            f"{_n(places['questions'])} place questions asked in "
            f"{_n(places['calls'])} calls, of which container a record "
            f"states each place means: {_n(places['answered'])} answered "
            f"with a place, {_n(places['uncertain'])} uncertain, "
            f"{_n(places['unanswered'])} unanswered; "
            f"{_n(places['links_left_out_unnamed'])} stated links left "
            "out, with no place to name.",
            f"Links written: {_n(places['links_written'])} new, "
            f"{_n(places['links_referenced'])} referenced on an equal "
            f"statement, {_n(places['already_present'])} already there; "
            f"{_n(places['links_unresolved'])} unresolved, their inner "
            "place unanswered.",
            f"Links a record states and no claim of its document gives: "
            f"{_n(places['record_only_links'])}, of them "
            f"{_n(places['record_only_links_written'])} written, with no "
            "time, each citing its container's evidence.",
            f"Rejected by the schema: {_n(places['rejected_by_schema'])} "
            "answers; refused: "
            f"{_n(places['refused_cycles'])} links that would close a "
            f"cycle (named in the local report), "
            f"{_n(places['refused_conflicts'])} conflicting answers. The "
            "instance-contents key is "
            + (
                "recorded." if places["contents_recorded"] else "not recorded."
            ),
        ]
    sections.append(_Section("Place hierarchy", [shown], 3))
    return sections


def _place_links_sections(links: Mapping[str, Any]) -> list[_Section]:
    """The container mentions and link claims extraction derived from the
    place records (`_aggregate_place_links`), when an extraction counts
    them; else none, and the Not available list says why."""
    if links.get("status") == NOT_AVAILABLE:
        return []
    absent = links["absent"]
    critique, admission = links["critique"], links["admission"]
    blocks: list[Any] = [
        [
            f"Extractions counted: {_n(links['extractions'])}, of which "
            f"{_n(links['documents_deriving'])} derived a claim; container "
            f"mentions added: {_n(links['mentions_added'])}; containment "
            f"claims derived: {_n(links['claims_derived'])}",
            "Links a place record states that a model claim already gave: "
            f"{_n(links['links_claimed'])}; that a claim derived for an "
            f"earlier link already gave: {_n(links['links_restated'])}; "
            f"left out: {_n(links['links_left_out'])}",
            "Extractions not counted: "
            f"{_n(absent['predating'])} whose coverage predates these "
            f"counts; {_n(absent['line_range'])} that fell back to line "
            "ranges (no records, so nothing derived); "
            f"{_n(absent['empty_container'])} of an empty container (no "
            "model call, no records)",
            "Extractions counted whose side output does not list the rows "
            "their coverage counts, so left out of the findings and "
            f"outcomes below: {_n(links['unlisted'])}",
            "Critic findings, in "
            f"{_n(critique['extractions'])} extractions with a critique: on "
            f"derived claims {_n(critique['derived_claims'])}; on added "
            f"mentions' containers {_n(critique['added_containers'])}",
            "As the assignment path's own checks take them, in "
            f"{_n(admission['extractions'])} extractions they observed: "
            "added mentions by observation outcome: "
            f"{_listed(admission['added_mentions_by_outcome'])}; derived "
            "claims by location outcome: "
            f"{_listed(admission['derived_claims_by_outcome'])}",
        ]
    ]
    for head, counts in (
        (("Reason left out", "Links"), links["left_out_by_reason"]),
        (
            ("Finding category, derived claims", "Findings"),
            critique["derived_claims_by_category"],
        ),
        (
            ("Finding category, added mentions' containers", "Findings"),
            critique["added_containers_by_category"],
        ),
    ):
        if counts:
            blocks.append(_table(head, counts.items(), numbers=(1,)))
    return [
        _Section(
            "Container mentions and links derived in extraction", blocks, 3
        )
    ]


def _quote_blocks(quotes: Mapping[str, Any]) -> list[Any]:
    blocks: list[Any] = [
        [
            "Claims whose excerpt was looked for in their transcription: "
            f"{_n(quotes['checked'])}, in "
            f"{_n(quotes['extractions'])} extractions; claims with no "
            f"excerpt: {_n(quotes['without_excerpt'])}",
            "Excerpts the transcription does not hold: "
            f"{_n(quotes['not_in_source'])} "
            f"({_pct(quotes['rate'])} of those checked), in "
            f"{_n(quotes['documents_with_miss'])} documents; the claims "
            "are kept",
            "Extractions whose coverage predates the count: "
            f"{_n(quotes['absent'])}",
        ]
    ]
    if quotes["not_in_source_by_property"]:
        blocks.append(
            _table(
                ("Property", "Excerpts not in source"),
                quotes["not_in_source_by_property"].items(),
                numbers=(1,),
            )
        )
    return blocks


def _contradiction_sections(content: Mapping[str, Any]) -> list[_Section]:
    """The different-source contradictions, when the site stage counted
    them."""
    counted = content["contradictions"]
    if counted.get("status") == NOT_AVAILABLE:
        return []
    return [
        _Section(
            "Different-source contradictions",
            [
                f"{_n(counted['different_source'])} different-source "
                "contradictions, as the site stage counted them on the "
                "written graph; by property: "
                f"{_listed(counted['by_property'])}."
            ],
            3,
        )
    ]


def _release_sections(content: Mapping[str, Any]) -> list[_Section]:
    """The possibly-living count and the releases by cause, when the site
    stage counted them."""
    counted = content["releases"]
    if counted.get("status") == NOT_AVAILABLE:
        return []
    return [
        _Section(
            "Releases by cause",
            [
                f"{_n(counted['people'])} people listed, as the site stage "
                "counted them on the written graph: "
                f"{_n(counted['possibly_living'])} possibly living, "
                f"{_n(counted['released'])} released. Released by cause "
                "(a person counts under each cause they have): "
                f"{_listed(counted['by_cause'])}; released by a union's "
                "end alone: "
                f"{_n(counted['ended_by_death_of_alone'])}.",
                "Unknown dates of death by the type of their source: "
                f"{_listed(counted['unknown_date_of_death_by_source'])}. "
                'Derived "died by" dates by the type of the document '
                f"each rests on: {_listed(counted['derived_by_source'])}.",
            ],
            3,
        )
    ]


def _records_blocks(
    records: Mapping[str, Any], notes: Mapping[str, Any]
) -> list[Any]:
    absent = records["absent"]
    blocks: list[Any] = [
        [
            f"Extractions counted: {_n(records['extractions'])}; mention "
            f"records given: {_n(records['given'])}; recordless mentions "
            "(no record given, or it was set aside): "
            f"{_n(records['recordless'])}",
            "Unsplit name forms in the records given: "
            f"{_n(records['unsplit_forms'])}",
            "Labels that were appellations, replaced with the name the "
            f"record gives: {_n(records['appellation_labels'])}; record "
            "name parts that are appellations: "
            f"{_n(records['appellation_parts'])}",
            f"Records set aside: {_n(records['set_aside_records'])}; "
            "reasons records were set aside: "
            f"{_n(records['set_aside_reasons'])} (a record can give "
            "several)",
            "Fields read so their record could stand (a name part "
            "dropped for an empty string, an entry read as its text, a "
            "place's name that is its label and one of its containers), "
            "setting nothing aside, so counted apart from the reasons "
            f"records were set aside: {_n(records['readings'])}",
            "Place containers checked: "
            f"{_n(records['containers_checked'])}; dropped alone, their "
            "records standing, so counted apart from records set aside: "
            f"{_n(records['containers_dropped'])}",
            f"Judgement notes: {_n(notes['total'])}; notes set aside: "
            f"{_n(notes['set_aside'])}",
            "Extractions not counted: "
            f"{_n(absent['predating'])} whose coverage predates these "
            f"counts; {_n(absent['line_range'])} that fell back to line "
            "ranges (all their mentions recordless)",
            "Extractions counted whose coverage gives no count of it, so "
            "left out of that count: records set aside "
            f"{_n(absent['set_aside_records'])}; unsplit name forms "
            f"{_n(absent['unsplit_forms'])}; appellation labels "
            f"{_n(absent['appellation_labels'])}; appellation parts "
            f"{_n(absent['appellation_parts'])}; place containers "
            f"{_n(absent['containers'])}",
        ]
    ]
    if records["by_status"]:
        blocks.append(
            _table(
                ("Record status", "Records"),
                records["by_status"].items(),
                numbers=(1,),
            )
        )
    if records["set_aside_by_reason"]:
        blocks.append(
            _table(
                ("Set-aside reason", "Reasons"),
                records["set_aside_by_reason"].items(),
                numbers=(1,),
            )
        )
    if records["readings_by_reason"]:
        blocks.append(
            _table(
                ("Reading (nothing set aside)", "Fields"),
                records["readings_by_reason"].items(),
                numbers=(1,),
            )
        )
    if records["containers_dropped_by_reason"]:
        blocks.append(
            _table(
                ("Container dropped reason", "Containers"),
                records["containers_dropped_by_reason"].items(),
                numbers=(1,),
            )
        )
    if notes["by_category"]:
        blocks.append(
            _table(
                ("Note category", "Notes"),
                notes["by_category"].items(),
                numbers=(1,),
            )
        )
    return blocks


def _cluster_blocks(clusters: Mapping[str, Any]) -> list[Any]:
    status = clusters["status"]
    if status == NOT_RUN and "counts" not in clusters:
        return [
            "Not run: the run has no clustering stage, or never reached it."
        ]
    blocks: list[Any] = [
        f"The clustering stage: {status}; its identity map: "
        f"{clusters.get('map', 'missing')}."
    ]
    if "counts" in clusters:
        blocks.append(
            _table(("", "Count"), clusters["counts"].items(), numbers=(1,))
        )
        if clusters["by_kind"]:
            blocks.append(
                _table(
                    ("Kind", "Mentions clustered"),
                    clusters["by_kind"].items(),
                    numbers=(1,),
                )
            )
    return blocks


def _calls_sections(calls: Mapping[str, Any]) -> list[_Section]:
    events = calls["engine_calls"]
    blocks: list[Any] = [
        f"{_n(calls['engine'])} calls reached the engine and the LLM cache "
        f"answered {_n(calls['cached'])} ({_pct(calls['cache_share'])})."
        if calls["cache_events"]
        else f"{_n(calls['engine'])} calls reached the engine, as the "
        "engine's call events count them: the run has no events of the LLM "
        "cache.",
    ]
    if calls["by_role"]:
        blocks.append(
            _table(
                (
                    "Role",
                    "Engine",
                    "Cached",
                    "Rejected",
                    "Replayed",
                    "Resumed",
                ),
                [
                    (
                        role,
                        counts["engine"],
                        counts["cached"],
                        counts["rejected"],
                        counts["replayed"],
                        counts["resumed"],
                    )
                    for role, counts in calls["by_role"].items()
                ],
                numbers=range(1, 6),
            )
        )
    blocks.append(
        [
            f"Hits by reason: {_listed(calls['hits_by_reason'])}",
            "Give-ups replayed from the cache by stage (no call made): "
            + _listed(calls["give_ups_replayed"]),
            f"Misses by reason: {_listed(calls['misses_by_reason'])}",
            f"Resumed: {_n(calls['resumes'])}; replayed: "
            f"{_n(calls['replays'])}, {_n(calls['replays_changed'])} of them "
            "answered otherwise",
            f"Rejected: {_n(calls['rejections'])}; adopted: "
            f"{_n(calls['adoptions'])}",
            f"Engine call events: {_n(events['count'])} "
            f"({_listed(events['by_role'])}); outcomes: "
            f"{_listed(events['outcomes'])}",
            f"Engine time: {_time_of(events['seconds'])}, mean "
            f"{_n(events['mean_seconds'])} s a call; calls that waited for "
            f"the subscription: {_n(events['waits'])}, "
            f"{_time_of(events['waited_seconds'])} in all; attempts refused: "
            f"{_n(events['refused'])}",
            f"Held: {_listed(events['holds'])}; errors: "
            f"{_listed(events['errors'])}",
            "Calls by the model the engine reported: "
            + _listed(events["models"], "not recorded"),
            "Stops at the output limit by stage: "
            + _limit_stops(calls["output_limit_stops"]),
        ]
    )
    return [
        _Section("Calls and the cache", blocks),
        _Section("Usage", _usage_blocks(calls["usage"]), 3),
    ]


def _limit_stops(stops: Mapping[str, Any]) -> str:
    """The output-limit stops, by stage, as the Calls section gives them."""
    if stops.get(RECORDED) is False:
        return "not recorded: the run's call events carry no stop reason"
    return (
        "; ".join(
            f"{stage}: {_n(counts['cut_off'])} cut off, "
            f"{_n(counts['gave_up'])} given up"
            for stage, counts in stops.items()
        )
        or "none"
    )


def _usage_blocks(usage: Mapping[str, Any]) -> list[Any]:
    if not usage[RECORDED]:
        return ["Usage: not recorded. The run's call events carry no usage."]
    head = (
        "Stage",
        "Role",
        "Calls",
        "Reported",
        "Input",
        "Output",
        "Cache creation",
        "Cache read",
    )
    total = usage["total"]
    return [
        "The tokens the calls that reached the engine reported they used, "
        "by the stage and role their call events name. The sums are of "
        "what was reported: a call that reported nothing (one cut off "
        "before its result) adds nothing to them.",
        _table(
            head,
            [
                (
                    row["stage"],
                    row["role"],
                    *(row[name] for name in ("calls", "reported")),
                    *(row[name] for name in USAGE_TOKENS),
                )
                for row in usage["by_stage"]
            ]
            + [
                (
                    "all",
                    "",
                    total["calls"],
                    total["reported"],
                    *(total[name] for name in USAGE_TOKENS),
                )
            ],
            numbers=range(2, len(head)),
        ),
    ]


def _control_section(control: Mapping[str, Any]) -> _Section:
    if "status" in control:
        return _Section(
            "Control requests", [f"{control['status']}: {control['why']}."]
        )
    return _Section(
        "Control requests",
        [
            [
                f"{_n(control['requests'])} requests: "
                f"{_listed(control['by_action'])}",
                f"By: {_listed(control['by_requester'])}",
                f"Pauses: {_listed(control['pauses'])}",
                f"Aborts: {_listed(control['aborts'])}",
            ]
        ],
    )


# -- report.md ----------------------------------------------------------------


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(aggregate: Mapping[str, Any]) -> str:
    """report.md: the aggregates alone, as Markdown."""
    out: list[str] = []
    for index, section in enumerate(_sections(aggregate, local=False)):
        out.append("#" * section.level + " " + section.title)
        out.append("")
        if index == 0:
            out.append(
                "Aggregates only: counts, rates and times, with no document, "
                "file, name, label, excerpt or quote. Made by `yizkr scratch "
                f"report` at {aggregate['generated_at']}; the per-document "
                "report (report.html, report.json) stays local."
            )
            out.append("")
        for block in section.blocks:
            if isinstance(block, _Table):
                out.append("| " + " | ".join(map(_md_cell, block.head)) + " |")
                out.append(
                    "|"
                    + "|".join(
                        "---:" if column in block.numbers else "---"
                        for column in range(len(block.head))
                    )
                    + "|"
                )
                out += [
                    "| " + " | ".join(map(_md_cell, row)) + " |"
                    for row in block.rows
                ]
            elif isinstance(block, list):
                out += [f"- {item}" for item in block]
            else:
                out.append(block)
            out.append("")
    return "\n".join(out).rstrip() + "\n"


# -- report.html --------------------------------------------------------------

_CSS = """
:root { color-scheme: light dark; --fg: #1d1d1f; --bg: #fbfbfa;
  --muted: #6b6b70; --line: #deded9; --warn: #8a5a00; --bad: #b3261e;
  --good: #1f6f43; --panel: #f1f1ee; }
@media (prefers-color-scheme: dark) { :root { --fg: #e8e8e6;
  --bg: #161617; --muted: #a0a0a6; --line: #333336; --warn: #e0a64a;
  --bad: #f2807a; --good: #6fcf97; --panel: #202022; } }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 1200px; padding: 16px; color: var(--fg);
  background: var(--bg); font: 15px/1.45 system-ui, sans-serif; }
h1 { font-size: 21px; margin: 0 0 8px; }
h2 { font-size: 17px; margin: 28px 0 8px; }
h3 { font-size: 15px; margin: 20px 0 6px; }
p { margin: 6px 0; }
.muted { color: var(--muted); }
.good { color: var(--good); } .warn { color: var(--warn); }
.bad { color: var(--bad); }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; margin: 6px 0;
  font-variant-numeric: tabular-nums; }
th, td { padding: 3px 8px; border-bottom: 1px solid var(--line);
  text-align: left; vertical-align: top; }
td.num, th.num { text-align: right; white-space: nowrap; }
code { font: 13px ui-monospace, monospace; }
ul { margin: 4px 0; padding-left: 20px; }
details { border: 1px solid var(--line); border-radius: 6px;
  margin: 6px 0; padding: 4px 10px; background: var(--panel); }
summary { cursor: pointer; }
nav a { margin-right: 12px; }
footer { margin-top: 28px; font-size: 13px; color: var(--muted); }
"""

# how a status is coloured in the drill-down
_STYLES = {
    DONE: "good",
    NEEDS_ATTENTION: "warn",
    HELD: "warn",
    INTERRUPTED: "warn",
    CANCELLED: "warn",
    FAILED: "bad",
}


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _inline(text: str) -> str:
    """Escaped text, with `code` marked up."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", _e(text))


def _html_table(table: _Table) -> str:
    def cell(tag: str, column: int, text: str) -> str:
        style = ' class="num"' if column in table.numbers else ""
        return f"<{tag}{style}>{text}</{tag}>"

    head = "".join(
        cell("th", column, _e(name)) for column, name in enumerate(table.head)
    )
    body = "".join(
        "<tr>"
        + "".join(
            cell("td", column, _inline(text))
            for column, text in enumerate(row)
        )
        + "</tr>"
        for row in table.rows
    )
    return (
        f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _html_block(block: Any) -> str:
    if isinstance(block, _Table):
        return _html_table(block)
    if isinstance(block, list):
        return (
            "<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in block) + "</ul>"
        )
    return f"<p>{_inline(block)}</p>"


def _anchor(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def render_html(report: Mapping[str, Any]) -> str:
    """report.html: the aggregates, as report.md shows them and with the
    documents per language, then what only the local report holds: each
    invocation and control request with its reason, and every document one
    by one, with its stages, calls, views, alerts, failures and
    set-asides."""
    sections = _sections(report["aggregate"], local=True)
    run = report["run"]
    parts = []
    for index, section in enumerate(sections):
        level = section.level
        parts.append(
            f'<h{level} id="{_anchor(section.title)}">{_e(section.title)}'
            f"</h{level}>"
        )
        if index == 0:
            parts.append(
                '<p class="warn">Local-only: this page holds the run\'s '
                "documents one by one, by file name, and reasons that can "
                "quote a document. Keep it on this machine; post report.md, "
                "the aggregates alone.</p>"
            )
            parts.append(
                "<nav>"
                + "".join(
                    f'<a href="#{_anchor(s.title)}">{_e(s.title)}</a>'
                    for s in sections[1:]
                    if s.level == 2
                )
                + '<a href="#invocations">Invocations</a>'
                '<a href="#each-document">Each document</a></nav>'
            )
        parts += [_html_block(block) for block in section.blocks]
    parts.append('<h2 id="invocations">Invocations</h2>')
    parts.append(
        _html_table(
            _table(
                ("Invocation", "Started", "Ended", "End", "Reason", "Time"),
                [
                    (
                        entry["invocation"],
                        entry["started_at"],
                        entry["ended_at"],
                        entry["end"],
                        entry["reason"],
                        _time_of(entry["seconds"]),
                    )
                    for entry in run["invocations"]
                ],
            )
        )
    )
    if report["control"]:
        parts.append("<h3>Control requests</h3>")
        parts.append(
            _html_table(
                _table(
                    ("At", "Action", "Scope", "By", "Reason"),
                    [
                        (
                            r["at"],
                            r["action"],
                            r["scope"],
                            r["by"],
                            r["reason"],
                        )
                        for r in report["control"]
                    ],
                )
            )
        )
    cycles = report.get("place_cycles") or []
    if cycles:
        parts.append(
            '<h2 id="place-cycles">Place links refused as cycles</h2>'
        )
        parts.append(
            _html_block(
                [
                    f"{cycle['place']} within {cycle['container']}, as "
                    f"{cycle['document']} states: refused, as it would "
                    "close a cycle"
                    for cycle in cycles
                ]
            )
        )
    parts += _html_documents(report)
    parts.append(
        "<footer>Made "
        f"{_e(report['generated_at'])} by <code>yizkr scratch report</code>, "
        "from the run directory alone. Local-only, as report.json is: it "
        "stays on this machine, under var/, and is never posted or sent to "
        "a cloud session.</footer>"
    )
    title = "Run report " + (run["run_id"] or "")
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, '
        'initial-scale=1">\n'
        '<meta name="robots" content="noindex, nofollow">\n'
        f"<title>{_e(title.strip())}</title>\n<style>{_CSS}</style>\n"
        "</head>\n<body>\n" + "\n".join(parts) + "\n</body>\n</html>\n"
    )


def _doc_anchor(sha1: str) -> str:
    return "doc-" + re.sub(r"[^0-9a-z]", "", sha1.lower())[:12]


def _doc_name(document: Mapping[str, Any]) -> str:
    files = document["files"]
    return f"{document['sha1'][:12]} {files[0] if files else '(no file)'}"


def _html_documents(report: Mapping[str, Any]) -> list[str]:
    documents = report["documents"]
    parts = ['<h2 id="each-document">Each document</h2>']
    # failed now, as the aggregates count it (_failed): a document that
    # failed in one invocation and was made in a later one is not
    lists = (
        ("Failed", lambda d: d["failed"]),
        ("Needs attention", lambda d: any(
            s["status"] == NEEDS_ATTENTION for s in d["stages"].values()
        )),
        ("With alerts", lambda d: d["alerts"]),
        ("With a view that could not be read", lambda d: d["unread"]),
    )  # fmt: skip
    for title, chosen in lists:
        found = [d for d in documents if chosen(d)]
        if not found:
            continue
        links = ", ".join(
            f'<a href="#{_doc_anchor(d["sha1"])}">{_e(_doc_name(d))}</a>'
            for d in found
        )
        parts.append(f"<p><strong>{_e(title)}</strong> ({len(found)}): "
                     f"{links}</p>")  # fmt: skip
    unread = report["failed_unread"]
    if unread:
        parts.append("<h3>Failed before their source could be read</h3>")
        parts.append(
            _html_block(
                [
                    f"{failure['file'] or '(no file)'} ({failure['kind']}): "
                    f"{failure['reason']}"
                    for failure in unread
                ]
            )
        )
    for document in documents:
        parts.append(_html_document(document))
    return parts


def _status_span(status: str) -> str:
    style = _STYLES.get(status, "muted")
    return f'<span class="{style}">{_e(status)}</span>'


def _place_links_line(links: Mapping[str, Any]) -> str:
    """A document's own counts of the place links its extraction derived
    (`_place_links`), as its drill-down gives them."""
    if "absent" in links:
        why = {
            "line_range": "it fell back to line ranges (no records, so "
            "nothing derived)",
            "empty_container": "it is an empty container's (no model call, "
            "no records)",
        }.get(links["absent"], "its coverage predates these counts")
        return f"Container mentions and links derived: not counted, as {why}"
    line = (
        f"Container mentions added: {links['mentions_added']}; containment "
        f"claims derived: {links['claims_derived']}; links a model claim "
        f"already gave: {links['links_claimed']}; restated by a claim "
        f"derived for an earlier link: {links['links_restated']}; left out: "
        f"{links['links_left_out']}, by reason: "
        f"{_listed(links['left_out_by_reason'])}"
    )
    if not links["listed"]:
        line += "; its side output does not list the rows its coverage counts"
    critique, admission = links["critique"], links["admission"]
    if critique is not None:
        line += (
            "; critic findings on derived claims: "
            f"{_listed(critique['derived_claims_by_category'])}; on added "
            "mentions' containers: "
            f"{_listed(critique['added_containers_by_category'])}"
        )
    if admission is not None:
        line += (
            "; added mentions by observation outcome: "
            f"{_listed(admission['added_mentions_by_outcome'])}; derived "
            "claims by location outcome: "
            f"{_listed(admission['derived_claims_by_outcome'])}"
        )
    return line


def _html_document(document: Mapping[str, Any]) -> str:
    stages = document["stages"]
    summary = (
        f"<code>{_e(document['sha1'][:12])}</code> "
        f"{_e(document['kind'] or '?')} "
        f"<strong>{_e(', '.join(document['files']) or '(no file)')}</strong> "
        + " ".join(
            f"{_e(stage)}: {_status_span(record['status'])}"
            for stage, record in stages.items()
        )
    )
    if document["canary"]:
        summary += ' <span class="muted">canary</span>'
    if not document["planned"]:
        summary += ' <span class="warn">not planned</span>'
    body = []
    body.append(
        _html_table(
            _table(
                ("Stage", "Status", "How", "What sent it to the engine",
                 "Engine", "Cached", "Call events", "Started", "Time",
                 "Reasons"),
                [
                    (
                        stage,
                        record["status"],
                        record["how"],
                        record["forced"],
                        record["engine"],
                        record["cached"],
                        record["calls"],
                        record["started"],
                        _time_of(record["seconds"]),
                        "; ".join(
                            [*record["attention"], record["reason"] or ""]
                        ).strip("; "),
                    )
                    for stage, record in stages.items()
                ],
                numbers=range(4, 8),
            )
        )
    )  # fmt: skip
    items = [f"SHA-1: {document['sha1']}"]
    if document["directory"]:
        items.append(f"Directory: {document['directory']}")
    transcription = document["transcription"]
    if transcription:
        items.append(
            f"Transcription: language {transcription['language']}, "
            f"{transcription['resolved'] or 'resolved ?'}; route "
            f"{transcription['route']}"
        )
        routing = transcription["slide_routing"]
        if routing["status"] == "recorded":
            items.extend(
                f"Slide {slide['position']}: {slide['route']} "
                f"({slide['reason']}); visual limitations: "
                + (", ".join(slide["limitations"]) or "none recorded")
                for slide in routing["slides"]
            )
        elif document["kind"] == "presentation":
            items.append(f"Slide layout routing: {routing['status']}")
    batch = document["batch"]
    if batch:
        items.append(
            f"Entities ({batch['stage']}): "
            f"{_listed(_by_count(batch['entities']))}; not extracted: "
            f"{batch['not_extracted']}"
        )
        items.append(f"Claims: {_listed(_by_count(batch['claims']))}")
        if batch.get("marriages") is not None:
            items.append(
                "Marriages by their weddings: "
                f"{_listed(_by_count(batch['marriages']))}"
            )
    coverage = document["coverage"]
    if coverage:
        retried = coverage.get("retried_chunks")
        items.append(
            f"Chunks: {coverage['chunks']} (asked again for a missing "
            "required field: "
            + ("not counted" if retried is None else str(retried))
            + "); rejected claims: "
            f"{coverage['rejected_claims']}; unread objects: "
            f"{coverage['unread_objects']}; fallback tiers: "
            f"{', '.join(coverage['fallback']) or 'none'}"
        )
        commas = coverage.get("trailing_commas")
        items.append(
            "Trailing commas read as JSON syntax: "
            + ("not counted" if commas is None else str(commas))
        )
        reading = coverage.get("machine_assisted")
        items.append(
            "Machine-assisted preparation: "
            + (
                "not counted (its coverage gives no count of it)"
                if reading is None
                else "unread"
                if not reading["read"]
                else "no statement"
                if not reading["statement"]
                else f"a statement covering {reading['covers']}"
                + (", pointed to by a curator" if reading["pointed"] else "")
                + f"; claims marked: {reading['marked']}, not placed: "
                f"{reading['straddling'] + reading['unlocated']}"
            )
            + (
                f"; markers given by chunks and dropped: {reading['dropped']}"
                if reading is not None and reading["dropped"]
                else ""
            )
        )
        moved = coverage.get("excerpt_language_moved")
        items.append(
            "Excerpt languages moved in from source: "
            + ("not counted" if moved is None else str(moved))
        )
        quotes = coverage.get("quotes")
        items.append(
            "Excerpts not in the transcription: "
            + (
                "not counted (its coverage gives no count of them)"
                if quotes is None
                else f"{quotes['not_in_source']} of "
                f"{quotes['checked']} checked, by property: "
                f"{_listed(_by_count(quotes['by_property']))}; claims "
                f"with no excerpt: {quotes['without_excerpt']}"
            )
        )
        records, notes = coverage.get("records"), coverage.get("notes")
        if records is None or notes is None:
            why = (
                "it fell back to line ranges (all its mentions recordless)"
                if _uncounted(coverage) == "line_range"
                else "its coverage predates these counts"
            )
            items.append(
                f"Mention records and judgement notes: not counted, as {why}"
            )
        else:
            items.append(
                f"Mention records given: {records['given']}, by status: "
                f"{_listed(_by_count(records['by_status']))}; unsplit name "
                f"forms: {_absent(records['unsplit_forms'])}; appellation "
                f"labels: {_absent(records['appellation_labels'])}; "
                "appellation parts: "
                f"{_absent(records['appellation_parts'])}; "
                "recordless: "
                f"{records['recordless']}; records set aside: "
                f"{_absent(records['set_aside_records'])}; reasons set "
                "aside: "
                f"{_listed(_by_count(records['set_aside_by_reason']))}; "
                "readings, nothing set aside: "
                f"{_listed(_by_count(records['readings_by_reason']))}; "
                "place containers checked: "
                f"{_absent(records['containers_checked'])}; dropped: "
                + (
                    "not counted"
                    if records["containers_dropped_by_reason"] is None
                    else _listed(
                        _by_count(records["containers_dropped_by_reason"])
                    )
                )
                + "; judgement notes: "
                f"{_listed(_by_count(notes['by_category']))}; notes set "
                f"aside: {notes['set_aside']}"
            )
    if document.get("place_links") is not None:
        items.append(_place_links_line(document["place_links"]))
    if document["critique"] is not None:
        critique = document["critique"]
        items.append(
            f"Critic findings: {critique['findings']}; invalid: "
            f"{critique['invalid']}; by axis: "
            f"{_listed(_by_count(critique['by_axis']))}; by category: "
            f"{_listed(_by_count(critique['by_category']))}"
        )
    items += [
        f"View not read ({stage}): {why}"
        for stage, why in document["unread"].items()
    ]
    items += [
        f"Failed ({failure['invocation'] or '?'}): {failure['reason']}"
        for failure in document["failures"]
    ]
    if document["unusable"] is not None:
        items.append(
            "Its extraction failed with every claim rejected or unread: "
            f"{document['unusable']}, as its reason says"
        )
    items += [
        f"Set aside ({record['stage'] or 'its directory'}): "
        f"{record['reason']}; kept as {record['kept']}"
        for record in document["set_aside"]
    ]
    body.append(_html_block(items))
    if document["alerts"]:
        body.append(
            _html_table(
                _table(
                    ("At", "Stage", "Check", "Status", "Value", "Limit",
                     "Items"),
                    [
                        (a["at"], a["stage"], a["check"], a["status"],
                         a["value"], a["limit"], _alert_items(a))
                        for a in document["alerts"]
                    ],
                )
            )
        )  # fmt: skip
    return (
        f'<details id="{_doc_anchor(document["sha1"])}"><summary>{summary}'
        f"</summary>{''.join(body)}</details>"
    )


def _alert_items(alert: Mapping[str, Any]) -> str | None:
    """A registration flag's items, ``"<artifact> against <others>"``, or
    None for an alert that names none."""
    if not alert.get("artifact"):
        return None
    others = ", ".join(alert.get("others") or [])
    return f"{alert['artifact']} against {others}" if others else None


def render_json(report: Mapping[str, Any]) -> str:
    """report.json: everything the report holds."""
    return json.dumps(report, indent=1, ensure_ascii=False, default=str) + "\n"


# -- writing ------------------------------------------------------------------


def write_report(
    path: Path | str, *, now: datetime | None = None
) -> dict[str, Path]:
    """Build the report of the run directory at `path`, and write
    report.json, report.html and report.md into its REPORT_DIR, each
    replaced whole, in a folder private to its owner (_private_folder).
    The files are written through the folder as it was opened and made
    private, never through its path again (_write_in), so a folder swapped
    for another, or for a link, once opened takes none of them.
    ReportError for a folder that cannot be made, opened or written.
    Returns each file's path by its name."""
    path = Path(path)
    report = build(path, now=now)
    texts = {
        JSON_FILE: render_json(report),
        HTML_FILE: render_html(report),
        MARKDOWN_FILE: render_markdown(report["aggregate"]),
    }
    folder = path / REPORT_DIR
    descriptor = _private_folder(folder)
    try:
        for name, text in texts.items():
            try:
                _write_in(descriptor, name, text)
            except OSError as exc:
                raise ReportError(
                    f"{folder / name} cannot be written: {exc}"
                ) from None
    finally:
        os.close(descriptor)
    return {name: folder / name for name in texts}


def _private_folder(folder: Path) -> int:
    """Make `folder` when it is not there, and make it private to its
    owner (mode 700) every time, a folder there already included: it is
    opened as a folder, never through a symbolic link, and its mode is
    set through what was opened. Returns the open folder, a descriptor
    the caller closes. ReportError for a symbolic link, anything else
    that is no folder, and a folder that cannot be made, opened or made
    private."""
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise ReportError(f"{folder} cannot be made: {exc}") from None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(folder, flags | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ReportError(
            f"{folder} is not a folder of its own ({type(exc).__name__})"
        ) from None
    try:
        os.fchmod(descriptor, 0o700)
    except OSError as exc:
        os.close(descriptor)
        raise ReportError(f"{folder} cannot be made private: {exc}") from None
    return descriptor


def _write_in(folder: int, name: str, text: str) -> None:
    """Replace the file `name` in the folder open as `folder` with `text`,
    whole: it is written under a fresh name beside it (file_writes.
    staging_path's), private to its owner (mode 600), and then moved into
    place, all through the folder's descriptor. A reader sees the old file
    or the new one, and a write cut short leaves the file as it was."""
    staging = staging_path(Path(name)).name
    descriptor = os.open(
        staging,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=folder,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(staging, dir_fd=folder)
        raise
