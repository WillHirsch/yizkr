#!/usr/bin/env python3
"""Run required writer/query checks on isolated, disposable fictional stacks.

No archive configuration or existing deployment is loaded. Only allowlisted
repository files enter the image; runtime containers have an internal network,
no published ports and project-specific volumes. Each group of required cases
runs on its own fresh stack, and every run tears down its own stacks, including
on failure or a first SIGINT or SIGTERM. With `--hand-off`, as CI runs it, a
signal instead reaps the run's CLIs and leaves the stacks to `down`. `down`
recovers resources after a hand-off or a hard kill, and with `--wait-for-lock`
waits for a running invocation to exit. `run` and `down` take every declared
group, or with `--group` only those named, as each of CI's lane jobs runs its
share; the other groups' stacks are torn down as cleanup only. `list` prints
the declared groups and cases and CI's lane jobs, and `list --json` the jobs
for CI's matrix. `verify` checks the evidence of every lane job of a CI run
together and writes the aggregate evidence. With `--measure`, `run` and `down`
take the opt-in measurement cases instead of the required ones, and `run`
writes the report each records.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parents[1]
PACKAGE = "tests.fictional_integration"


class LaneError(Exception):
    """The required lane could not establish its boundary checks."""


class Case(NamedTuple):
    """One required case and the group whose fresh stack runs it."""

    group: str
    module: str
    name: str

    @property
    def result(self) -> tuple[str, str]:
        """The JUnit class name and case name pytest reports."""
        return (f"{PACKAGE}.{self.module}", self.name)

    @property
    def selector(self) -> str:
        return f"{PACKAGE.replace('.', '/')}/{self.module}.py::{self.name}"


# Every required case, declared once with the group whose fresh stack runs
# it. Groups start in the order of their first case, so the longest group
# comes first and the shortest come last, and each runs its cases in the
# order listed. The pytest selectors, result checks, evidence, cleanup and
# the `list` command all derive from this tuple: a new case is one entry
# and a new group is a new name, which also joins a job of CI_JOBS below.
# A new case joins a group as its stack's ordering allows, and a case that
# resets or restarts its stack takes a group of its own; docs/TESTING.md
# gives the placement rule that keeps CI's lane jobs within their budget.
REQUIRED_CASES = (
    Case(
        "cohort",
        "test_cohort_additions",
        "test_protected_cohort_choices_claims_and_creation_recovery",
    ),
    # These compare snapshots of their whole stack, so the stored-shapes
    # cases, which leave unknown values, a curator's no value and terms in
    # the instance's own order on theirs, run on a stack of their own.
    Case(
        "assignments",
        "test_assignment_writes",
        "test_reviewed_writes_keep_exact_shared_support_and_assignment_roles",
    ),
    Case(
        "assignments",
        "test_assignment_writes",
        "test_partial_writes_recover_and_ambiguous_support_refuses",
    ),
    Case(
        "identity",
        "test_assignment_authority",
        "test_reviewed_assignments_are_atomic_recoverable_and_graph_preserving",
    ),
    Case(
        "identity",
        "test_identity_migration",
        "test_verified_migration_preserves_evidence_and_publishes_graph_origins",
    ),
    Case(
        "identity",
        "test_owner_override_provenance",
        "test_verified_owner_override_preserves_evidence_and_has_graph_provenance",
    ),
    Case(
        "identity",
        "test_assignment_writes",
        "test_competing_reviewed_plans_dispatch_one_historical_write",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_disagreement_report_pairs_what_different_artifacts_state",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_containment_edges_carry_their_rank_and_source",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_person_timeline_dates_events_and_periods",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_kinship_rows_follow_the_stated_steps_at_their_ranks",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_review_queues_list_what_needs_a_reviewer",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_reconcile_roster_reads_kinship_dates_and_appellations",
    ),
    Case(
        "identity",
        "test_production_queries",
        "test_the_gallery_and_the_map_name_media_and_connections",
    ),
    # A cohort-additions case. Like that module's other cases it runs
    # before any case that leaves untyped legacy items, and before the
    # write-query case writes a person of its people's name with no
    # indexed binding, so first in its group.
    Case(
        "write-query",
        "test_cohort_additions",
        "test_two_homonymous_creations_are_made_by_one_protected_operation",
    ),
    Case(
        "write-query",
        "test_container_sources",
        "test_common_sources_preserve_owners_placements_and_citations",
    ),
    Case(
        "write-query",
        "test_slide_attribution",
        "test_slide_readings_preserve_attribution_through_write_and_query",
    ),
    Case(
        "write-query",
        "test_run_provenance",
        "test_structured_run_records_roundtrip_without_rewriting",
    ),
    Case(
        "write-query",
        "test_write_query",
        "test_fictional_write_query_roundtrip",
    ),
    Case(
        "write-query",
        "test_write_recovery",
        "test_interrupted_writer_recovers_after_curator_term_changes",
    ),
    Case(
        "write-query",
        "test_write_recovery",
        "test_interrupted_source_registration_recovers_without_orphan",
    ),
    Case(
        "write-query",
        "test_write_recovery",
        "test_concurrent_creation_reserves_one_dispatch",
    ),
    Case(
        "write-query",
        "test_graph_projection",
        "test_recorded_graph_projection_replays_and_refuses_stale_capture",
    ),
    # Its first increment needs a stack with no entity but its registered
    # source, so it runs first in its group.
    Case(
        "clusters",
        "test_cluster_proposals",
        "test_cluster_choices_reach_review_application_and_graph_origins",
    ),
    # Its reviewed creations need cohort coverage of every item on its
    # stack, which the `identity` and `queries` stacks lack, so it joins
    # this stack after the case above, which runs first, and before the
    # media-upload cases.
    Case(
        "clusters",
        "test_place_containment_claims",
        "test_a_reviewed_containment_claim_is_applied_once_and_read_back",
    ),
    Case(
        "clusters",
        "test_media_uploads",
        "test_a_file_is_never_overwritten_and_bytes_are_stored_once",
    ),
    Case(
        "clusters",
        "test_media_uploads",
        "test_two_decks_placing_one_image_share_its_file_and_its_item",
    ),
    Case(
        "clusters",
        "test_media_uploads",
        "test_a_decks_long_file_name_takes_forms_mediawiki_takes",
    ),
    # Last on its stack: it leaves items with no hash, which flag any later
    # registration under their labels or of the bytes their files hold.
    Case(
        "clusters",
        "test_media_uploads",
        "test_bytes_two_files_hold_are_flagged_against_both_items",
    ),
    # On a stack apart from the assignment-write cases, which compare
    # snapshots of their whole stack.
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_unknown_values_are_written_once_apart_from_a_curators_no_value",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_quantities_and_a_century_are_kept_as_wikibase_counts_them",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_a_gedcom_export_without_a_language_is_kept_undetermined",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_text_sent_decomposed_is_kept_in_nfc_each_page_its_own_block",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_locators_are_kept_on_one_line_cleaned_up_and_within_the_limit",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_terms_are_kept_trimmed_cleaned_up_in_nfc_and_within_the_limit",
    ),
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_a_character_python_does_not_know_is_kept_in_the_instances_order",
    ),
    # Last of the module: it repeats every registration, run item and
    # batch write the cases above made.
    Case(
        "stored-shapes",
        "test_stored_shapes",
        "test_a_repeated_write_through_a_fresh_client_sends_no_edit",
    ),
    # Cohort-additions cases, which like that module's other cases run
    # before any case on their stack that leaves untyped legacy items; the
    # stack is theirs alone.
    Case(
        "saved-image",
        "test_cohort_additions",
        "test_saved_image_reading_reaches_reviewed_claim_application",
    ),
    Case(
        "saved-image",
        "test_cohort_additions",
        "test_reviewed_kinds_reach_a_created_entity_and_its_later_source",
    ),
    # It asserts over its whole stack, so it runs first in the `queries`
    # group, before any other case writes to that group's stack.
    Case(
        "queries",
        "test_production_queries",
        "test_every_production_query_runs_and_no_statement_is_unreferenced",
    ),
    # The static site and the privacy check read the whole stack, so these
    # assert about their own fixture's entries alone, and follow the case
    # above.
    Case(
        "queries",
        "test_static_site",
        "test_a_person_page_shows_every_attributed_value_and_picks_none",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_the_roster_and_badges_agree_with_the_privacy_check",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_the_timeline_dates_each_assertion_with_its_range_and_source",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_a_person_page_shows_each_death_as_its_source_states_it",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_an_artifact_page_lists_what_it_asserts_and_where",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_an_artifact_page_shows_what_sources_say_of_it",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_the_places_page_labels_each_container_by_its_source",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_the_gallery_and_the_disagreement_report_show_the_fixture",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_a_person_page_shows_each_values_sources_runs_and_rank",
    ),
    Case(
        "queries",
        "test_static_site",
        "test_the_queue_pages_list_the_fixtures_entries",
    ),
)
# Group names become Compose project suffixes and evidence folder names, and
# CI lane job names part of their evidence artifacts' names.
GROUP_NAME = re.compile(r"[a-z][a-z0-9-]*")
# At most this many group stacks exist at once unless --stacks says
# otherwise, as in a run of every group on one host. Of the limits measured
# for such a run on a four-CPU GitHub runner, four gave the shortest lane,
# although cases on the whole run slower than with two at once.
DEFAULT_STACKS = 4


def case_groups(cases) -> dict[str, tuple[Case, ...]]:
    """The declared groups, in the order of each group's first case."""
    grouped: dict[str, list[Case]] = {}
    for case in cases:
        grouped.setdefault(case.group, []).append(case)
    return {name: tuple(members) for name, members in grouped.items()}


GROUPS = case_groups(REQUIRED_CASES)


class LaneJob(NamedTuple):
    """One of CI's lane jobs: the groups it runs, each on a fresh stack of
    its own, at most `stacks` at once."""

    name: str
    groups: tuple[str, ...]
    stacks: int


# CI's lane jobs, each on a runner of its own, declared once: `list --json`
# gives them to the workflow's matrix, and `verify` checks their evidence
# against them. Every declared group is in exactly one job. One job runs
# more groups than its stack limit at a limit of two or more, so that CI
# also runs concurrent stacks and a group that waits for a removed stack,
# as a run of every group on one host does. docs/TESTING.md gives each
# job's time budget and where a new group goes.
CI_JOBS = (
    LaneJob("cohort", ("cohort",), 1),
    LaneJob("assignments", ("assignments",), 1),
    LaneJob("clusters", ("clusters",), 1),
    LaneJob("write-query", ("write-query",), 1),
    LaneJob("identity", ("identity",), 1),
    LaneJob("small-groups", ("stored-shapes", "saved-image", "queries"), 2),
)

# Opt-in measurements, never required and never run by CI: `run --measure`
# runs these cases instead of the required ones, each group on a fresh
# stack of its own, and `down --measure` recovers them with their evidence.
# Either mode's `run` and `down` also tear down the other mode's stacks. A
# measurement case records its report as a JUnit property, which the run
# writes to <state>/<property>.json (docs/TESTING.md, "Assignment path
# cost").
MEASUREMENT_CASES = (
    Case(
        "assignment-cost",
        "test_assignment_cost",
        "test_assignment_path_cost_on_a_fresh_stack",
    ),
    # The same cohort with each mention's identity applied by a call of its
    # own and with each register's by one call, each on a fresh stack.
    Case(
        "identity-cost-per-mention",
        "test_assignment_cost",
        "test_identity_cost_with_a_call_per_mention",
    ),
    Case(
        "identity-cost-batched",
        "test_assignment_cost",
        "test_identity_cost_with_a_call_per_register",
    ),
)


def check_declaration(cases) -> None:
    """Refuse a declaration the launcher cannot run exactly as stated."""
    if not cases:
        raise LaneError("no required integration cases are declared")
    results = [case.result for case in cases]
    if len(set(results)) != len(results):
        raise LaneError("a required integration case is declared twice")
    for case in cases:
        if not GROUP_NAME.fullmatch(case.group):
            raise LaneError(
                f"invalid required integration group name: {case.group!r}"
            )


def check_partition(jobs, cases) -> None:
    """Refuse CI lane jobs that do not run every declared group exactly
    once, each job under a name of its own with at least one stack, or
    that leave no job with groups waiting for a stack."""
    declared = case_groups(cases)
    names = [job.name for job in jobs]
    if len(set(names)) != len(names):
        raise LaneError("a CI lane job name is declared twice")
    placed = []
    for job in jobs:
        if not GROUP_NAME.fullmatch(job.name):
            raise LaneError(f"invalid CI lane job name: {job.name!r}")
        if not isinstance(job.stacks, int) or job.stacks < 1:
            raise LaneError(f"CI lane job {job.name} needs at least one stack")
        if not job.groups:
            raise LaneError(f"CI lane job {job.name} runs no group")
        placed.extend(job.groups)
    unknown = [name for name in placed if name not in declared]
    if unknown:
        raise LaneError(f"CI lane jobs name undeclared groups: {unknown}")
    twice = sorted({name for name in placed if placed.count(name) > 1})
    if twice:
        raise LaneError(f"CI lane jobs name groups twice: {twice}")
    missing = [name for name in declared if name not in placed]
    if missing:
        raise LaneError(f"no CI lane job runs the groups {missing}")
    if not any(len(job.groups) > job.stacks >= 2 for job in jobs):
        raise LaneError(
            "no CI lane job runs more groups than its stack limit at a "
            "limit of two or more"
        )


def partition_json(jobs) -> str:
    """CI's lane jobs on one line, as the workflow's matrix takes them."""
    return json.dumps(
        {
            "include": [
                {
                    "name": job.name,
                    "groups": " ".join(job.groups),
                    "stacks": job.stacks,
                }
                for job in jobs
            ]
        },
        separators=(",", ":"),
    )


def selected_groups(names, declared) -> list[str]:
    """The groups `names` gives, in declaration order; every declared group
    when it is None. Refuse no name, an unknown name or one given twice."""
    if names is None:
        return list(declared)
    if not names:
        raise LaneError("no group is selected")
    unknown = [name for name in names if name not in declared]
    if unknown:
        raise LaneError(f"no group is declared as {unknown}")
    if len(set(names)) != len(names):
        raise LaneError("a group is selected twice")
    return [name for name in declared if name in names]


# The timing report lists this many of the slowest completed cases.
SLOWEST = 10
SOURCES = (
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "src",
    "tests/__init__.py",
    "tests/fixtures",
    "tests/fictional_integration",
)
CONTROLS = (
    "scripts/fictional_integration.py",
    "deploy/fictional-integration/compose.yml",
    "deploy/fictional-integration/Dockerfile",
    "deploy/fictional-integration/mutation-guard-probe.php",
    "deploy/config/Uploads.php",
    "deploy/config/MutationGuard.php",
    "deploy/config/mutation-guard",
)

# Run once in an ephemeral test-image container. This exercises production
# admission against the image's actual Git state, including a tracked edit.
CODE_ADMISSION_PROBE = """
import json
from pathlib import Path
import yizkr
from yizkr.core.instance import require_clean_code

before = require_clean_code()
source = Path(yizkr.__file__)
original = source.read_bytes()
try:
    source.write_bytes(original + b'\\n# fictional executable change probe\\n')
    try:
        require_clean_code()
    except ValueError as error:
        if 'verified clean software' not in str(error):
            raise
    else:
        raise RuntimeError('retained admission accepted an executable edit')
finally:
    source.write_bytes(original)
after = require_clean_code()
if after != before:
    raise RuntimeError('source snapshot changed during admission probe')
print(json.dumps({
    'runtime_snapshot_kind': 'fictional-source-snapshot',
    'runtime_snapshot_commit': before['commit'],
    'dirty_code_refused': True,
}))
"""


def kill_process(process) -> None:
    """Reap a CLI and its plugin subprocesses before removing its resources."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=10)


def run(
    args,
    *,
    env=None,
    capture=False,
    check=True,
    cwd=REPO,
    timeout=None,
    echo=False,
):
    """Run a command in a session of its own, reaped on any exception. With
    `echo`, print its output and error output as they come and return them
    as its output too."""
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        text=True,
        errors="replace" if echo else None,
        stdout=subprocess.PIPE if capture or echo else None,
        stderr=subprocess.STDOUT if echo else None,
        start_new_session=True,
    )
    try:
        if echo:
            lines = []
            for line in process.stdout:
                print(line, end="", flush=True)
                lines.append(line)
            process.wait(timeout=timeout)
            output = "".join(lines)
        else:
            output, _ = process.communicate(timeout=timeout)
    except BaseException:
        kill_process(process)
        raise
    if check and process.returncode:
        raise subprocess.CalledProcessError(
            process.returncode, args, output=output
        )
    return subprocess.CompletedProcess(args, process.returncode, output)


def docker_environment(image: str) -> dict[str, str]:
    """Keep transport/registry trust, never Compose or archive selectors."""
    allowed = {
        "PATH",
        "HOME",
        "DOCKER_CONFIG",
        "XDG_RUNTIME_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
    }
    return {
        **{key: value for key, value in os.environ.items() if key in allowed},
        "YIZKR_FICTIONAL_IMAGE": image,
    }


def selected_files(repo: Path) -> list[Path]:
    """Use Git's allowlist, including new source files while developing."""
    names = run(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            *SOURCES,
            *CONTROLS,
        ],
        cwd=repo,
        capture=True,
    ).stdout.split("\0")
    paths = sorted({Path(name) for name in names if name})
    for relative in paths:
        path = repo / relative
        if not path.is_file() or path.resolve() != path.absolute():
            raise LaneError(
                f"source must be a regular, non-symlink file: {relative}"
            )
    return paths


def stage_context(repo: Path, destination: Path) -> str:
    digest = hashlib.sha256()
    for relative in selected_files(repo):
        content = (repo / relative).read_bytes()
        digest.update(str(relative).encode() + b"\0" + content + b"\0")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    shutil.copyfile(
        destination / "deploy/config/Uploads.php",
        destination / "deploy/fictional-integration/Uploads.php",
    )
    return digest.hexdigest()


def runtime_code_evidence(output: str) -> dict:
    """Validate fixture-image evidence without relabeling the host revision."""
    try:
        value = json.loads(output)
    except ValueError as exc:
        raise LaneError(
            "runtime code admission probe returned invalid JSON"
        ) from exc
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "runtime_snapshot_kind",
            "runtime_snapshot_commit",
            "dirty_code_refused",
        }
        or value["runtime_snapshot_kind"] != "fictional-source-snapshot"
        or not isinstance(value["runtime_snapshot_commit"], str)
        or not re.fullmatch(
            r"[a-f0-9]{40}|[a-f0-9]{64}", value["runtime_snapshot_commit"]
        )
        or value["dirty_code_refused"] is not True
    ):
        raise LaneError(
            "runtime code admission probe did not establish evidence"
        )
    return value


# BuildKit's plain progress names each base image by the digest its tag
# resolved to: "#5 [stage-0 1/8] FROM name:tag@sha256:<hex>".
BASE_IMAGE = re.compile(
    r"^#\d+ \[[^\]\n]*\] FROM ([^\s@]+)@(sha256:[0-9a-f]{64})\b",
    re.MULTILINE,
)


def base_images(output: str) -> dict[str, str]:
    """Each base image a build's plain progress names, with its digest;
    none when it names none, or names one image by two digests."""
    found: dict[str, str] = {}
    for reference, digest in BASE_IMAGE.findall(output):
        if found.setdefault(reference, digest) != digest:
            return {}
    return found


def case_seconds(case: ET.Element) -> float | None:
    """pytest's recorded time: setup, call and teardown of one case."""
    try:
        return round(float(case.get("time")), 3)
    except (TypeError, ValueError):
        return None


def verify_results(path: Path, required=None) -> dict:
    """A zero pytest exit alone does not prove the intended checks ran."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise LaneError(
            f"missing or invalid integration results: {exc}"
        ) from exc
    cases = root.findall(".//testcase")
    if any(
        case.find(tag) is not None
        for case in cases
        for tag in ("skipped", "failure", "error")
    ):
        raise LaneError("required integration checks failed or skipped")
    observed = [(case.get("classname"), case.get("name")) for case in cases]
    required = REQUIRED_CASES if required is None else required
    for case in required:
        if observed.count(case.result) != 1:
            raise LaneError(
                f"required integration case {case.name} "
                "did not run exactly once"
            )
    if len(observed) != len(required):
        raise LaneError("unexpected integration case ran")
    return {
        "passed": len(cases),
        "skipped": 0,
        "cases": [
            {"module": module, "name": name, "seconds": case_seconds(case)}
            for (module, name), case in zip(observed, cases, strict=True)
        ],
    }


# How often a wait for the lane's lock tries it again.
LOCK_RETRY_SECONDS = 0.2


@contextmanager
def locked(state: Path, wait: float = 0):
    """Hold the lane's lock. While another invocation holds it, wait up to
    `wait` seconds for that one to exit, then refuse; the lock is never
    taken from a live holder."""
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lane.lock").open("a+") as lock:
        deadline = time.monotonic() + wait
        waiting = False
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if not wait:
                    raise LaneError(
                        "this checkout's fictional lane is already running"
                    ) from exc
                if time.monotonic() >= deadline:
                    raise LaneError(
                        "this checkout's fictional lane was still running "
                        f"after {wait:g} s and nothing was removed; once "
                        "that invocation exits, run make integration-down "
                        "with the same state again"
                    ) from exc
            if not waiting:
                waiting = True
                print(
                    f"Waiting up to {wait:g} s for the running invocation "
                    "of this lane to exit",
                    flush=True,
                )
            time.sleep(LOCK_RETRY_SECONDS)
        yield


# The signals that stop an invocation.
SIGNALS = (signal.SIGINT, signal.SIGTERM)


class Stopped(KeyboardInterrupt):
    """SIGINT or SIGTERM stopped the invocation."""


class Signals:
    """Turn the first SIGINT or SIGTERM into Stopped and ignore the rest.

    Raising interrupts whatever the launcher waits for, a CLI included,
    which run() then reaps. Both signals are ignored from then on, so a
    repeated one cannot cut short the cleanup the first one starts. A
    SIGINT ignored when the invocation started, as a non-interactive
    shell's background job has it, stays ignored.
    """

    def __init__(self):
        self.received = None
        self.previous = {}

    def __enter__(self):
        self.previous = {sig: signal.getsignal(sig) for sig in SIGNALS}
        signal.signal(signal.SIGTERM, self.stop)
        if self.previous[signal.SIGINT] != signal.SIG_IGN:
            signal.signal(signal.SIGINT, self.stop)
        return self

    def __exit__(self, *exc_info):
        for sig, handler in self.previous.items():
            if handler is not None:
                signal.signal(sig, handler)

    def stop(self, signum, frame):
        self.ignore()
        self.received = signal.Signals(signum).name
        raise Stopped(f"received {self.received}")

    @staticmethod
    def ignore():
        for sig in SIGNALS:
            signal.signal(sig, signal.SIG_IGN)


def remaining_resources(docker, env, project: str) -> dict[str, int]:
    """Check every project resource, including one-off test volumes."""
    return {
        kind: len(
            run(
                [
                    *docker,
                    kind,
                    "ls",
                    "--quiet",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                    *(["--all"] if kind == "container" else []),
                ],
                env=env,
                capture=True,
                timeout=30,
            ).stdout.split()
        )
        for kind in ("container", "volume", "network")
    }


def combine_results(paths: list[Path], destination: Path, cases) -> dict:
    """Retain pytest's suites and require the complete, exact case union."""
    combined = ET.Element("testsuites")
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            raise LaneError(
                f"missing or invalid integration results: {exc}"
            ) from exc
        combined.extend([root] if root.tag == "testsuite" else list(root))
    ET.ElementTree(combined).write(destination, encoding="unicode")
    return verify_results(destination, cases)


class Group:
    def __init__(self, name, cases, project, state, compose):
        self.name, self.cases, self.project = name, cases, project
        self.state, self.compose = state, compose
        self.process = None
        self.started = None
        self.checks_started = None
        self.cleaned = False
        self.evidence = {
            "project": project,
            "status": "failed",
            "teardown": "pending",
        }


def start_stack(group: Group, env: dict) -> None:
    """Start a group's fresh stack and probe its server mutation guard."""
    group.cleaned = False
    group.started = time.monotonic()
    group.evidence["teardown"] = "pending"
    run(
        [
            *group.compose,
            "up",
            "--detach",
            "--wait",
            "--wait-timeout",
            "600",
        ],
        env=env,
    )
    probe = run(
        [
            *group.compose,
            "exec",
            "-T",
            "wikibase",
            "php",
            "/yizkr-fictional-mutation-guard-probe.php",
        ],
        env=env,
        capture=True,
        timeout=90,
    )
    guard_evidence = json.loads(probe.stdout)
    if guard_evidence != {
        "protocol": "yizkr-mutation-guard-v1",
        "request_drain": True,
        "shutdown_drain": True,
        "restart": True,
        "stale_capability": True,
        "invalid_state": True,
        "database_drain": True,
    }:
        raise LaneError("mutation guard subprocess probe failed")
    group.evidence["mutation_guard_probe"] = guard_evidence
    group.evidence["stack_seconds"] = round(
        time.monotonic() - group.started, 3
    )


def start_checks(group: Group, env: dict) -> None:
    selectors = [case.selector for case in group.cases]
    group.checks_started = time.monotonic()
    with (group.state / "tests.log").open("w") as log:
        group.process = subprocess.Popen(
            [
                *group.compose,
                "run",
                "--name",
                f"{group.project}-checks",
                "--no-deps",
                "tests",
                "python",
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "-m",
                "live",
                "-v",
                "-x",
                "--durations=20",
                "--junitxml=/state/results.xml",
                *selectors,
            ],
            cwd=REPO,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )


def copy_results(group: Group, docker, env, *, check=True):
    return run(
        [
            *docker,
            "cp",
            f"{group.project}-checks:/state/results.xml",
            str(group.state / "results.xml"),
        ],
        env=env,
        check=check,
        timeout=30,
    )


def finished_checks(groups: list[Group], docker, env) -> list[Group]:
    """Verify each group whose checks have exited; the first failure raises."""
    finished = []
    for group in groups:
        code = group.process.poll()
        if code is None:
            continue
        group.process.wait(timeout=10)
        group.evidence["pytest_exit_code"] = code
        group.evidence["checks_seconds"] = round(
            time.monotonic() - group.checks_started, 3
        )
        print(f"Fictional integration group: {group.name}", flush=True)
        print((group.state / "tests.log").read_text(), end="", flush=True)
        if code:
            raise LaneError(
                f"required integration pytest ({group.name}) exited {code}"
            )
        copy_results(group, docker, env)
        group.evidence["checks"] = verify_results(
            group.state / "results.xml", group.cases
        )
        ids = run(
            [*group.compose, "ps", "--all", "--quiet"],
            env=env,
            capture=True,
            timeout=30,
        ).stdout.split()
        group.evidence["images"] = run(
            [
                *docker,
                "inspect",
                "--format",
                "{{.Config.Image}} {{.Image}}",
                *ids,
            ],
            env=env,
            capture=True,
            timeout=30,
        ).stdout.splitlines()
        group.evidence["status"] = "passed"
        finished.append(group)
    return finished


def run_groups(
    groups: list[Group], stacks: int, docker, env, record=None
) -> None:
    """Run each group on its own fresh stack, at most `stacks` at once.

    Groups start in declaration order. A waiting group starts only after a
    finished group's stack is removed, so no more than `stacks` stacks exist
    at a time. The running groups are checked again before every start, so
    a failure that has happened, even during another group's start or
    teardown, stops the lane before another group starts. A signal raises
    wherever the loop waits, so no waiting group starts after it either.
    """
    if stacks < 1:
        raise LaneError("the lane needs at least one stack at a time")
    pending, running = list(groups), []
    while pending or running:
        finished = finished_checks(running, docker, env)
        for group in finished:
            running.remove(group)
            cleanup_groups([group], docker, env, record=record)
            if group.evidence["teardown"] != "passed":
                raise LaneError("teardown failed; run make integration-down")
        if finished:
            continue
        if pending and len(running) < stacks:
            group = pending.pop(0)
            start_stack(group, env)
            start_checks(group, env)
            running.append(group)
        else:
            time.sleep(0.1)


def cleanup_groups(
    groups: list[Group], docker, env, *, diagnostics=True, record=None
) -> None:
    """Reap each group's CLI, then remove its stack and count what remains
    of its project. `record` is given each lengthy step before it starts,
    and None once the last has finished."""
    progress = record or (lambda step: None)
    pending = [group for group in groups if not group.cleaned]
    for group in pending:
        for key in ("cleanup_error", "process_cleanup_error"):
            group.evidence.pop(key, None)
    # Reap every CLI before any final down: a live Compose plugin could
    # otherwise create a container after its project's teardown.
    for group in pending:
        process = group.process
        if process is None:
            continue
        try:
            live = process.poll() is None
            if live:
                progress(f"stopping the checks of {group.name}")
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                # Terminating the CLI alone leaves its container alive.
                run(
                    [
                        *docker,
                        "stop",
                        "--time",
                        "10",
                        f"{group.project}-checks",
                    ],
                    env=env,
                    check=False,
                    timeout=30,
                )
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                kill_process(process)
            if live:
                # The first stop can race an in-flight container creation.
                run(
                    [
                        *docker,
                        "stop",
                        "--time",
                        "10",
                        f"{group.project}-checks",
                    ],
                    env=env,
                    check=False,
                    timeout=30,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            group.evidence["process_cleanup_error"] = str(exc)
            try:
                kill_process(process)
            except (OSError, subprocess.SubprocessError) as reap_error:
                group.evidence["process_cleanup_error"] += f"; {reap_error}"
    for group in pending:
        progress(f"removing the stack of {group.name}")
        teardown_started = time.monotonic()
        if diagnostics and group.cases:
            try:
                if (
                    group.process is not None
                    and not (group.state / "results.xml").exists()
                ):
                    copy_results(group, docker, env, check=False)
                # A log already captured stays: recovery after the run's
                # own teardown finds no services and would empty it.
                log = group.state / "services.log"
                if not log.exists():
                    log.write_text(
                        run(
                            [
                                *group.compose,
                                "logs",
                                "--no-color",
                                "--tail",
                                "200",
                            ],
                            env=env,
                            capture=True,
                            timeout=30,
                        ).stdout
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                group.evidence["diagnostics_error"] = str(exc)
        try:
            cleanup = run(
                [
                    *group.compose,
                    "--profile",
                    "test",
                    "down",
                    "--volumes",
                    "--remove-orphans",
                    "--timeout",
                    "10",
                ],
                env=env,
                check=False,
                timeout=90,
            )
            if cleanup.returncode:
                group.evidence["cleanup_error"] = (
                    f"compose down exited {cleanup.returncode}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            group.evidence["cleanup_error"] = str(exc)
        try:
            remaining = remaining_resources(docker, env, group.project)
        except (OSError, subprocess.SubprocessError) as exc:
            remaining = {"unknown": 1}
            group.evidence["cleanup_error"] = str(exc)
        group.evidence["remaining_resources"] = remaining
        clean = not any(remaining.values()) and not any(
            key in group.evidence
            for key in ("cleanup_error", "process_cleanup_error")
        )
        group.evidence["teardown"] = "passed" if clean else "failed"
        if not clean:
            group.evidence["status"] = "failed"
        if group.started is not None:
            now = time.monotonic()
            group.evidence["teardown_seconds"] = round(
                now - teardown_started, 3
            )
            group.evidence["elapsed_seconds"] = round(now - group.started, 3)
        group.cleaned = True
    progress(None)


def write_evidence(path: Path, evidence: dict) -> None:
    path.write_text(json.dumps(evidence, indent=2) + "\n")


def seconds_text(value) -> str:
    """Whole seconds, or "-" for a duration not recorded as a number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "-"
    return f"{value:.0f}"


# A group's phases, as its evidence records them.
PHASES = (
    "stack_seconds",
    "checks_seconds",
    "teardown_seconds",
    "elapsed_seconds",
)


def phase_cells(group: dict) -> str:
    return " | ".join(seconds_text(group.get(key)) for key in PHASES)


def slowest_rows(cases: list[tuple[str, dict]]) -> list[str]:
    """The slowest completed cases, each after its labels' cells."""
    ordered = sorted(cases, key=lambda item: -(item[1]["seconds"] or 0))
    rows = []
    for label, case in ordered[:SLOWEST]:
        module = case["module"].rpartition(".")[2]
        rows.append(
            f"| {seconds_text(case['seconds'])} | {label} | "
            f"{module}::{case['name']} |"
        )
    return rows


def timing_report(evidence: dict) -> str:
    """Markdown summary of the phase and case durations a run recorded."""
    lines = [
        "### Fictional lane timings",
        "",
        f"Wall time {seconds_text(evidence.get('elapsed_seconds'))} s; "
        "staging, image build and code admission before the first stack "
        f"{seconds_text(evidence.get('setup_seconds'))} s.",
        "",
        "| Group | Stack start | Checks | Teardown | Total |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    cases = []
    for name, group in evidence["groups"].items():
        lines.append(f"| {name} | {phase_cells(group)} |")
        checks = group.get("checks", {})
        cases.extend((name, case) for case in checks.get("cases", ()))
    lines += [
        "",
        f"The {min(SLOWEST, len(cases))} slowest of {len(cases)} completed "
        "cases, in seconds. A group's first case includes its bootstrap.",
        "",
        "| Seconds | Group | Case |",
        "| ---: | --- | --- |",
        *slowest_rows(cases),
    ]
    return "\n".join(lines) + "\n"


def publish_report(report: str) -> None:
    """Print a report; a GitHub job summary receives it as well."""
    print(report, end="", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with suppress(OSError), Path(summary).open("a") as stream:
            stream.write(report)


def report_timings(evidence: dict) -> None:
    publish_report(timing_report(evidence))


def execute(
    command: str,
    state: Path,
    *,
    stacks: int = DEFAULT_STACKS,
    cases=REQUIRED_CASES,
    select=None,
    recover=(),
    invocation: str = "make test-integration",
    hand_off: bool = False,
    wait: float = 0,
) -> None:
    """Run or recover the groups of `cases` that `select` names, or every
    one when `select` is None; an empty `select` is refused before any
    Docker command. The other groups of `cases`, and the groups of
    `recover` that `cases` lacks, are torn down too, before a run and by
    `down`, but are neither run nor reported. `invocation` names the run in
    its evidence.

    A run removes its stacks after success, failure or a first SIGINT or
    SIGTERM. With `hand_off`, a signal instead reaps the run's CLIs and
    leaves the stacks to `down`. While another invocation holds the lane's
    lock, this one waits up to `wait` seconds for it to exit, which main()
    allows `down` alone."""
    check_declaration(cases)
    declared = case_groups(cases)
    selection = selected_groups(select, declared)
    if stacks < 1:
        raise LaneError("the lane needs at least one stack at a time")
    key = hashlib.sha256(f"{REPO}\0{state}".encode()).hexdigest()[:16]
    project = f"yizkr-fictional-{key}"
    image = f"{project}:test"
    env = docker_environment(image)
    docker = ["docker", "--host=unix:///var/run/docker.sock"]
    started = time.monotonic()

    def compose(name_project: str) -> list[str]:
        return [
            *docker,
            "compose",
            "--project-name",
            name_project,
            "--env-file",
            "/dev/null",
            "--file",
            str(REPO / "deploy/fictional-integration/compose.yml"),
        ]

    with (
        Signals() as signals,
        locked(state, wait),
        tempfile.TemporaryDirectory(prefix=f"{project}-") as tmp,
    ):
        active = [
            Group(
                name,
                members,
                f"{project}-{name}",
                state / name,
                compose(f"{project}-{name}"),
            )
            for name, members in declared.items()
            if name in selection
        ]
        # Cleanup-only recovery: the groups of `cases` not selected, those
        # of `recover` that `cases` lacks, and the unsuffixed project of
        # older launchers. Their folder is the state directory itself, and
        # the evidence lists them only in its count of what remains.
        groups = [
            *active,
            *(
                Group(
                    name,
                    (),
                    f"{project}-{name}",
                    state,
                    compose(f"{project}-{name}"),
                )
                for name in dict.fromkeys([*declared, *case_groups(recover)])
                if name not in selection
            ),
            Group("legacy", (), project, state, compose(project)),
        ]
        for group in groups:
            group.state.mkdir(parents=True, exist_ok=True)
        evidence = {
            "project": project,
            "command": invocation,
            "status": "failed",
            "teardown": "pending",
            "stacks": stacks,
            "selected_groups": selection,
            "complete_lane": len(selection) == len(declared),
            "groups": {group.name: group.evidence for group in active},
        }
        # Which CI run and attempt a run belongs to, when Actions says.
        if command == "run":
            for variable in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
                if value := os.environ.get(variable):
                    evidence[variable.lower()] = value
        # Cleanup-only preserves the verification record of an earlier run.
        if command == "down":
            for group in active:
                with suppress(OSError, ValueError):
                    old = json.loads(
                        (group.state / "evidence.json").read_text()
                    )
                    if isinstance(old, dict):
                        group.evidence.update(old)
            try:
                old = json.loads((state / "evidence.json").read_text())
                if isinstance(old, dict):
                    old.pop("groups", None)
                    evidence.update(old)
            except (OSError, ValueError):
                pass

        def record(step: str | None) -> None:
            """Write the evidence as it stands, with the cleanup step about
            to start, or none; best effort, never in teardown's way."""
            if step is None:
                evidence.pop("progress", None)
            else:
                evidence["progress"] = step
            with suppress(OSError):
                for group in active:
                    write_evidence(
                        group.state / "evidence.json", group.evidence
                    )
                write_evidence(state / "evidence.json", evidence)

        def note(failure) -> None:
            if failure is not None:
                evidence["status"] = "failed"
                evidence["error"] = str(failure)
            if signals.received:
                evidence["signal"] = signals.received

        failure = None
        try:
            if command == "run":
                # Every declared group's earlier results go, so that the
                # state of a selection holds no other group's either.
                for folder in [state, *(state / name for name in declared)]:
                    for name in (
                        "results.xml",
                        "evidence.json",
                        "tests.log",
                        "services.log",
                    ):
                        (folder / name).unlink(missing_ok=True)
                write_evidence(state / "instance.json", evidence)
                write_evidence(state / "evidence.json", evidence)
                for group in active:
                    write_evidence(
                        group.state / "evidence.json", group.evidence
                    )
                revision = run(
                    ["git", "rev-parse", "HEAD"], capture=True
                ).stdout.strip()
                dirty = bool(
                    run(["git", "status", "--porcelain"], capture=True).stdout
                )
                shared = {"revision": revision, "dirty": dirty}
                evidence.update(shared)
                for group in active:
                    group.evidence.update(shared)
                    write_evidence(
                        group.state / "evidence.json", group.evidence
                    )
                write_evidence(state / "evidence.json", evidence)
                context = Path(tmp)
                source_hash = stage_context(REPO, context)
                evidence["source_sha256"] = source_hash
                for group in active:
                    group.evidence["source_sha256"] = source_hash
                    group.compose[-1] = str(
                        context / "deploy/fictional-integration/compose.yml"
                    )
                info = run(
                    [*docker, "info", "--format", "{{json .}}"],
                    env=env,
                    capture=True,
                )
                host = json.loads(info.stdout)
                evidence["docker_host"] = {
                    key: host[key]
                    for key in ("ServerVersion", "NCPU", "MemTotal")
                }
                cleanup_groups(
                    groups, docker, env, diagnostics=False, record=record
                )
                if any(
                    group.evidence["teardown"] != "passed" for group in groups
                ):
                    raise LaneError(
                        "fictional project resources remain after teardown"
                    )
                build = [
                    *docker,
                    "build",
                    "--progress=plain",
                    "--tag",
                    image,
                    "--file",
                    str(context / "deploy/fictional-integration/Dockerfile"),
                ]
                ca_bundle = os.environ.get("CODEX_PROXY_CERT")
                if ca_bundle:
                    build += ["--secret", f"id=proxy_ca,src={ca_bundle}"]
                built = run([*build, str(context)], env=env, echo=True)
                # Recorded empty when the output names no digest; `verify`
                # refuses that, but a run does not fail for it.
                base = base_images(built.stdout)
                evidence["base_images"] = base
                for group in active:
                    group.evidence["base_images"] = base
                probe_group = active[0]
                probe_group.cleaned = False
                code_probe = run(
                    [
                        *probe_group.compose,
                        "run",
                        "--rm",
                        "--no-deps",
                        "--name",
                        f"{probe_group.project}-code-admission",
                        "tests",
                        "python",
                        "-c",
                        CODE_ADMISSION_PROBE,
                    ],
                    env=env,
                    capture=True,
                    timeout=120,
                )
                runtime_code = runtime_code_evidence(code_probe.stdout)
                evidence.update(runtime_code)
                for group in active:
                    group.evidence.update(runtime_code)
                evidence["setup_seconds"] = round(
                    time.monotonic() - started, 3
                )
                run_groups(active, stacks, docker, env, record)
                evidence["checks"] = combine_results(
                    [group.state / "results.xml" for group in active],
                    state / "results.xml",
                    [case for group in active for case in group.cases],
                )
                evidence["status"] = "passed"
        except BaseException as exc:
            failure = exc
        finally:
            # Unless the run hands off, teardown finishes every project
            # whatever signal or diagnostic/teardown failure arrives. A first
            # signal landing just here turns both off itself, and the loop
            # catches its Stopped.
            while not hand_off:
                try:
                    signals.ignore()
                    break
                except Stopped as exc:
                    failure = failure or exc
            try:
                try:
                    note(failure)
                    if not (hand_off and signals.received):
                        cleanup_groups(groups, docker, env, record=record)
                finally:
                    signals.ignore()
            except Stopped as exc:
                # Only a hand-off run's teardown is open to a signal.
                failure = failure or exc
            note(failure)
            if not all(group.cleaned for group in groups):
                # A signal stopped a hand-off run: reap every CLI it
                # started, so that none outlives the lock recovery then
                # takes, and leave the stacks to recovery.
                record("stacks left to make integration-down")
                for group in groups:
                    process = group.process
                    # A reaped CLI's process group may be another's now.
                    if process is None or process.returncode is not None:
                        continue
                    try:
                        kill_process(process)
                    except (OSError, subprocess.SubprocessError) as exc:
                        group.evidence["process_cleanup_error"] = str(exc)
                failure = LaneError(
                    f"{failure}; make integration-down with the same state "
                    "removes the stacks"
                )
            else:
                remaining = {}
                for group in groups:
                    for kind, count in group.evidence[
                        "remaining_resources"
                    ].items():
                        remaining[kind] = remaining.get(kind, 0) + count
                evidence["remaining_resources"] = remaining
                clean = all(
                    group.evidence["teardown"] == "passed" for group in groups
                )
                evidence["teardown"] = "passed" if clean else "failed"
                if not clean:
                    evidence["status"] = "failed"
                    failure = failure or LaneError(
                        "teardown failed; run make integration-down"
                    )
                else:
                    (state / "instance.json").unlink(missing_ok=True)
            if command == "run":
                evidence["elapsed_seconds"] = round(
                    time.monotonic() - started, 3
                )
            # All resource cleanup precedes evidence writes that can fail.
            for group in active:
                try:
                    write_evidence(
                        group.state / "evidence.json", group.evidence
                    )
                except OSError as exc:
                    evidence["status"] = "failed"
                    evidence["evidence_error"] = str(exc)
                    failure = failure or exc
            write_evidence(state / "evidence.json", evidence)
            print(
                f"Fictional integration evidence: {state / 'evidence.json'}",
                flush=True,
            )
            if command == "run":
                report_timings(evidence)
    if failure is not None:
        raise failure


def read_evidence(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise LaneError(f"missing or invalid lane evidence: {path}") from exc
    if not isinstance(value, dict):
        raise LaneError(f"lane evidence is not an object: {path}")
    return value


def lane_timing_report(aggregate: dict, cases: list[tuple[str, dict]]) -> str:
    """Markdown summary of each lane job's wall time, its setup and group
    phases, and the slowest of `cases` across the lane."""
    lines = [
        "### Fictional lane timings by job",
        "",
        "Each job's wall time and its staging, image build and code "
        "admission before its first stack, then each group's phases, in "
        "seconds, as the job's run recorded them.",
        "",
        "| Job | Attempt | Setup | Wall time |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, job in aggregate["jobs"].items():
        lines.append(
            f"| {name} | {job.get('github_run_attempt') or '-'} | "
            f"{seconds_text(job['setup_seconds'])} | "
            f"{seconds_text(job['elapsed_seconds'])} |"
        )
    lines += [
        "",
        "| Job | Group | Stack start | Checks | Teardown | Total |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for name, job in aggregate["jobs"].items():
        for group in job["groups"]:
            recorded = aggregate["groups"][group]
            lines.append(f"| {name} | {group} | {phase_cells(recorded)} |")
    lines += [
        "",
        f"The {min(SLOWEST, len(cases))} slowest of {len(cases)} completed "
        "cases, in seconds. A group's first case includes its bootstrap.",
        "",
        "| Seconds | Job | Group | Case |",
        "| ---: | --- | --- | --- |",
        *slowest_rows(cases),
    ]
    return "\n".join(lines) + "\n"


def check_passed(where, record, revision: str, shared: dict) -> None:
    """Refuse evidence of a job or group that did not pass and tear down
    cleanly, or that tested other code than the rest of the lane."""
    if not isinstance(record, dict):
        raise LaneError(f"{where}: evidence is not an object")
    if record.get("status") != "passed" or record.get("teardown") != "passed":
        raise LaneError(f"{where}: did not pass and tear down")
    remaining = record.get("remaining_resources")
    if not isinstance(remaining, dict) or any(remaining.values()):
        raise LaneError(f"{where}: resources remain or were not counted")
    if record.get("dirty") is not False:
        raise LaneError(f"{where}: tested a changed working tree")
    if record.get("dirty_code_refused") is not True:
        raise LaneError(f"{where}: code admission did not refuse an edit")
    if record.get("revision") != revision:
        raise LaneError(
            f"{where}: tested revision {record.get('revision')}, "
            f"not {revision}"
        )
    for key in ("source_sha256", "runtime_snapshot_commit", "base_images"):
        value = record.get(key)
        if not value:
            raise LaneError(f"{where}: no {key} recorded")
        if shared.setdefault(key, value) != value:
            raise LaneError(f"{where}: another {key} than the other jobs'")


def server_images(where, record, test_image: str) -> dict[str, str]:
    """A group's image references and IDs, but for the test image's."""
    lines = record.get("images")
    if not isinstance(lines, list) or not all(
        isinstance(line, str) for line in lines
    ):
        raise LaneError(f"{where}: no image references recorded")
    found: dict[str, set[str]] = {}
    for line in lines:
        reference, _, image_id = line.partition(" ")
        if not reference or not image_id:
            raise LaneError(f"{where}: malformed image record {line!r}")
        if reference != test_image:
            found.setdefault(reference, set()).add(image_id)
    if not found:
        raise LaneError(f"{where}: no server image recorded")
    if any(len(ids) != 1 for ids in found.values()):
        raise LaneError(f"{where}: one reference names two images")
    return {reference: ids.pop() for reference, ids in found.items()}


def verify_lane(
    directories: list[Path],
    revision: str,
    output: Path,
    *,
    stacks: int | None = None,
    jobs=None,
    cases=None,
) -> dict:
    """Verify the evidence that a run's lane jobs left in `directories`
    together, and on a pass write the aggregate evidence, results and
    timing report to `output`, the report to a GitHub job summary too.

    Each directory must hold the passing evidence of one declared job,
    every job's exactly once, at its declared stack limit or at `stacks`
    for a manual run that gave one. All must have tested `revision`, with
    one source hash, runtime snapshot, base image digest and run, and the
    same server images by ID; together their results must hold every
    required case once. A refusal raises LaneError, leaving evidence that
    records the refusal."""
    jobs = CI_JOBS if jobs is None else jobs
    cases = REQUIRED_CASES if cases is None else cases
    output.mkdir(parents=True, exist_ok=True)
    for name in ("evidence.json", "results.xml", "timings.md"):
        (output / name).unlink(missing_ok=True)
    try:
        check_declaration(cases)
        check_partition(jobs, cases)
        aggregate, combined, report = verified_lane(
            directories, revision, stacks, jobs, cases
        )
    except LaneError as exc:
        write_evidence(
            output / "evidence.json",
            {"command": "verify", "status": "failed", "error": str(exc)},
        )
        raise
    (output / "results.xml").write_text(combined)
    (output / "timings.md").write_text(report)
    write_evidence(output / "evidence.json", aggregate)
    publish_report(report)
    return aggregate


def verified_lane(directories, revision, stacks, jobs, cases):
    """The aggregate evidence, combined results and timing report of
    lane evidence that `verify_lane` accepts; LaneError otherwise."""
    declared = case_groups(cases)
    by_groups = {frozenset(job.groups): job for job in jobs}
    found: dict[str, tuple[Path, dict]] = {}
    for directory in directories:
        evidence = read_evidence(directory / "evidence.json")
        selection = evidence.get("selected_groups")
        if not isinstance(selection, list) or not all(
            isinstance(name, str) for name in selection
        ):
            raise LaneError(f"{directory}: no group selection recorded")
        job = by_groups.get(frozenset(selection))
        if job is None or len(selection) != len(job.groups):
            raise LaneError(
                f"{directory}: its groups {selection} are no CI lane job's"
            )
        if job.name in found:
            raise LaneError(
                f"{directory} and {found[job.name][0]} both hold the groups "
                f"of CI lane job {job.name}"
            )
        groups = evidence.get("groups")
        if not isinstance(groups, dict) or set(groups) != set(selection):
            raise LaneError(f"{directory}: reports other groups than it ran")
        limit = job.stacks if stacks is None else stacks
        if evidence.get("stacks") != limit:
            raise LaneError(
                f"{directory}: ran at {evidence.get('stacks')} stacks, "
                f"not {limit}"
            )
        found[job.name] = (directory, evidence)
    missing = [job.name for job in jobs if job.name not in found]
    if missing:
        raise LaneError(f"no evidence of the CI lane jobs {missing}")

    shared: dict = {}
    images: dict[str, str] = {}
    references = None
    paths, slow = [], []
    group_evidence = {}
    for job in jobs:
        directory, evidence = found[job.name]
        check_passed(directory, evidence, revision, shared)
        run_id = evidence.get("github_run_id")
        if shared.setdefault("github_run_id", run_id) != run_id:
            raise LaneError(f"{directory}: evidence of another CI run")
        test_image = f"{evidence.get('project')}:test"
        for name in job.groups:
            where = directory / name
            record = evidence["groups"][name]
            check_passed(where, record, revision, shared)
            recorded = server_images(where, record, test_image)
            if references is None:
                references = set(recorded)
            elif set(recorded) != references:
                raise LaneError(f"{where}: other server images than others'")
            for reference, image_id in recorded.items():
                if images.setdefault(reference, image_id) != image_id:
                    raise LaneError(
                        f"{where}: {reference} is another image than the "
                        "other jobs'"
                    )
            path = where / "results.xml"
            checks = verify_results(path, declared[name])
            slow += [
                (f"{job.name} | {name}", case) for case in checks["cases"]
            ]
            paths.append(path)
            group_evidence[name] = record
    with tempfile.TemporaryDirectory() as tmp:
        destination = Path(tmp) / "results.xml"
        checks = combine_results(paths, destination, cases)
        combined = destination.read_text()

    aggregate = {
        "command": "verify",
        "status": "passed",
        "complete_lane": True,
        "revision": revision,
        "dirty": False,
        "dirty_code_refused": True,
        "source_sha256": shared["source_sha256"],
        "runtime_snapshot_commit": shared["runtime_snapshot_commit"],
        "base_images": shared["base_images"],
        "images": dict(sorted(images.items())),
        "github_run_id": shared["github_run_id"],
        "jobs": {
            job.name: {
                "directory": found[job.name][0].name,
                "groups": list(job.groups),
                "stacks": found[job.name][1]["stacks"],
                "github_run_attempt": found[job.name][1].get(
                    "github_run_attempt"
                ),
                "setup_seconds": found[job.name][1].get("setup_seconds"),
                "elapsed_seconds": found[job.name][1].get("elapsed_seconds"),
            }
            for job in jobs
        },
        "groups": {name: group_evidence[name] for name in declared},
        "checks": checks,
    }
    return aggregate, combined, lane_timing_report(aggregate, slow)


def measurement_reports(state: Path, cases=MEASUREMENT_CASES) -> list[Path]:
    """Write each report the measurement cases recorded as a JUnit property
    to <state>/<property>.json; the paths written."""
    written = []
    for name in case_groups(cases):
        try:
            root = ET.parse(state / name / "results.xml").getroot()
            found = [
                (prop.get("name"), json.loads(prop.get("value")))
                for prop in root.iter("property")
            ]
        except (OSError, ET.ParseError, TypeError, ValueError) as exc:
            raise LaneError(f"measurement report unreadable: {exc}") from exc
        for title, report in found:
            path = state / f"{title}.json"
            path.write_text(json.dumps(report, indent=1) + "\n")
            written.append(path)
    if not written:
        raise LaneError("no measurement case recorded a report")
    return written


def stack_limit(value: str) -> int:
    limit = int(value)
    if limit < 1:
        raise argparse.ArgumentTypeError("at least one stack is needed")
    return limit


def lock_wait(value: str) -> float:
    seconds = float(value)
    if not seconds >= 0:
        raise argparse.ArgumentTypeError("a wait cannot be negative")
    return seconds


def describe(cases, jobs) -> str:
    """The declared groups, their cases in the order they run and each
    group's CI lane job, then the CI lane jobs."""
    grouped = case_groups(cases)
    job_of = {group: job.name for job in jobs for group in job.groups}
    lines = []
    for name, members in grouped.items():
        count = f"{len(members)} case{'' if len(members) == 1 else 's'}"
        lines.append(f"{name} ({count}; CI lane job {job_of[name]})")
        lines.extend(f"  {case.selector}" for case in members)
    lines.append(
        f"{len(cases)} required cases in {len(grouped)} groups; "
        f"at most {DEFAULT_STACKS} stacks at once unless --stacks is given"
    )
    lines.append(f"{len(jobs)} CI lane jobs, each on a runner of its own:")
    lines.extend(
        f"  {job.name}: {' '.join(job.groups)}; at most {job.stacks} "
        f"stack{'' if job.stacks == 1 else 's'} at once"
        for job in jobs
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "down", "list", "verify"))
    parser.add_argument(
        "directories",
        nargs="*",
        type=Path,
        metavar="DIRECTORY",
        help="verify only: the evidence directory of each of a run's CI "
        "lane jobs",
    )
    parser.add_argument(
        "--stacks",
        type=stack_limit,
        help=f"most group stacks at once (default {DEFAULT_STACKS}); 1 runs "
        "and tears down each group before starting the next; with verify, "
        "the limit a manual CI run gave every lane job instead of its own",
    )
    parser.add_argument(
        "--group",
        action="append",
        dest="groups",
        metavar="NAME",
        help="run and down only: this declared required group, which may "
        "be given again for another; the others are torn down but not run "
        "or reported (default: every group)",
    )
    key = hashlib.sha256(str(REPO).encode()).hexdigest()[:16]
    parser.add_argument(
        "--state",
        type=Path,
        help="the run's evidence and lock directory (default: one for this "
        "checkout beneath the system temporary directory)",
    )
    parser.add_argument(
        "--measure",
        action="store_true",
        help="run or recover the opt-in measurement cases instead of the "
        "required ones, each group on a fresh stack; CI never passes it",
    )
    parser.add_argument(
        "--hand-off",
        action="store_true",
        help="run only: on SIGINT or SIGTERM, reap the run's CLIs and leave "
        "its stacks to down, which a following step runs, as in CI; "
        "without it a signal ends the run with its own teardown",
    )
    parser.add_argument(
        "--wait-for-lock",
        type=lock_wait,
        default=0,
        metavar="SECONDS",
        help="down only: wait up to this long for a running invocation on "
        "the same state to exit before refusing (default: refuse at once); "
        "a run always refuses at once",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="list only: print CI's lane jobs as one line of JSON for the "
        "workflow's matrix",
    )
    parser.add_argument(
        "--revision",
        help="verify only: the revision every lane job must have tested",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="verify only: the directory for the aggregate evidence",
    )
    # Evidence directories may follow the options, as CI gives them.
    args = parser.parse_intermixed_args()
    if args.hand_off and args.command != "run":
        parser.error("--hand-off applies to run only")
    if args.wait_for_lock and args.command != "down":
        parser.error("--wait-for-lock applies to down only")
    if args.groups is not None and (
        args.command not in ("run", "down") or args.measure
    ):
        parser.error("--group applies to run and down of required groups")
    if args.json and args.command != "list":
        parser.error("--json applies to list only")
    verifying = args.command == "verify"
    if verifying and not (args.directories and args.revision and args.output):
        parser.error(
            "verify needs evidence directories, --revision and --output"
        )
    if verifying and (args.measure or args.state is not None):
        parser.error("verify takes neither --measure nor --state")
    if not verifying and (
        args.directories or args.revision is not None or args.output
    ):
        parser.error(
            "evidence directories, --revision and --output apply to verify"
        )
    # Each mode runs and reports its own cases and also tears down the
    # other's stacks, which a killed run on the same state can leave.
    cases, recover = REQUIRED_CASES, MEASUREMENT_CASES
    invocation = "make test-integration"
    title = "Required fictional integration"
    if args.measure:
        cases, recover = recover, cases
        invocation = 'make test-integration ARGS="--measure"'
        title = "Fictional measurement"
    if verifying:
        try:
            verify_lane(
                args.directories,
                args.revision,
                args.output.resolve(),
                stacks=args.stacks,
            )
        except (LaneError, OSError) as exc:
            print(f"Fictional lane verification failed: {exc}", flush=True)
            return 1
        print(f"Fictional lane verified: {args.output}", flush=True)
        return 0
    if args.command in ("list", "run"):
        # The declaration and CI's partition of it, before any Docker
        # command.
        try:
            check_declaration(REQUIRED_CASES)
            check_partition(CI_JOBS, REQUIRED_CASES)
        except LaneError as exc:
            print(f"Required fictional integration failed: {exc}", flush=True)
            return 1
    if args.command == "list":
        if args.json:
            print(partition_json(CI_JOBS), flush=True)
        else:
            print(describe(REQUIRED_CASES, CI_JOBS), end="", flush=True)
        return 0
    state = args.state or (
        Path(tempfile.gettempdir()) / f"yizkr-fictional-{key}"
    )
    try:
        execute(
            args.command,
            state.resolve(),
            stacks=DEFAULT_STACKS if args.stacks is None else args.stacks,
            cases=cases,
            select=args.groups,
            recover=recover,
            invocation=invocation,
            hand_off=args.hand_off,
            wait=args.wait_for_lock,
        )
        if args.measure and args.command == "run":
            for path in measurement_reports(state.resolve()):
                print(f"Measurement report: {path}", flush=True)
    except (
        LaneError,
        OSError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as exc:
        print(f"{title} failed: {exc}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
