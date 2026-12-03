"""Offline guards for the disposable fictional integration runner."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from contextlib import ExitStack, suppress
from pathlib import Path

import pytest
import yaml

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "fictional_integration.py"
)
_spec = importlib.util.spec_from_file_location("fictional_integration", SCRIPT)
lane = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lane)

# Only bounds a missed readiness/exit cue; never a delay under test.
HANG_GUARD = 60
# Fake seconds a stack start, guard probe and stack removal take.
UP_SECONDS, PROBE_SECONDS, DOWN_SECONDS = 7.0, 2.0, 3.0
# The fake's base image, named by its digest as BuildKit's plain progress
# names it, and the images and IDs of a fake stack's services.
BASE_DIGEST = "sha256:" + "b" * 64
BUILD_OUTPUT = (
    "#1 [internal] load build definition from Dockerfile\n"
    f"#5 [stage-0 1/8] FROM fictional/base:1@{BASE_DIGEST}\n"
    "#5 DONE 0.1s\n"
)
SERVER_IMAGES = {
    "fictional/database:1": "sha256:" + "1" * 64,
    "fictional/wiki:1": "sha256:" + "2" * 64,
    "fictional/query:1": "sha256:" + "3" * 64,
}


def group_names(cases=lane.REQUIRED_CASES) -> list[str]:
    """Group names in the order of each one's first declared case."""
    return list(dict.fromkeys(case.group for case in cases))


def declared(name, cases=lane.REQUIRED_CASES) -> tuple:
    """A group's cases in the order the declaration lists them."""
    return tuple(case for case in cases if case.group == name)


def spread(count: int) -> tuple:
    """The required cases dealt into `count` groups no declaration names."""
    return tuple(
        lane.Case(f"part-{index % count}", case.module, case.name)
        for index, case in enumerate(lane.REQUIRED_CASES)
    )


# Expectations come from the declaration itself, not from the launcher's
# grouping of it; nothing below depends on the groups' names.
NAMES = group_names()
FIRST, LAST = NAMES[0], NAMES[-1]
# A declared measurement group, which only the --measure rule refuses.
MEASURED = group_names(lane.MEASUREMENT_CASES)[0]


def listed_partition() -> tuple[dict, ...]:
    """CI's lane jobs, as `list --json` gives them to the workflow."""
    listed = subprocess.run(
        [sys.executable, str(SCRIPT), "list", "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    return tuple(json.loads(listed.stdout)["include"])


# Read once, before any test replaces the subprocess functions; nothing
# below depends on the jobs' names either.
PARTITION = listed_partition()


def put(root: Path, name: str, content: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


@pytest.fixture
def source_repo(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    files = {
        "pyproject.toml": "# fictional test project\n",
        "uv.lock": "# fictional lock\n",
        "README.md": "Fictional integration\n",
        "src/yizkr/example.py": "VALUE = 'fictional'\n",
        "tests/__init__.py": "",
        "tests/fixtures/example.txt": "fictional source\n",
        "tests/fictional_integration/test_example.py": "# fixture test\n",
        "scripts/fictional_integration.py": "# fixture runner\n",
        "deploy/fictional-integration/compose.yml": "services: {}\n",
        "deploy/fictional-integration/Dockerfile": "# fixture build\n",
        "deploy/config/Uploads.php": "<?php // fixture uploads\n",
        "deploy/.env": "MW_ADMIN_PASS=not-a-real-credential\n",
        "var/example.txt": "fictional runtime sentinel\n",
        ".gitignore": "src/ignored.txt\n",
    }
    for name, content in files.items():
        put(repo, name, content)
    # Even accidentally tracked runtime/configuration files must stay out.
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    put(repo, "private-notes.txt", "fictional untracked sentinel\n")
    put(repo, "src/ignored.txt", "fictional ignored sentinel\n")
    put(repo, "tests/fixtures/new.txt", "new fictional fixture\n")
    return repo


def test_build_context_contains_only_selected_repository_inputs(
    source_repo, tmp_path
):
    context = tmp_path / "context"
    first_hash = lane.stage_context(source_repo, context)
    files = {
        path.relative_to(context).as_posix()
        for path in context.rglob("*")
        if path.is_file()
    }
    assert "src/yizkr/example.py" in files
    assert "tests/fixtures/new.txt" in files
    assert "deploy/fictional-integration/Uploads.php" in files
    assert not files.intersection(
        {
            "deploy/.env",
            "var/example.txt",
            "private-notes.txt",
            "src/ignored.txt",
            ".git/config",
        }
    )

    put(source_repo, "deploy/.env", "MW_ADMIN_PASS=changed-fictional-value\n")
    put(source_repo, "var/example.txt", "changed fictional runtime\n")
    assert lane.stage_context(source_repo, context) == first_hash
    put(source_repo, "src/yizkr/example.py", "VALUE = 'changed fixture'\n")
    assert lane.stage_context(source_repo, context) != first_hash


def test_runtime_code_probe_uses_real_git_and_detects_executable_edits(
    tmp_path,
):
    snapshot = tmp_path / "snapshot"
    shutil.copytree(
        SCRIPT.parents[1] / "src",
        snapshot / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (snapshot / ".gitignore").write_text("__pycache__/\n*.py[cod]\n")
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
        "PYTHONPATH": str(snapshot / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "YIZKR_ENV_FILE": "/nonexistent",
    }
    for args in (
        ["init", "--quiet", "--initial-branch=fictional-integration"],
        ["add", "."],
        [
            "-c",
            "user.name=Fictional Integration",
            "-c",
            "user.email=fictional@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--message=Fictional source snapshot",
        ],
    ):
        subprocess.run(["git", *args], cwd=snapshot, env=env, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=snapshot,
        env=env,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    original = (snapshot / "src/yizkr/__init__.py").read_bytes()
    probe = subprocess.run(
        [sys.executable, "-c", lane.CODE_ADMISSION_PROBE],
        cwd=snapshot,
        env=env,
        check=True,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert lane.runtime_code_evidence(probe.stdout) == {
        "runtime_snapshot_kind": "fictional-source-snapshot",
        "runtime_snapshot_commit": commit,
        "dirty_code_refused": True,
    }
    assert (snapshot / "src/yizkr/__init__.py").read_bytes() == original
    subprocess.run(
        ["git", "diff", "--exit-code"],
        cwd=snapshot,
        env=env,
        check=True,
    )


@pytest.mark.parametrize(
    "output",
    [
        "not-json",
        "{}",
        "[]",
        json.dumps(
            {
                "runtime_snapshot_kind": "fictional-source-snapshot",
                "runtime_snapshot_commit": "unknown",
                "dirty_code_refused": True,
            }
        ),
    ],
)
def test_runtime_code_evidence_refuses_incomplete_probe(output):
    with pytest.raises(lane.LaneError, match="runtime code admission"):
        lane.runtime_code_evidence(output)


@pytest.mark.parametrize("outside_directory", [False, True])
def test_build_context_refuses_symlink_escape(
    source_repo, tmp_path, outside_directory
):
    outside = put(tmp_path, "outside/fictional.txt", "outside sentinel\n")
    target = outside.parent if outside_directory else outside
    (source_repo / "src" / "escape").symlink_to(
        target, target_is_directory=outside_directory
    )
    with pytest.raises(lane.LaneError, match="non-symlink"):
        lane.stage_context(source_repo, tmp_path / "context")


def test_docker_transport_does_not_inherit_archive_or_compose_settings(
    monkeypatch, tmp_path
):
    forbidden = {
        "MW_ADMIN_PASS": "fictional-host-password",
        "WIKIBASE_URL": "http://fictional-archive.invalid",
        "WDQS_SPARQL_URL": "http://fictional-query.invalid/sparql",
        "YIZKR_ENV_FILE": str(tmp_path / "fictional.env"),
        "YIZKR_CORPUS_DIR": str(tmp_path / "fictional-corpus"),
        "YIZKR_INSTANCE_STATE": str(tmp_path / "fictional-instance"),
        "YIZKR_LIVE_LOCK": str(tmp_path / "fictional-live.lock"),
        "COMPOSE_FILE": "fictional-archive.yml",
        "COMPOSE_PROJECT_NAME": "fictional-archive",
        "COMPOSE_ENV_FILES": "fictional.env",
        "DOCKER_HOST": "tcp://fictional-daemon.invalid:2376",
        "DOCKER_CONTEXT": "fictional-remote",
        "DOCKER_TLS": "1",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": str(tmp_path / "fictional-tls"),
    }
    transport = {
        "DOCKER_CONFIG": str(tmp_path / "docker-config"),
        "HTTPS_PROXY": "http://fictional-proxy.invalid:8080",
        "NO_PROXY": "localhost,127.0.0.1",
        "SSL_CERT_FILE": str(tmp_path / "fictional-ca.pem"),
    }
    for name, value in {**forbidden, **transport}.items():
        monkeypatch.setenv(name, value)
    env = lane.docker_environment("fictional-runner:test")
    assert not forbidden.keys() & env.keys()
    assert transport.items() <= env.items()
    assert env["YIZKR_FICTIONAL_IMAGE"] == "fictional-runner:test"


def results(path: Path, cases, seconds=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    for class_name, name, outcome in cases:
        attributes = {"classname": class_name, "name": name}
        # A time of None leaves the attribute out.
        if (value := (seconds or {}).get(name, 1.5)) is not None:
            attributes["time"] = str(value)
        case = ET.SubElement(suite, "testcase", **attributes)
        if outcome:
            ET.SubElement(case, outcome)
    ET.ElementTree(root).write(path)
    return path


def ran(observed: dict) -> list[tuple[str, str]]:
    return [(case["module"], case["name"]) for case in observed["cases"]]


def passing(cases) -> list[tuple[str, str, None]]:
    return [(*case.result, None) for case in cases]


def test_required_results_accept_completed_boundary_case(tmp_path):
    path = results(tmp_path / "results.xml", passing(lane.REQUIRED_CASES))
    observed = lane.verify_results(path)
    assert observed["passed"] == len(lane.REQUIRED_CASES)
    assert observed["skipped"] == 0
    assert ran(observed) == [case.result for case in lane.REQUIRED_CASES]


def test_required_results_record_each_case_duration(tmp_path):
    seconds = {
        case.name: 10.25 + index
        for index, case in enumerate(lane.REQUIRED_CASES)
    }
    path = results(
        tmp_path / "results.xml", passing(lane.REQUIRED_CASES), seconds
    )
    observed = lane.verify_results(path)["cases"]
    assert {case["name"]: case["seconds"] for case in observed} == seconds


@pytest.mark.parametrize("outcome", ["skipped", "failure", "error"])
def test_required_results_refuse_unexecuted_or_failed_check(tmp_path, outcome):
    # In particular, pytest can exit zero with a skipped required case.
    path = results(
        tmp_path / "results.xml", [(*lane.REQUIRED_CASES[0].result, outcome)]
    )
    with pytest.raises(lane.LaneError, match="failed or skipped"):
        lane.verify_results(path)


@pytest.mark.parametrize("cases", [[], [("another.module", "other", None)]])
def test_required_results_refuse_missing_boundary_case(tmp_path, cases):
    path = results(tmp_path / "results.xml", cases)
    with pytest.raises(lane.LaneError, match="did not run exactly once"):
        lane.verify_results(path)


def test_required_results_refuse_duplicate_boundary_case(tmp_path):
    case = (*lane.REQUIRED_CASES[0].result, None)
    path = results(tmp_path / "results.xml", [case, case])
    with pytest.raises(lane.LaneError, match="did not run exactly once"):
        lane.verify_results(path)


def test_required_results_refuse_extra_cases_even_when_all_required_pass(
    tmp_path,
):
    path = results(
        tmp_path / "results.xml",
        [
            *passing(lane.REQUIRED_CASES),
            ("fictional.extra", "test_not_in_the_required_lane", None),
        ],
    )
    with pytest.raises(lane.LaneError, match="unexpected"):
        lane.verify_results(path)


def test_a_case_without_a_recorded_time_is_reported_last_without_one(
    tmp_path,
):
    cases = lane.REQUIRED_CASES[:3]
    untimed = cases[0]
    path = results(
        tmp_path / "results.xml", passing(cases), {untimed.name: None}
    )
    observed = lane.verify_results(path, cases)
    assert [case["seconds"] for case in observed["cases"]] == [None, 1.5, 1.5]

    report = lane.timing_report({"groups": {FIRST: {"checks": observed}}})
    rows = [line for line in report.splitlines() if "::" in line]
    assert len(rows) == len(cases)
    assert untimed.name in rows[-1]
    assert rows[-1].startswith("| - |")


def test_group_results_cannot_borrow_a_case_from_another_group(tmp_path):
    own = declared(FIRST)
    other = declared(LAST)
    path = results(tmp_path / "results.xml", passing((*own[:-1], other[0])))
    with pytest.raises(lane.LaneError):
        lane.verify_results(path, own)


def test_group_reports_combine_into_complete_required_results(tmp_path):
    paths = [
        results(tmp_path / name / "results.xml", passing(declared(name)))
        for name in NAMES
    ]
    combined = tmp_path / "results.xml"
    lane.combine_results(paths, combined, lane.REQUIRED_CASES)

    observed = lane.verify_results(combined)
    assert observed["passed"] == len(lane.REQUIRED_CASES)
    assert set(ran(observed)) == {case.result for case in lane.REQUIRED_CASES}


def test_combining_reports_cannot_hide_duplicate_or_missing_groups(tmp_path):
    only = results(tmp_path / "first.xml", passing(declared(FIRST)))
    with pytest.raises(lane.LaneError):
        lane.combine_results(
            [only, only], tmp_path / "results.xml", lane.REQUIRED_CASES
        )


@pytest.mark.parametrize("omitted", range(len(lane.REQUIRED_CASES)))
def test_required_results_refuse_any_omitted_boundary_case(tmp_path, omitted):
    path = results(
        tmp_path / "results.xml",
        passing(
            case
            for index, case in enumerate(lane.REQUIRED_CASES)
            if index != omitted
        ),
    )
    with pytest.raises(lane.LaneError, match="did not run exactly once"):
        lane.verify_results(path)


@pytest.mark.parametrize("content", [None, "not XML"])
def test_required_results_refuse_missing_or_invalid_report(tmp_path, content):
    path = tmp_path / "results.xml"
    if content is not None:
        path.write_text(content)
    with pytest.raises(lane.LaneError, match="missing or invalid"):
        lane.verify_results(path)


def test_lane_lock_excludes_a_second_open_and_releases_after_failure(tmp_path):
    state = tmp_path / "first-lane"
    with (
        pytest.raises(RuntimeError, match="fixture interruption"),
        lane.locked(state),
    ):
        with (
            pytest.raises(lane.LaneError, match="already running"),
            lane.locked(state),
        ):
            pytest.fail("two independent descriptors held the lock")
        # Independent lane state does not contend for an archive lock.
        with lane.locked(tmp_path / "second-lane"):
            pass
        raise RuntimeError("fixture interruption")
    with lane.locked(state):
        pass


# Fake seconds a recovery waits for the lane's lock.
LOCK_WAIT = 60.0


class LockClock:
    """The launcher's clock, which only its own sleeps advance. Once it
    reaches `release`, the holder lets go of the lock, as an invocation
    that exits does."""

    def __init__(self, monkeypatch, holder: ExitStack, release=None):
        self.now = 0.0
        self.holder, self.release = holder, release
        monkeypatch.setattr(lane.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(lane.time, "sleep", self.sleep)

    def sleep(self, seconds):
        assert self.now < 2 * LOCK_WAIT, "the wait outlived its bound"
        self.now += seconds
        if self.release is not None and self.now >= self.release:
            self.holder.close()


def test_a_lock_wait_gives_up_at_its_bound_without_taking_the_lock(
    tmp_path, monkeypatch, capsys
):
    state = tmp_path / "lane"
    with ExitStack() as holder:
        holder.enter_context(lane.locked(state))
        clock = LockClock(monkeypatch, holder)
        with (
            pytest.raises(lane.LaneError) as refused,
            lane.locked(state, wait=LOCK_WAIT),
        ):
            pytest.fail("the lock was taken from its live holder")
    assert LOCK_WAIT <= clock.now < LOCK_WAIT + 1
    # The wait was announced once, and the refusal says what to run.
    assert len(capsys.readouterr().out.splitlines()) == 1
    assert "make integration-down" in str(refused.value)


def test_a_lock_wait_ends_when_its_holder_lets_go(tmp_path, monkeypatch):
    state = tmp_path / "lane"
    with ExitStack() as holder:
        holder.enter_context(lane.locked(state))
        clock = LockClock(monkeypatch, holder, release=LOCK_WAIT / 3)
        with lane.locked(state, wait=LOCK_WAIT):
            taken = clock.now
    assert LOCK_WAIT / 3 <= taken < LOCK_WAIT / 3 + 1


def test_interrupted_command_reaps_its_process_and_stops_descendants(
    monkeypatch,
):
    ready_read, ready_write = os.pipe()
    cue_read, cue_write = os.pipe()
    open_fds = {ready_read, ready_write, cue_read, cue_write}
    children = []
    descendant = []
    popen = subprocess.Popen

    def interrupt_when_ready(timeout=None):
        readable, _, _ = select.select([ready_read], [], [], HANG_GUARD)
        assert readable, "the child did not start its descendant"
        descendant.append(int(os.read(ready_read, 100)))
        raise KeyboardInterrupt("fictional command interrupted")

    def start(args, **kwargs):
        child = popen(args, pass_fds=(ready_write, cue_read), **kwargs)
        children.append(child)
        for fd in (ready_write, cue_read):
            os.close(fd)
            open_fds.remove(fd)
        monkeypatch.setattr(child, "communicate", interrupt_when_ready)
        return child

    # The descendant inherits the ready pipe, so EOF proves it exited too.
    script = """\
import os
import subprocess
import sys

ready, cue = map(int, sys.argv[1:])
child = subprocess.Popen(
    [
        sys.executable,
        "-c",
        "import os, sys; os.read(int(sys.argv[1]), 1)",
        str(cue),
    ],
    pass_fds=(ready, cue),
)
os.write(ready, str(child.pid).encode())
child.wait()
"""
    monkeypatch.setattr(lane.subprocess, "Popen", start)
    try:
        with pytest.raises(KeyboardInterrupt, match="fictional command"):
            lane.run(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(ready_write),
                    str(cue_read),
                ]
            )
        assert children[0].returncode is not None
        readable, _, _ = select.select([ready_read], [], [], HANG_GUARD)
        assert readable, "command descendant survived process-group cleanup"
        assert os.read(ready_read, 1) == b""
    finally:
        for child in children:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            if child.poll() is None:
                child.kill()
            child.wait(timeout=HANG_GUARD)
        for pid in descendant:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for fd in open_fds:
            os.close(fd)


class CheckProcess:
    """A Compose child and its test container have separate lifetimes."""

    def __init__(self, docker, args, log):
        self.docker = docker
        self.args = args
        self.project = args[args.index("--project-name") + 1]
        self.name = args[args.index("--name") + 1]
        self.pid = 10000 + len(docker.processes)
        self.group = docker.group(self.project)
        # pytest reports exactly the selected cases, in selection order.
        self.cases = []
        for arg in args:
            if arg.startswith("tests/fictional_integration/"):
                path, _, name = arg.partition("::")
                module = path.removesuffix(".py").replace("/", ".")
                self.cases.append((module, name))
        self.returncode = None
        self.created = docker.ticks
        self.container_running = True
        self.terminated = False
        self.killed = False
        self.completed = False
        self.log = log
        self.log.write(f"fictional {self.group} checks started\n")
        self.log.flush()

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if self.docker.ticks > self.created:
            code = self.docker.returncodes.get(self.group, 0)
            if code is not None:
                self.returncode = code
                self.container_running = False
                self.completed = True
                self.docker.finished.append(self.group)
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.group not in self.docker.stubborn:
            self.returncode = -signal.SIGTERM

    def kill(self):
        self.killed = True
        self.returncode = -signal.SIGKILL

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def stop_container(self):
        self.container_running = False
        if self.group not in self.docker.stubborn:
            self.returncode = -signal.SIGTERM


class Docker:
    """Stateful transport: commands affect projects, processes and reports."""

    def __init__(self, monkeypatch, state):
        self.state = state
        self.active = set()
        self.up = []
        self.down = []
        self.processes = {}
        self.environments = []
        self.finished = []
        self.stopped = []
        self.returncodes = {}
        self.reports = {}
        self.seconds = {}
        self.leftovers = {}
        self.stubborn = set()
        # A group's stack removal makes another group's checks exit.
        self.exits_on_down = {}
        # Polls see a check finish once ticks pass; only evidence reads the
        # clock, which also advances while a stack starts or is removed.
        self.ticks = 0
        self.clock = 0.0
        self.up_times = []
        self.maximum_running = 0
        self.maximum_stacks = 0
        self.builds = 0
        self.stages = 0
        self.interrupt = None
        self.stage_failure = False
        self.setup_failure = None
        self.cleanup_failure = None
        self.log_failure = None
        self.guard_probe_failure = None
        self.guard_probes = []
        self.runtime_code_probes = 0
        self.runtime_code_failure = False
        self.build_output = BUILD_OUTPUT
        self.server_images = dict(SERVER_IMAGES)
        self.test_image_id = "sha256:" + "7" * 64
        monkeypatch.setattr(lane, "run", self.run)
        monkeypatch.setattr(lane, "stage_context", self.stage)
        monkeypatch.setattr(lane.subprocess, "run", self.run)
        monkeypatch.setattr(lane.subprocess, "Popen", self.start)
        monkeypatch.setattr(lane.time, "sleep", self.advance)
        monkeypatch.setattr(lane.time, "monotonic", lambda: self.clock)
        monkeypatch.setattr(lane.os, "killpg", self.signal_process)

    @staticmethod
    def group(project):
        """A group project's suffix; the unsuffixed project is "legacy"."""
        match = re.fullmatch(
            r"yizkr-fictional-[0-9a-f]{16}(?:-(.+))?", project
        )
        assert match, project
        return match.group(1) or "legacy"

    def stage(self, repo, context):
        self.stages += 1
        assert self.evidence()["status"] == "failed"
        assert self.evidence()["revision"] == "fixture-revision"
        assert not (self.state / "results.xml").exists()
        for name in self.evidence()["groups"]:
            assert not (self.state / name / "results.xml").exists()
            assert self.evidence(name)["status"] == "failed"
        if self.stage_failure:
            raise lane.LaneError("fictional setup unavailable")
        return "fixture-source-hash"

    def advance(self, delay):
        # An interruption arrives while the launcher waits for its checks.
        if self.interrupt:
            interruption, self.interrupt = self.interrupt, None
            if interruption == "term":
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            raise KeyboardInterrupt("fictional interrupted check")
        self.ticks += 1
        self.clock += 1
        assert self.ticks < 10, "supervisor did not stop after child failure"

    def start(self, args, **kwargs):
        self.environments.append(kwargs["env"])
        process = CheckProcess(self, args, kwargs["stdout"])
        self.processes[process.name] = process
        self.maximum_running = max(
            self.maximum_running,
            sum(p.returncode is None for p in self.processes.values()),
        )
        return process

    def signal_process(self, pid, signum):
        process = next(p for p in self.processes.values() if p.pid == pid)
        if signum == signal.SIGTERM:
            process.terminate()
        elif signum == signal.SIGKILL:
            process.kill()
        else:
            pytest.fail(f"unexpected child signal: {signum}")

    def run(self, args, **kwargs):
        args = list(args)
        output = ""
        code = 0
        project = (
            args[args.index("--project-name") + 1]
            if "--project-name" in args
            else None
        )
        if args and "docker" in Path(args[0]).name:
            self.environments.append(kwargs.get("env", {}))
        group = self.group(project) if project else None
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            output = "fixture-revision\n"
        elif "build" in args:
            self.builds += 1
            output = self.build_output
        elif "info" in args:
            output = (
                '{"ServerVersion":"fixture","NCPU":4,"MemTotal":8000000000}'
            )
        elif "up" in args:
            self.up.append(project)
            self.up_times.append(self.clock)
            self.clock += UP_SECONDS
            self.active.add(project)
            self.maximum_stacks = max(self.maximum_stacks, len(self.active))
            if group == self.setup_failure:
                raise subprocess.CalledProcessError(1, args)
        elif "run" in args and "-c" in args:
            assert "--no-deps" in args and "--rm" in args
            assert args[-1] == lane.CODE_ADMISSION_PROBE
            self.runtime_code_probes += 1
            self.active.add(project)
            output = json.dumps(
                {
                    "runtime_snapshot_kind": "fictional-source-snapshot",
                    "runtime_snapshot_commit": "f" * 40,
                    "dirty_code_refused": not self.runtime_code_failure,
                }
            )
        elif "exec" in args:
            assert args[-3:] == [
                "wikibase",
                "php",
                "/yizkr-fictional-mutation-guard-probe.php",
            ]
            self.guard_probes.append(group)
            self.clock += PROBE_SECONDS
            result = {
                "protocol": "yizkr-mutation-guard-v1",
                "request_drain": True,
                "shutdown_drain": True,
                "restart": True,
                "stale_capability": True,
                "invalid_state": True,
                "database_drain": True,
            }
            if self.guard_probe_failure == group:
                result["database_drain"] = False
            output = json.dumps(result)
        elif "down" in args:
            self.down.append(project)
            self.clock += DOWN_SECONDS
            assert_cleanup_covers_all_volumes(args)
            if group in self.exits_on_down and project in self.active:
                other, exit_code = self.exits_on_down.pop(group)
                self.returncodes[other] = exit_code
            if group == self.cleanup_failure and project in self.active:
                raise OSError("fictional cleanup transport failed")
            self.active.discard(project)
        elif "logs" in args:
            if group == self.log_failure:
                raise subprocess.TimeoutExpired(args, 30)
            if project in self.active:
                output = f"fictional {group} service log\n"
        elif "stop" in args:
            for name in args:
                if name in self.processes:
                    self.stopped.append(name)
                    self.processes[name].stop_container()
        elif "cp" in args:
            name = args[-2].split(":", 1)[0]
            process = self.processes.get(name)
            if process is None or not process.completed:
                code = 1
            else:
                cases = self.reports.get(
                    process.group,
                    [(*case, None) for case in process.cases],
                )
                if cases is None:
                    code = 1
                else:
                    results(Path(args[-1]), cases, self.seconds)
        elif "ps" in args:
            output = f"{project}-checks\n"
        elif "inspect" in args:
            test_image = kwargs["env"]["YIZKR_FICTIONAL_IMAGE"]
            images = {**self.server_images, test_image: self.test_image_id}
            output = "".join(
                f"{ref} {image}\n" for ref, image in images.items()
            )
        elif "ls" in args and "--filter" in args:
            project = args[args.index("--filter") + 1].rsplit("=", 1)[1]
            group = self.group(project)
            kind = args[args.index("ls") - 1]
            count = self.leftovers.get((group, kind), 0)
            if project in self.active:
                count += 1
            output = "fictional-leftover\n" * count
        if code and kwargs.get("check", True):
            raise subprocess.CalledProcessError(code, args)
        return subprocess.CompletedProcess(args, code, stdout=output)

    def evidence(self, group=None):
        folder = self.state if group is None else self.state / group
        return json.loads((folder / "evidence.json").read_text())

    def assert_clean(self):
        assert self.active == set()
        assert all(not p.container_running for p in self.processes.values())
        assert all(p.returncode is not None for p in self.processes.values())
        assert not (self.state / "instance.json").exists()
        assert self.evidence()["teardown"] == "passed"


@pytest.fixture
def docker(monkeypatch, tmp_path):
    return Docker(monkeypatch, tmp_path / "lane")


def assert_cleanup_covers_all_volumes(args):
    """An inactive test profile leaves its /state volume behind."""
    spec = yaml.safe_load(
        (
            SCRIPT.parents[1] / "deploy/fictional-integration/compose.yml"
        ).read_text()
    )
    active_profiles = {
        args[index + 1]
        for index, arg in enumerate(args[: args.index("down")])
        if arg == "--profile"
    }
    covered = set()
    for service in spec["services"].values():
        profiles = set(service.get("profiles", []))
        if (
            profiles
            and "*" not in active_profiles
            and not profiles.intersection(active_profiles)
        ):
            continue
        covered.update(
            mount.split(":")[0] for mount in service.get("volumes", [])
        )
    assert "test-state" in spec["volumes"]
    assert set(spec["volumes"]) <= covered
    assert "--volumes" in args


def test_success_runs_every_group_once_and_requires_complete_evidence(
    docker,
):
    lane.execute("run", docker.state)

    assert docker.stages == docker.builds == 1
    assert docker.runtime_code_probes == 1
    assert docker.maximum_running == min(len(NAMES), lane.DEFAULT_STACKS)
    assert docker.guard_probes == NAMES
    assert [docker.group(project) for project in docker.up] == NAMES
    assert sorted(docker.finished) == sorted(NAMES)
    assert docker.evidence()["status"] == "passed"
    assert docker.evidence()["revision"] == "fixture-revision"
    assert docker.evidence()["source_sha256"] == "fixture-source-hash"
    assert docker.evidence()["runtime_snapshot_commit"] == "f" * 40
    assert (
        docker.evidence()["runtime_snapshot_kind"]
        == "fictional-source-snapshot"
    )
    assert docker.evidence()["dirty_code_refused"] is True
    observed = lane.verify_results(docker.state / "results.xml")
    assert set(ran(observed)) == {case.result for case in lane.REQUIRED_CASES}
    for name in NAMES:
        assert docker.evidence(name)["status"] == "passed"
        assert docker.evidence(name)["runtime_snapshot_commit"] == "f" * 40
        assert docker.evidence(name)["mutation_guard_probe"]["database_drain"]
        expected = declared(name)
        observed = lane.verify_results(
            docker.state / name / "results.xml", expected
        )
        assert ran(observed) == [case.result for case in expected]
    docker.assert_clean()


@pytest.mark.parametrize("stacks", [1, 2, 3])
def test_groups_beyond_the_stack_limit_wait_for_a_removed_stack(
    docker, stacks
):
    # Five groups, none of them declared ones: a new group needs no change
    # to the launcher or to any other group.
    cases = spread(5)

    lane.execute("run", docker.state, stacks=stacks, cases=cases)

    assert docker.maximum_stacks == docker.maximum_running == stacks
    names = group_names(cases)
    assert [docker.group(project) for project in docker.up] == names
    assert docker.evidence()["stacks"] == stacks
    for name in names:
        members = declared(name, cases)
        observed = lane.verify_results(
            docker.state / name / "results.xml", members
        )
        assert ran(observed) == [case.result for case in members]
    combined = lane.verify_results(docker.state / "results.xml", cases)
    assert combined["passed"] == len(cases)
    docker.assert_clean()


def test_a_failure_stops_the_lane_before_a_waiting_group_starts(docker):
    docker.returncodes[FIRST] = 1

    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state, stacks=1)

    assert [docker.group(project) for project in docker.up] == [FIRST]
    assert docker.evidence()["status"] == "failed"
    assert not (docker.state / "results.xml").exists()
    docker.assert_clean()


def test_a_failure_during_another_groups_teardown_starts_no_waiting_group(
    docker,
):
    cases = spread(3)
    first, second, _ = group_names(cases)
    # The second group's checks fail while the first group's stack is
    # being removed, before the third group has started.
    docker.returncodes[second] = None
    docker.exits_on_down[first] = (second, 1)

    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state, stacks=2, cases=cases)

    assert [docker.group(project) for project in docker.up] == [first, second]
    assert docker.evidence()["status"] == "failed"
    docker.assert_clean()


def test_a_finished_groups_failed_teardown_starts_no_waiting_group(docker):
    cases = spread(3)
    first = group_names(cases)[0]
    docker.cleanup_failure = first

    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state, stacks=1, cases=cases)

    assert [docker.group(project) for project in docker.up] == [first]
    assert docker.evidence(first)["teardown"] == "failed"
    assert docker.evidence()["teardown"] == "failed"


def test_run_records_case_and_group_durations_and_reports_slowest_first(
    docker, monkeypatch, capsys, tmp_path
):
    summary = tmp_path / "job-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    docker.seconds = {
        case.name: 5.0 * index
        for index, case in enumerate(lane.REQUIRED_CASES)
    }

    # One stack at a time, so no group's phases overlap another's.
    lane.execute("run", docker.state, stacks=1)

    assert docker.evidence()["setup_seconds"] == docker.up_times[0]
    assert docker.evidence()["elapsed_seconds"] == docker.clock
    for group in NAMES:
        recorded = docker.evidence(group)
        assert {
            case["name"]: case["seconds"]
            for case in recorded["checks"]["cases"]
        } == {case.name: docker.seconds[case.name] for case in declared(group)}
        assert recorded["stack_seconds"] == UP_SECONDS + PROBE_SECONDS
        assert recorded["checks_seconds"] > 0
        assert recorded["teardown_seconds"] == DOWN_SECONDS
        phases = ("stack_seconds", "checks_seconds", "teardown_seconds")
        assert recorded["elapsed_seconds"] == sum(map(recorded.get, phases))
    printed = capsys.readouterr().out
    slowest = sorted(docker.seconds, key=docker.seconds.get, reverse=True)
    shown = [printed.index(name) for name in slowest[: lane.SLOWEST]]
    assert shown == sorted(shown)
    assert not any(name in printed for name in slowest[lane.SLOWEST :])
    assert summary.read_text()
    assert summary.read_text() in printed


def test_failed_run_still_reports_the_durations_it_recorded(
    docker, monkeypatch, tmp_path
):
    summary = tmp_path / "job-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    docker.returncodes[LAST] = 1

    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state)

    report = summary.read_text()
    assert all(case.name in report for case in declared(FIRST))
    assert not any(case.name in report for case in declared(LAST))


def test_runtime_code_admission_failure_prevents_service_startup(docker):
    docker.runtime_code_failure = True
    with pytest.raises(lane.LaneError, match="runtime code admission"):
        lane.execute("run", docker.state)
    assert docker.runtime_code_probes == 1
    assert docker.up == []
    assert not docker.processes
    assert docker.evidence()["status"] == "failed"
    docker.assert_clean()


@pytest.mark.parametrize("declaration", ["duplicate", "group name", "empty"])
@pytest.mark.parametrize("command", ["run", "down"])
def test_an_invalid_declaration_touches_no_stack_or_state(
    docker, command, declaration
):
    cases = list(lane.REQUIRED_CASES)
    if declaration == "duplicate":
        # The same case in a second group would run twice.
        cases.append(lane.Case(LAST, cases[0].module, cases[0].name))
    elif declaration == "group name":
        cases[0] = lane.Case("../outside", cases[0].module, cases[0].name)
    else:
        cases = []

    with pytest.raises(lane.LaneError):
        lane.execute(command, docker.state, cases=tuple(cases))

    assert docker.up == docker.down == []
    assert docker.stages == docker.builds == 0
    assert not docker.state.exists()


def test_list_prints_each_group_with_its_cases_in_run_order(
    monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "list"])

    assert lane.main() == 0

    lines = capsys.readouterr().out.splitlines()
    headings = [
        index
        for index, line in enumerate(lines)
        if line.split(" ", 1)[0] in NAMES
    ]
    assert [lines[index].split(" ", 1)[0] for index in headings] == NAMES
    job_of = {
        group: job["name"]
        for job in PARTITION
        for group in job["groups"].split()
    }
    for name, heading in zip(NAMES, headings, strict=True):
        # Each group's heading names its CI lane job.
        assert job_of[name] in lines[heading].split(" ", 1)[1]
        members = declared(name)
        listed = lines[heading + 1 : heading + 1 + len(members)]
        assert [line.strip() for line in listed] == [
            case.selector for case in members
        ]
    selectors = [line.strip() for line in lines if "::" in line]
    assert len(selectors) == len(lane.REQUIRED_CASES)


def test_list_refuses_an_invalid_declaration(monkeypatch, capsys):
    twice = (lane.REQUIRED_CASES[0], lane.REQUIRED_CASES[0])
    monkeypatch.setattr(lane, "REQUIRED_CASES", twice)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "list"])

    assert lane.main() == 1

    assert "::" not in capsys.readouterr().out


def test_a_stack_limit_given_on_the_command_line_bounds_the_run(
    docker, monkeypatch
):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "run", "--stacks", "2", "--state", str(docker.state)],
    )
    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        assert lane.main() == 0
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    assert docker.evidence()["stacks"] == 2
    assert docker.maximum_stacks == min(2, len(NAMES))
    docker.assert_clean()


def test_execute_refuses_a_stack_limit_below_one(docker):
    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state, stacks=0)

    assert docker.up == []
    assert docker.stages == docker.builds == 0
    assert not docker.state.exists()


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_a_stack_limit_below_one_is_refused_before_any_command(
    docker, monkeypatch, value
):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "run", "--stacks", value, "--state", str(docker.state)],
    )
    with pytest.raises(SystemExit) as refused:
        lane.main()
    assert refused.value.code == 2
    assert docker.up == []
    assert docker.stages == 0


def test_group_children_do_not_inherit_archive_or_compose_settings(
    docker, monkeypatch
):
    inherited = {
        "MW_ADMIN_PASS": "fictional-archive-password",
        "YIZKR_INSTANCE_STATE": "fictional-archive-state",
        "COMPOSE_PROJECT_NAME": "fictional-archive-project",
        "COMPOSE_FILE": "fictional-archive-compose.yml",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)

    lane.execute("run", docker.state)

    assert docker.environments
    assert all(
        not inherited.keys() & env.keys() for env in docker.environments
    )
    assert all(p != inherited["COMPOSE_PROJECT_NAME"] for p in docker.up)
    docker.assert_clean()


@pytest.mark.parametrize("group", NAMES)
@pytest.mark.parametrize("failure", ["exit", "missing", "skipped", "wrong"])
def test_a_failed_or_invalid_group_stops_its_running_siblings(
    docker, failure, group
):
    for name in NAMES:
        if name != group:
            docker.returncodes[name] = None
    if failure == "exit":
        docker.returncodes[group] = 1
    elif failure == "missing":
        docker.reports[group] = None
    elif failure == "skipped":
        docker.reports[group] = [
            (*case.result, "skipped" if index == 0 else None)
            for index, case in enumerate(declared(group))
        ]
    else:
        other = LAST if group != LAST else FIRST
        docker.reports[group] = passing(declared(other))

    with pytest.raises((lane.LaneError, subprocess.CalledProcessError)):
        lane.execute("run", docker.state, stacks=len(NAMES))

    siblings = [p for p in docker.processes.values() if p.group != group]
    assert len(siblings) == len(NAMES) - 1
    assert all(p.name in docker.stopped for p in siblings)
    assert not any(p.completed for p in siblings)
    assert docker.evidence()["status"] == "failed"
    assert (docker.state / group / "tests.log").exists()
    docker.assert_clean()


def test_cleanup_kills_a_compose_child_that_ignores_termination(docker):
    docker.returncodes.update({FIRST: 1, LAST: None})
    docker.stubborn.add(LAST)
    with pytest.raises(lane.LaneError):
        lane.execute("run", docker.state, stacks=len(NAMES))

    sibling = next(p for p in docker.processes.values() if p.group == LAST)
    assert sibling.terminated and sibling.killed
    docker.assert_clean()


@pytest.mark.parametrize("interruption", ["keyboard", "term"])
def test_interruption_stops_children_and_cleans_every_project(
    docker, monkeypatch, interruption
):
    docker.interrupt = interruption
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "run", "--state", str(docker.state)]
    )
    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        assert lane.main() == 1
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    running = min(len(NAMES), lane.DEFAULT_STACKS)
    assert len(docker.processes) == running
    assert len(set(docker.stopped)) == running
    assert docker.evidence()["status"] == "failed"
    docker.assert_clean()


@pytest.mark.parametrize("setup_failure", ["stage", *NAMES])
@pytest.mark.parametrize("diagnostic_failure", ["open", "timeout"])
def test_failed_setup_cleans_every_project_even_when_diagnostics_fail(
    docker, monkeypatch, diagnostic_failure, setup_failure
):
    for folder in [docker.state, *(docker.state / n for n in NAMES)]:
        put(folder, "evidence.json", '{"status": "passed", "revision": "old"}')
        put(folder, "results.xml", "old successful result")
    docker.stage_failure = setup_failure == "stage"
    docker.setup_failure = setup_failure
    docker.log_failure = FIRST if diagnostic_failure == "timeout" else None
    original_open = Path.open

    def fail_log_open(path, *args, **kwargs):
        if path == docker.state / FIRST / "services.log":
            raise PermissionError("fictional log unavailable")
        return original_open(path, *args, **kwargs)

    if diagnostic_failure == "open":
        monkeypatch.setattr(Path, "open", fail_log_open)
    with pytest.raises((lane.LaneError, subprocess.CalledProcessError)):
        lane.execute("run", docker.state, stacks=len(NAMES))

    assert {docker.group(p) for p in docker.down} >= set(NAMES)
    assert docker.evidence()["status"] == "failed"
    assert docker.evidence()["revision"] == "fixture-revision"
    assert docker.evidence(FIRST)["diagnostics_error"]
    assert not (docker.state / "results.xml").exists()
    assert not any((docker.state / n / "results.xml").exists() for n in NAMES)
    docker.assert_clean()


@pytest.mark.parametrize("group", NAMES)
def test_guard_probe_failure_prevents_that_groups_checks_and_cleans_projects(
    docker, group
):
    docker.guard_probe_failure = group
    with pytest.raises(lane.LaneError, match="mutation guard"):
        lane.execute("run", docker.state, stacks=len(NAMES))
    assert docker.evidence()["status"] == "failed"
    assert group not in {p.group for p in docker.processes.values()}
    assert all(p.name in docker.stopped for p in docker.processes.values())
    assert not (docker.state / "results.xml").exists()
    docker.assert_clean()


@pytest.mark.parametrize("group", NAMES)
def test_one_group_cleanup_error_does_not_leave_its_siblings_running(
    docker, group
):
    docker.cleanup_failure = group
    with pytest.raises(lane.LaneError, match="teardown"):
        lane.execute("run", docker.state, stacks=len(NAMES))

    assert {docker.group(p) for p in docker.active} == {group}
    assert docker.evidence()["status"] == "failed"
    assert docker.evidence()["teardown"] == "failed"
    assert all(
        docker.evidence(n)["teardown"] == "passed" for n in NAMES if n != group
    )
    assert (docker.state / "instance.json").exists()

    failed = docker.evidence(group)
    assert failed["cleanup_error"]
    # A previous attempt can also have failed to reap its Compose child.
    failed["process_cleanup_error"] = "fictional previous reap failure"
    put(docker.state / group, "evidence.json", json.dumps(failed))
    docker.cleanup_failure = None
    lane.execute("down", docker.state)

    docker.assert_clean()
    assert docker.evidence()["status"] == "failed"
    assert docker.evidence()["revision"] == "fixture-revision"
    for name in NAMES:
        recovered = docker.evidence(name)
        assert recovered["teardown"] == "passed"
        assert "cleanup_error" not in recovered
        assert "process_cleanup_error" not in recovered


@pytest.mark.parametrize("group", NAMES)
@pytest.mark.parametrize("command", ["run", "down"])
def test_leftover_group_volume_fails_lane_and_keeps_recovery_marker(
    docker, command, group
):
    put(docker.state, "instance.json", '{"status": "interrupted"}')
    docker.leftovers[group, "volume"] = 1
    with pytest.raises(lane.LaneError, match="teardown|resources remain"):
        lane.execute(command, docker.state)

    assert (docker.state / "instance.json").exists()
    assert {docker.group(p) for p in docker.down} >= set(NAMES)
    if command == "run":
        assert docker.evidence()["status"] == "failed"
        assert docker.evidence()["teardown"] == "failed"


def test_recovery_keeps_the_service_logs_a_run_captured(docker):
    lane.execute("run", docker.state)
    captured = {
        name: (docker.state / name / "services.log").read_text()
        for name in NAMES
    }
    assert all(captured.values())

    # CI's recovery step runs after every lane, its stacks already gone.
    lane.execute("down", docker.state)

    for name in NAMES:
        log = docker.state / name / "services.log"
        assert log.read_text() == captured[name]
    docker.assert_clean()


@pytest.mark.parametrize(
    "argv", [("run", "--wait-for-lock", "5"), ("down", "--hand-off")]
)
def test_only_recovery_waits_for_the_lock_and_only_a_run_hands_off(
    docker, monkeypatch, argv
):
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), *argv, "--state", str(docker.state)]
    )
    with pytest.raises(SystemExit) as refused:
        lane.main()
    assert refused.value.code == 2
    assert docker.up == docker.down == []
    assert not docker.state.exists()


def test_down_recovers_every_group_and_legacy_without_staging_sources(
    docker, monkeypatch
):
    def invalid_source(*args):
        pytest.fail("cleanup tried to stage invalid application sources")

    monkeypatch.setattr(lane, "stage_context", invalid_source)
    lane.execute("down", docker.state)
    # A hard kill leaves projects and a marker but no live Python process.
    docker.active.update(docker.down)
    docker.down.clear()
    put(docker.state, "instance.json", '{"status": "interrupted"}')
    lane.execute("down", docker.state)
    assert {docker.group(p) for p in docker.down} == {*NAMES, "legacy"}
    assert docker.active == set()
    assert not (docker.state / "instance.json").exists()


def test_down_removes_projects_even_when_evidence_is_not_an_object(docker):
    lane.execute("down", docker.state)
    docker.active.update(docker.down)
    put(docker.state, "evidence.json", "[]")
    for index, name in enumerate(NAMES):
        put(docker.state / name, "evidence.json", ("null", "false")[index % 2])
    put(docker.state, "instance.json", '{"status": "interrupted"}')

    lane.execute("down", docker.state)

    docker.assert_clean()


def test_distinct_state_directories_control_disjoint_projects(
    docker, tmp_path
):
    def projects(state):
        start = len(docker.down)
        lane.execute("down", state)
        return set(docker.down[start:])

    first = projects(tmp_path / "first-lane")
    second = projects(tmp_path / "second-lane")
    again = projects(tmp_path / "first-lane")
    assert first == again
    assert first.isdisjoint(second)
    assert all(
        project.startswith("yizkr-fictional-") for project in first | second
    )


def test_measurement_cases_run_apart_from_the_required_lane():
    measured = lane.case_groups(lane.MEASUREMENT_CASES)
    lane.check_declaration(lane.MEASUREMENT_CASES)
    lane.check_declaration(lane.REQUIRED_CASES + lane.MEASUREMENT_CASES)
    assert measured.keys().isdisjoint(lane.GROUPS)
    required = {case.result for case in lane.REQUIRED_CASES}
    assert required.isdisjoint(c.result for c in lane.MEASUREMENT_CASES)


def launch(monkeypatch, *argv: str) -> int:
    """The launcher's exit status for `argv`, its SIGTERM handler kept."""
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), *argv])
    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        return lane.main()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


def record_reports(docker, monkeypatch) -> None:
    """Give each group's copied results a suite property, where pytest's
    `record_testsuite_property` puts a measurement case's report."""
    copy = docker.run

    def run(args, **kwargs):
        done = copy(args, **kwargs)
        if "cp" in args and not done.returncode:
            tree = ET.parse(args[-1])
            listed = ET.Element("properties")
            ET.SubElement(
                listed, "property", name="fictional_cost", value='{"n": 1}'
            )
            tree.getroot().find("testsuite").insert(0, listed)
            tree.write(args[-1])
        return done

    monkeypatch.setattr(lane, "run", run)


def test_measure_runs_only_its_cases_and_writes_their_reports(
    docker, monkeypatch
):
    record_reports(docker, monkeypatch)
    assert (
        launch(monkeypatch, "run", "--measure", "--state", str(docker.state))
        == 0
    )

    measured = list(lane.case_groups(lane.MEASUREMENT_CASES))
    assert [docker.group(project) for project in docker.up] == measured
    observed = lane.verify_results(
        docker.state / "results.xml", lane.MEASUREMENT_CASES
    )
    assert ran(observed) == [case.result for case in lane.MEASUREMENT_CASES]
    report = json.loads((docker.state / "fictional_cost.json").read_text())
    assert report == {"n": 1}
    docker.assert_clean()


def test_a_measurement_without_its_report_fails_after_cleaning_up(
    docker, monkeypatch
):
    assert (
        launch(monkeypatch, "run", "--measure", "--state", str(docker.state))
        == 1
    )

    # The cases passed; the run fails for the report they did not record.
    assert docker.evidence()["status"] == "passed"
    docker.assert_clean()


def test_down_recovers_the_measurement_groups_too(docker, monkeypatch):
    assert launch(monkeypatch, "down", "--state", str(docker.state)) == 0

    measured = lane.case_groups(lane.MEASUREMENT_CASES)
    assert {docker.group(p) for p in docker.down} == {
        *NAMES,
        *measured,
        "legacy",
    }
    assert docker.active == set()


@pytest.mark.parametrize("measure", [False, True])
def test_each_mode_reports_its_own_groups_and_removes_the_others_stacks(
    docker, monkeypatch, measure
):
    own, other = lane.REQUIRED_CASES, lane.MEASUREMENT_CASES
    flags = ("--state", str(docker.state))
    if measure:
        own, other = other, own
        flags = ("--measure", *flags)
        record_reports(docker, monkeypatch)
    assert launch(monkeypatch, "down", *flags) == 0
    # A hard-killed run of the other mode left its stacks on this state.
    names = lane.case_groups(other)
    left = {p for p in docker.down if docker.group(p) in names}
    assert left
    docker.active |= left
    docker.down.clear()

    assert launch(monkeypatch, "run", *flags) == 0
    docker.assert_clean()
    assert left <= set(docker.down)
    groups = list(lane.case_groups(own))
    assert [docker.group(project) for project in docker.up] == groups
    assert list(docker.evidence()["groups"]) == groups
    assert ("--measure" in docker.evidence()["command"]) is measure

    assert launch(monkeypatch, "down", *flags) == 0
    evidence = docker.evidence()
    assert list(evidence["groups"]) == groups
    assert evidence["status"] == "passed"
    assert all(g["status"] == "passed" for g in evidence["groups"].values())
    folders = {path.name for path in docker.state.iterdir() if path.is_dir()}
    assert folders == set(groups)


def exit_status(monkeypatch, *argv: str) -> int:
    """The launcher's exit status, a refusal of its arguments included."""
    try:
        return launch(monkeypatch, *argv)
    except SystemExit as refused:
        return refused.code


def listed_jobs(monkeypatch, capsys) -> list[dict]:
    """The lane jobs `list --json` prints for CI's matrix."""
    capsys.readouterr()
    assert launch(monkeypatch, "list", "--json") == 0
    (line,) = capsys.readouterr().out.splitlines()
    return json.loads(line)["include"]


def test_ci_lane_jobs_run_every_declared_group_exactly_once(
    monkeypatch, capsys
):
    jobs = listed_jobs(monkeypatch, capsys)

    placed = [group for job in jobs for group in job["groups"].split()]
    assert sorted(placed) == sorted(NAMES)
    names = [job["name"] for job in jobs]
    assert len(set(names)) == len(names)
    assert all(lane.GROUP_NAME.fullmatch(name) for name in names)
    assert all(job["stacks"] >= 1 for job in jobs)
    # CI still runs concurrent stacks and a group that waits for one.
    assert any(len(job["groups"].split()) > job["stacks"] >= 2 for job in jobs)


# Each kind of partition the launcher refuses, made from the declared one
# with that fault alone.
PARTITION_FAULTS = [
    "group left out",
    "group twice in a job",
    "group in two jobs",
    "undeclared group",
    "no stack",
    "job name repeated",
    "job name invalid",
    "job without groups",
    "no job with a waiting group",
]


def faulty_partition(fault: str) -> tuple:
    """The declared lane jobs with the one fault `fault`."""
    jobs = list(lane.CI_JOBS)
    waiting = next(job for job in jobs if len(job.groups) > job.stacks >= 2)
    index = next(i for i, job in enumerate(jobs) if job != waiting)
    other = jobs[index]
    if fault == "group left out":
        del jobs[index]
    elif fault == "group twice in a job":
        jobs[index] = other._replace(groups=(*other.groups, other.groups[0]))
    elif fault == "group in two jobs":
        jobs[index] = other._replace(groups=(*other.groups, waiting.groups[0]))
    elif fault == "undeclared group":
        jobs[index] = other._replace(groups=(*other.groups, "undeclared"))
    elif fault == "no stack":
        jobs[index] = other._replace(stacks=0)
    elif fault == "job name repeated":
        jobs[index] = other._replace(name=waiting.name)
    elif fault == "job name invalid":
        jobs[index] = other._replace(name="Not a name")
    elif fault == "job without groups":
        jobs.append(lane.LaneJob("no-groups", (), 1))
    else:
        jobs = [
            job._replace(stacks=max(job.stacks, len(job.groups)))
            for job in jobs
        ]
    return tuple(jobs)


@pytest.mark.parametrize("fault", PARTITION_FAULTS)
@pytest.mark.parametrize("command", [("list", "--json"), ("list",), ("run",)])
def test_a_faulty_partition_is_refused_before_any_docker_command(
    docker, monkeypatch, capsys, command, fault
):
    monkeypatch.setattr(lane, "CI_JOBS", faulty_partition(fault))
    state = ("--state", str(docker.state)) if command == ("run",) else ()

    assert launch(monkeypatch, *command, *state) == 1

    printed = capsys.readouterr().out
    assert "{" not in printed and "::" not in printed
    assert docker.up == docker.down == []
    assert docker.stages == docker.builds == 0
    assert not docker.state.exists()


def test_a_selection_runs_only_its_groups_in_declaration_order(
    docker, monkeypatch
):
    # Named out of their declared order.
    chosen = [NAMES[-1], NAMES[1]]
    ordered = [name for name in NAMES if name in chosen]
    flags = [arg for name in chosen for arg in ("--group", name)]

    assert (
        launch(monkeypatch, "run", *flags, "--state", str(docker.state)) == 0
    )

    assert [docker.group(project) for project in docker.up] == ordered
    evidence = docker.evidence()
    assert evidence["selected_groups"] == ordered
    assert evidence["complete_lane"] is False
    assert list(evidence["groups"]) == ordered
    cases = tuple(case for case in lane.REQUIRED_CASES if case.group in chosen)
    observed = lane.verify_results(docker.state / "results.xml", cases)
    assert ran(evidence["checks"]) == ran(observed)
    # Every other project of this state was torn down, as cleanup only.
    measured = lane.case_groups(lane.MEASUREMENT_CASES)
    torn_down = {docker.group(project) for project in docker.down}
    assert torn_down == {*NAMES, *measured, "legacy"}
    folders = {path.name for path in docker.state.iterdir() if path.is_dir()}
    assert folders == set(chosen)
    docker.assert_clean()


def test_a_run_of_every_group_records_the_complete_lane(docker, monkeypatch):
    assert launch(monkeypatch, "run", "--state", str(docker.state)) == 0

    assert docker.evidence()["selected_groups"] == NAMES
    assert docker.evidence()["complete_lane"] is True


def test_a_selection_removes_and_counts_an_unselected_groups_leftovers(
    docker, monkeypatch
):
    flags = ("--group", FIRST, "--state", str(docker.state))
    # A hard-killed earlier run left every project of this state.
    lane.execute("down", docker.state)
    docker.active.update(docker.down)
    docker.down.clear()

    assert launch(monkeypatch, "run", *flags) == 0
    assert LAST in {docker.group(project) for project in docker.down}
    docker.assert_clean()

    # A volume no teardown removes fails the next run, and is counted.
    docker.leftovers[LAST, "volume"] = 1
    assert launch(monkeypatch, "run", *flags) == 1
    evidence = docker.evidence()
    assert evidence["teardown"] == "failed"
    assert evidence["remaining_resources"]["volume"] == 1
    assert list(evidence["groups"]) == [FIRST]


def test_down_of_a_selection_reports_it_and_removes_every_project(
    docker, monkeypatch
):
    flags = ("--group", LAST, "--state", str(docker.state))
    assert launch(monkeypatch, "run", *flags) == 0
    docker.down.clear()

    assert launch(monkeypatch, "down", *flags) == 0

    evidence = docker.evidence()
    assert list(evidence["groups"]) == evidence["selected_groups"] == [LAST]
    assert evidence["status"] == evidence["teardown"] == "passed"
    measured = lane.case_groups(lane.MEASUREMENT_CASES)
    torn_down = {docker.group(project) for project in docker.down}
    assert torn_down == {*NAMES, *measured, "legacy"}
    docker.assert_clean()


@pytest.mark.parametrize(
    "argv",
    [
        ("run", "--group", "undeclared"),
        ("down", "--group", "undeclared"),
        ("run", "--group", FIRST, "--group", FIRST),
        ("run", "--measure", "--group", MEASURED),
        ("down", "--measure", "--group", MEASURED),
        ("list", "--group", FIRST),
        ("list", "--json", "--group", FIRST),
        ("verify", "--group", FIRST),
    ],
)
def test_a_group_selection_is_refused_before_any_docker_command(
    docker, monkeypatch, argv
):
    if argv[0] == "verify":
        where = (
            *("--revision", "fixture-revision"),
            *("--output", str(docker.state / "aggregate")),
            str(docker.state / "job"),
        )
    elif argv[0] == "list":
        where = ()
    else:
        where = ("--state", str(docker.state))

    assert exit_status(monkeypatch, *argv, *where) != 0

    assert docker.up == docker.down == []
    assert docker.stages == docker.builds == 0
    assert not docker.state.exists()


@pytest.mark.parametrize("in_actions", [True, False])
def test_a_run_records_its_ci_run_and_attempt_only_when_actions_sets_them(
    docker, monkeypatch, in_actions
):
    for name, value in (
        ("GITHUB_RUN_ID", "4242"),
        ("GITHUB_RUN_ATTEMPT", "2"),
    ):
        if in_actions:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)

    lane.execute("run", docker.state)

    evidence = docker.evidence()
    recorded = {
        key: evidence[key]
        for key in ("github_run_id", "github_run_attempt")
        if key in evidence
    }
    if in_actions:
        assert recorded == {"github_run_id": "4242", "github_run_attempt": "2"}
    else:
        assert recorded == {}


@pytest.mark.parametrize(
    "output, recorded",
    [
        (BUILD_OUTPUT, {"fictional/base:1": BASE_DIGEST}),
        # BuildKit's plain progress can repeat a step's line.
        (BUILD_OUTPUT * 2, {"fictional/base:1": BASE_DIGEST}),
        ("", {}),
        ("#5 [stage-0 1/8] FROM fictional/base:1\n", {}),
        (
            BUILD_OUTPUT
            + BUILD_OUTPUT.replace(BASE_DIGEST, "sha256:" + "c" * 64),
            {},
        ),
    ],
    ids=["named", "repeated", "silent", "undigested", "two digests"],
)
def test_a_run_records_the_base_image_digest_its_build_names(
    docker, output, recorded
):
    docker.build_output = output

    # An absent digest is recorded as such and fails no run.
    lane.execute("run", docker.state)

    assert docker.evidence()["status"] == "passed"
    assert docker.evidence()["base_images"] == recorded
    for name in NAMES:
        assert docker.evidence(name)["base_images"] == recorded


def lane_evidence(root: Path, jobs=None, attempts=(), stacks=None) -> dict:
    """Each lane job's evidence folder by its name, as a CI run's jobs
    upload them: the launcher runs and recovers each job's groups on a fake
    Docker, in Actions run 4242 at the attempt `attempts` gives the job, by
    default 1. Each job's build makes its own test image."""
    jobs = PARTITION if jobs is None else jobs
    attempts = dict(attempts)
    folders = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        patch.setenv("GITHUB_RUN_ID", "4242")
        for index, job in enumerate(jobs):
            folder = root / f"fictional-integration-evidence-{job['name']}"
            groups = job["groups"].split()
            attempt = str(attempts.get(job["name"], 1))
            patch.setenv("GITHUB_RUN_ATTEMPT", attempt)
            Docker(patch, folder).test_image_id = f"sha256:{index:064x}"
            limit = job["stacks"] if stacks is None else stacks
            lane.execute("run", folder, stacks=limit, select=groups)
            lane.execute("down", folder, select=groups)
            folders[job["name"]] = folder
    return folders


def verify(monkeypatch, folders, output, *flags, revision="fixture-revision"):
    """`verify`'s exit status for the evidence `folders` hold."""
    return exit_status(
        monkeypatch,
        "verify",
        *("--revision", revision, "--output", str(output)),
        *flags,
        *map(str, folders),
    )


@pytest.mark.parametrize("run", ["one attempt", "two attempts", "manual"])
def test_verify_passes_consistent_evidence_of_every_lane_job(
    monkeypatch, tmp_path, run
):
    partition = PARTITION
    attempts, stacks, flags = {}, None, ()
    if run == "two attempts":
        # One job was re-run alone.
        attempts = {partition[0]["name"]: 2}
    elif run == "manual":
        # A manual run's lane_stacks replaced every job's own limit.
        stacks, flags = 3, ("--stacks", "3")
    folders = lane_evidence(
        tmp_path / "jobs", attempts=attempts, stacks=stacks
    )
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    output = tmp_path / "aggregate"

    assert verify(monkeypatch, folders.values(), output, *flags) == 0

    evidence = json.loads((output / "evidence.json").read_text())
    assert evidence["status"] == "passed"
    assert evidence["complete_lane"] is True
    assert evidence["revision"] == "fixture-revision"
    assert evidence["github_run_id"] == "4242"
    assert evidence["base_images"] == {"fictional/base:1": BASE_DIGEST}
    # Every job built its own test image; the servers' images agree.
    assert evidence["images"] == SERVER_IMAGES
    assert list(evidence["groups"]) == NAMES
    assert list(evidence["jobs"]) == [job["name"] for job in partition]
    for job in partition:
        recorded = evidence["jobs"][job["name"]]
        assert recorded["groups"] == job["groups"].split()
        assert recorded["github_run_attempt"] == str(
            attempts.get(job["name"], 1)
        )
    observed = lane.verify_results(output / "results.xml")
    assert set(ran(observed)) == {case.result for case in lane.REQUIRED_CASES}
    report = (output / "timings.md").read_text()
    assert report in summary.read_text()
    assert all(job["name"] in report for job in partition)


def edit(folder: Path, change, group=None) -> None:
    """Apply `change` to a lane job's evidence, or to one group's in it."""
    path = folder / "evidence.json"
    evidence = json.loads(path.read_text())
    change(evidence if group is None else evidence["groups"][group])
    path.write_text(json.dumps(evidence))


def setting(key: str, value):
    """A change that sets `key` of a record to `value`."""

    def change(record):
        record[key] = value

    return change


def edit_all(folder: Path, key: str, value) -> None:
    """Set `key` in a lane job's evidence and in each of its groups'."""

    def change(evidence):
        for record in (evidence, *evidence["groups"].values()):
            record[key] = value

    edit(folder, change)


# Each condition `verify` checks, each failing alone in one job's evidence.
VERIFY_FAULTS = [
    "a job's evidence missing",
    "a job's evidence twice",
    "groups of no job",
    "another stack limit",
    "not the manual run's limit",
    "groups other than its selection",
    "job failed",
    "job not torn down",
    "job resources remain",
    "job tested a changed tree",
    "job admitted an edit",
    "group failed",
    "group not torn down",
    "group resources remain",
    "group tested a changed tree",
    "group admitted an edit",
    "another revision expected",
    "another revision recorded",
    "another source hash",
    "another runtime snapshot",
    "another run",
    "base digest absent",
    "another base digest",
    "an image missing",
    "an image more",
    "another image",
    "results missing",
    "a case skipped",
    "a case unexpected",
    "a case in another group's results",
]


def faulty_evidence(fault: str, root: Path):
    """Evidence folders of a CI run's lane jobs with the one fault `fault`,
    and the flags and revision that `verify` is given."""
    partition = list(PARTITION)
    waiting = waiting_job()
    flags, revision = (), "fixture-revision"
    if fault == "groups of no job":
        one, two = [job for job in partition if job["stacks"] == 1][:2]
        partition = [job for job in partition if job not in (one, two)]
        merged = f"{one['groups']} {two['groups']}"
        partition.append({"name": "merged", "groups": merged, "stacks": 1})
    elif fault == "another stack limit":
        partition = [
            {**job, "stacks": job["stacks"] + 1} if job == waiting else job
            for job in partition
        ]
    folders = lane_evidence(root, partition)
    target = folders.get(waiting["name"])
    group = waiting["groups"].split()[-1]
    other = next(job for job in partition if job != waiting)
    statuses = {
        "failed": ("status", "failed"),
        "not torn down": ("teardown", "failed"),
        "resources remain": ("remaining_resources", {"volume": 1}),
        "tested a changed tree": ("dirty", True),
        "admitted an edit": ("dirty_code_refused", False),
    }
    for kind, (key, value) in statuses.items():
        if fault in (f"job {kind}", f"group {kind}"):
            where = group if fault.startswith("group") else None
            edit(target, setting(key, value), where)
    junit = target / group / "results.xml"
    if fault == "a job's evidence missing":
        del folders[other["name"]]
    elif fault == "a job's evidence twice":
        folders["copy"] = root / "copy"
        shutil.copytree(target, folders["copy"])
    elif fault == "not the manual run's limit":
        flags = ("--stacks", "3")
    elif fault == "groups other than its selection":
        edit(target, lambda evidence: evidence["groups"].pop(group))
    elif fault == "another revision expected":
        revision = "another-revision"
    elif fault == "another revision recorded":
        edit(target, lambda evidence: evidence.update(revision="another"))
    elif fault == "another source hash":
        edit_all(target, "source_sha256", "another-source-hash")
    elif fault == "another runtime snapshot":
        edit_all(target, "runtime_snapshot_commit", "e" * 40)
    elif fault == "another run":
        edit(target, lambda evidence: evidence.update(github_run_id="4243"))
    elif fault == "base digest absent":
        # No build named it, so the jobs agree on its absence.
        for folder in folders.values():
            edit_all(folder, "base_images", {})
    elif fault == "another base digest":
        edit_all(
            target, "base_images", {"fictional/base:1": "sha256:" + "c" * 64}
        )
    elif fault == "an image missing":
        edit(target, lambda record: record["images"].pop(0), group)
    elif fault == "an image more":
        line = "fictional/extra:1 sha256:" + "4" * 64
        edit(target, lambda record: record["images"].append(line), group)
    elif fault == "another image":
        reference = next(iter(SERVER_IMAGES))
        line = f"{reference} sha256:" + "5" * 64

        def replace(record):
            record["images"] = [
                line if image.startswith(f"{reference} ") else image
                for image in record["images"]
            ]

        edit(target, replace, group)
    elif fault == "results missing":
        junit.unlink()
    elif fault == "a case skipped":
        outcomes = [
            (*case.result, "skipped" if index == 0 else None)
            for index, case in enumerate(declared(group))
        ]
        results(junit, outcomes)
    elif fault == "a case unexpected":
        extra = ("fictional.extra", "test_not_required", None)
        results(junit, [*passing(declared(group)), extra])
    elif fault == "a case in another group's results":
        # The union stays complete; one group's results hold another's case.
        moved = declared(other["groups"].split()[0])[0]
        results(junit, [*passing(declared(group)), (*moved.result, None)])
        kept = [case for case in declared(moved.group) if case != moved]
        results(
            folders[other["name"]] / moved.group / "results.xml", passing(kept)
        )
    return list(folders.values()), flags, revision


@pytest.mark.parametrize("fault", VERIFY_FAULTS)
def test_verify_refuses_evidence_with_any_one_fault(
    monkeypatch, tmp_path, fault
):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    folders, flags, revision = faulty_evidence(fault, tmp_path / "jobs")
    output = tmp_path / "aggregate"
    # An earlier verification's pass does not survive a refusal.
    put(output, "evidence.json", '{"status": "passed"}')
    put(output, "results.xml", "earlier results")

    status = verify(monkeypatch, folders, output, *flags, revision=revision)

    assert status == 1
    evidence = json.loads((output / "evidence.json").read_text())
    assert evidence["status"] == "failed"
    assert not (output / "results.xml").exists()


# Process-level checks run the real hierarchy: CI's step scripts under
# `bash -e`, make and the launcher, with a fake Docker CLI first on PATH.
# On Linux, actions/runner signals only a cancelled step's own process:
# SIGINT, then SIGTERM if it lives 7.5 s on, then SIGKILL if it lives 2.5 s
# more, and it kills nothing else before the job ends.
LANE_STEP = "Required real writer/query checks"
RECOVERY_STEP = "Recover interrupted fictional stack"
VERIFY_STEP = "Verify the lane jobs' evidence together"
TIMES_STEP = "Report the lane jobs' times"
# CI's matrix of lane jobs, and the aggregate that verifies them together.
LANE_JOB, AGGREGATE_JOB = "fictional-lane", "fictional-integration"
# The group stacks live at once when a default run's checks have started.
LIVE = min(len(NAMES), lane.DEFAULT_STACKS)

# The fake keeps its state in files under DOCKER_CONFIG, one of the few
# variables the launcher passes to Docker: one per project whose stack is
# up, one per checks container. It logs each call with its parent, the
# launcher that made it, and writes to the events FIFO after each change,
# so that the test can wait for a cue rather than for time. A check runs
# until its container is stopped or removed, or fails once a fail-check
# file appears; a removal waits while a hold-down file exists; neither
# waits longer than LIMIT seconds.
FAKE_DOCKER = """\
import fcntl
import json
import os
import sys
import time

control = os.environ["DOCKER_CONFIG"]
args = sys.argv[1:]


def path(*parts):
    return os.path.join(control, *parts)


def notify():
    try:
        events = os.open(path("events"), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return
    try:
        os.write(events, b".")
    except OSError:
        pass
    finally:
        os.close(events)


# Held until this process is about to end, so the test can tell a survivor.
alive = os.open(path("alive", str(os.getpid())), os.O_CREAT | os.O_WRONLY)
fcntl.flock(alive, fcntl.LOCK_EX)


def others_alive():
    count = 0
    for name in os.listdir(path("alive")):
        if name != str(os.getpid()):
            other = os.open(path("alive", name), os.O_WRONLY)
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                count += 1
            finally:
                os.close(other)
    return count


def exists(*parts):
    return os.path.exists(path(*parts))


def write(text, *parts):
    with open(path(*parts), "w") as stream:
        stream.write(text)
    notify()


def running(project):
    try:
        with open(path("checks", project)) as stream:
            return stream.read() == "running"
    except FileNotFoundError:
        return False


# Whether this check takes the one failure fail-check asks for.
def failed(project):
    try:
        os.unlink(path("fail-check"))
    except FileNotFoundError:
        return False
    write("exited", "checks", project)
    return True


def until(condition):
    deadline = time.monotonic() + LIMIT
    while not condition():
        if time.monotonic() > deadline:
            sys.exit(98)
        time.sleep(0.01)


call = {"parent": os.getppid(), "args": args}
if "compose" in args:
    project = args[args.index("--project-name") + 1]
    rest = args[args.index("--file") + 2 :]
    verb = [arg for arg in rest if arg[0] != "-" and arg != "test"][0]
    call.update(project=project, verb=verb)
    if verb == "down":
        call["others"] = others_alive()
        call["removes"] = exists("up", project) or exists("checks", project)
elif args[1] == "stop":
    call.update(project=args[-1].removesuffix("-checks"), verb="stop")
elif args[2:3] == ["ls"]:
    filtered = args[args.index("--filter") + 1].rsplit("=", 1)[1]
    call.update(project=filtered, verb="ls")
else:
    call.update(verb=args[1])
with open(path("calls.jsonl"), "a") as log:
    log.write(json.dumps(call) + "\\n")
notify()

code = 0
verb, project = call["verb"], call.get("project")
if verb == "info":
    print(json.dumps({"ServerVersion": "fake", "NCPU": 4, "MemTotal": 1}))
elif verb == "up":
    write("", "up", project)
elif verb == "exec":
    print(json.dumps({
        "protocol": "yizkr-mutation-guard-v1",
        "request_drain": True,
        "shutdown_drain": True,
        "restart": True,
        "stale_capability": True,
        "invalid_state": True,
        "database_drain": True,
    }))
elif verb == "run" and "-c" in args:
    write("", "up", project)
    print(json.dumps({
        "runtime_snapshot_kind": "fictional-source-snapshot",
        "runtime_snapshot_commit": "f" * 40,
        "dirty_code_refused": True,
    }))
elif verb == "run":
    print(f"fictional checks of {project} started", flush=True)
    write("running", "checks", project)
    until(lambda: not running(project) or failed(project))
    code = 1
elif verb == "stop":
    if exists("checks", project):
        write("stopped", "checks", project)
elif verb == "logs":
    if exists("up", project):
        print(f"fictional service log of {project}")
elif verb == "down":
    if exists("hold-down"):
        write(project, "held", str(os.getpid()))
        until(lambda: not exists("hold-down"))
    for kind in ("up", "checks"):
        if exists(kind, project):
            os.unlink(path(kind, project))
elif verb == "ls":
    up = exists("up", project)
    count = {
        "container": 3 * up + exists("checks", project),
        "volume": up,
        "network": up,
    }[args[1]]
    print("fictional-id\\n" * count, end="")
elif verb == "cp":
    code = 1
elif verb != "build":
    code = 97
sys.stdout.flush()
os.close(alive)
notify()
sys.exit(code)
"""

# Holds the lane's lock, as a live invocation would, until stdin closes.
HOLD_LOCK = """\
import fcntl
import sys

lock = open(sys.argv[1], "a+")
fcntl.flock(lock, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


def ci_job(job: str) -> dict:
    workflow = yaml.safe_load(
        (SCRIPT.parents[1] / ".github/workflows/ci.yml").read_text()
    )
    return workflow["jobs"][job]


def ci_step(name: str, job: str = LANE_JOB) -> dict:
    """A step of a CI job, by its name."""
    return next(s for s in ci_job(job)["steps"] if s.get("name") == name)


EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")


def resolved(env: dict, values: dict[str, str]) -> dict[str, str]:
    """A workflow `env` as a step sees it: a value that is an expression
    takes the value `values` gives that expression."""
    seen = {}
    for name, value in env.items():
        value = str(value)
        if found := EXPRESSION.fullmatch(value):
            assert found.group(1) in values, f"{name} needs {found.group(1)}"
            value = values[found.group(1)]
        assert "${{" not in value, f"{name} holds an unresolved expression"
        seen[name] = value
    return seen


def ci_env(job: str, step: str, values: dict, **paths: str) -> dict:
    """The variables a CI step's script sees from its job's `env` and its
    own, each expression's value from `values`, and the paths a test gives
    in place of the workflow's, by their names there."""
    env = {
        **resolved(ci_job(job).get("env", {}), values),
        **resolved(ci_step(step, job).get("env", {}), values),
    }
    assert paths.keys() <= env.keys(), "the workflow has no such variable"
    return {**env, **paths}


def waiting_job() -> dict:
    """A lane job that runs more groups than its stack limit, at two or
    more, so that several stacks are live while a group waits."""
    return next(
        job
        for job in PARTITION
        if len(job["groups"].split()) > job["stacks"] >= 2
    )


def matrix_values(job: dict, lane_stacks: str = "") -> dict[str, str]:
    """The expressions a lane job's steps meet, for `job` of the matrix."""
    return {
        **{f"matrix.{key}": str(value) for key, value in job.items()},
        "inputs.lane_stacks": lane_stacks,
    }


class Launch:
    """A started process and everything written to its output pipe."""

    def __init__(self, process: subprocess.Popen, wake):
        self.process = process
        self.chunks = []
        self.wake = wake
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for chunk in iter(lambda: self.process.stdout.read1(4096), b""):
            self.chunks.append(chunk)
            self.wake()
        self.wake()

    def text(self) -> str:
        return b"".join(self.chunks).decode()

    def closed(self) -> bool:
        """Whether every process holding the pipe has exited: the launcher
        and make inherit it, whatever kills the step's own process."""
        self.reader.join(timeout=HANG_GUARD)
        return not self.reader.is_alive()


class Host:
    """A checkout's lane on a fake Docker, and each process it started."""

    def __init__(self, checkout: Path, root: Path):
        self.checkout, self.root = checkout, root
        self.state = root / "lane"
        self.control = root / "docker"
        for folder in ("alive", "up", "checks", "held"):
            (self.control / folder).mkdir(parents=True)
        os.mkfifo(self.control / "events")
        self.events = os.open(
            self.control / "events", os.O_RDONLY | os.O_NONBLOCK
        )
        self.waker = os.open(
            self.control / "events", os.O_WRONLY | os.O_NONBLOCK
        )
        fake = put(
            root,
            "bin/docker",
            f"#!{sys.executable} -IS\nLIMIT = {HANG_GUARD}\n{FAKE_DOCKER}",
        )
        fake.chmod(0o755)
        for folder in ("home", "tmp"):
            (root / folder).mkdir()
        # Without GITHUB_STEP_SUMMARY, so that no timing report reaches the
        # summary of a CI job running these tests.
        self.env = {
            "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "DOCKER_CONFIG": str(self.control),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.launched = []

    def wake(self) -> None:
        with suppress(OSError):
            os.write(self.waker, b".")

    def wait_for(self, condition):
        """Look again at each fake call or output, until `condition` holds;
        a cue that never comes fails after HANG_GUARD."""
        while not (value := condition()):
            readable, _, _ = select.select([self.events], [], [], HANG_GUARD)
            assert readable, "the expected cue never came"
            with suppress(BlockingIOError):
                os.read(self.events, 1 << 16)
        return value

    def start(self, *argv: str, env=None) -> Launch:
        launched = Launch(
            subprocess.Popen(
                argv,
                cwd=self.checkout,
                env=self.env if env is None else env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            ),
            self.wake,
        )
        self.launched.append(launched)
        return launched

    def make(self, target: str, *args: str) -> Launch:
        """`make -s`, so that the first output is the launcher's own."""
        arguments = " ".join(("--state", str(self.state), *args))
        return self.start("make", "-s", target, f"ARGS={arguments}")

    def step(
        self,
        name: str,
        job: str = LANE_JOB,
        values=None,
        runner=(),
        **paths: str,
    ) -> Launch:
        """A CI step's script, run from a file as the runner runs it: bash
        does not replace itself with a script file's last command. A lane
        job's step sees `values`' job of the matrix, by default the waiting
        one, and this host's state; `runner` gives what the runner sets."""
        if job == LANE_JOB:
            values = matrix_values(waiting_job()) if values is None else values
            paths.setdefault("LANE_STATE", str(self.state))
        env = {
            **self.env,
            **dict(runner),
            **ci_env(job, name, values, **paths),
        }
        script = put(
            self.root,
            f"step-{len(self.launched)}.sh",
            ci_step(name, job)["run"],
        )
        return self.start("bash", "-e", str(script), env=env)

    def calls(self) -> list[dict]:
        log = self.control / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def checks_running(self) -> int:
        return sum(
            path.read_text() == "running"
            for path in (self.control / "checks").iterdir()
        )

    def held(self) -> str:
        """The project whose removal hold-down holds, if any."""
        return "".join(
            path.read_text() for path in (self.control / "held").iterdir()
        )

    def projects_left(self) -> set[str]:
        return {
            path.name
            for kind in ("up", "checks")
            for path in (self.control / kind).iterdir()
        }

    def survivors(self, wait=False) -> list[int]:
        """The fake CLIs alive; with `wait`, after each has ended on its
        own, which it does within LIMIT."""
        alive = []
        for path in (self.control / "alive").iterdir():
            with path.open("a") as stream:
                try:
                    fcntl.flock(
                        stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)
                    )
                except BlockingIOError:
                    alive.append(int(path.name))
        return alive

    def evidence(self) -> dict:
        return json.loads((self.state / "evidence.json").read_text())

    def close(self) -> None:
        for launched in self.launched:
            with suppress(ProcessLookupError):
                os.killpg(launched.process.pid, signal.SIGKILL)
            launched.process.wait(timeout=HANG_GUARD)
        for pid in self.survivors():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for launched in self.launched:
            launched.reader.join(timeout=HANG_GUARD)
        os.close(self.waker)
        os.close(self.events)


def cancel_like_the_runner(host: Host, step: Launch) -> None:
    """Signal the step's own process alone, as the runner does: SIGINT,
    SIGTERM while it lives and SIGKILL while it still lives. The runner's
    waits become cues: SIGTERM follows at once, since neither bash nor make
    exits on a SIGINT its children never receive, and SIGKILL once the
    launcher has recorded the signal, which make passes on at once."""

    def heard() -> bool:
        with suppress(OSError, ValueError):
            return "signal" in host.evidence()
        return False

    entry = step.process
    os.kill(entry.pid, signal.SIGINT)
    if entry.poll() is None:
        os.kill(entry.pid, signal.SIGTERM)
        host.wait_for(lambda: entry.poll() is not None or heard())
    if entry.poll() is None:
        entry.kill()
    entry.wait(timeout=HANG_GUARD)


@pytest.fixture(scope="module")
def lane_checkout(tmp_path_factory):
    """A checkout holding the real Makefile and launcher, so that a run
    stages a few fictional files and names projects of its own."""
    repo = tmp_path_factory.mktemp("lane-checkout").resolve()
    for name in (
        "Makefile",
        "scripts/fictional_integration.py",
        "scripts/ci_job_times.py",
    ):
        put(repo, name, (SCRIPT.parents[1] / name).read_text())
    put(repo, "deploy/config/Uploads.php", "<?php // fixture uploads\n")
    put(repo, "deploy/fictional-integration/compose.yml", "services: {}\n")
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    for args in (
        ["init", "--quiet"],
        ["add", "."],
        [
            "-c",
            "user.name=Fictional Integration",
            "-c",
            "user.email=fictional@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--message=Fictional lane checkout",
        ],
    ):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True)
    return repo


@pytest.fixture
def host(lane_checkout, tmp_path):
    host = Host(lane_checkout, tmp_path)
    try:
        yield host
    finally:
        host.close()


def checks_started(calls: list[dict]) -> int:
    """The index of the first check's call."""
    return next(
        index
        for index, call in enumerate(calls)
        if call["verb"] == "run" and "pytest" in call["args"]
    )


def assert_removed(host: Host) -> dict:
    """The lane's stacks are gone, nothing is left to do, and every call
    reached the fake and named a project of this lane alone."""
    evidence = host.evidence()
    assert evidence["teardown"] == "passed"
    assert not any(evidence["remaining_resources"].values())
    assert "progress" not in evidence
    assert not (host.state / "instance.json").exists()
    assert host.projects_left() == set()
    assert host.survivors() == []
    calls = host.calls()
    assert {call["verb"] for call in calls} >= {"down", "ls"}
    for call in calls:
        if "project" in call:
            assert call["project"] == evidence["project"] or call[
                "project"
            ].startswith(f"{evidence['project']}-")
    return evidence


def test_a_cancelled_ci_lane_leaves_its_stacks_to_the_recovery_step(host):
    # The job's limit of stacks is live, and a group waits for one.
    job = waiting_job()
    lane_step = host.step(LANE_STEP, values=matrix_values(job))
    host.wait_for(lambda: host.checks_running() == job["stacks"])

    cancel_like_the_runner(host, lane_step)
    # The always() step starts while the cancelled launcher may live on.
    recovery = host.step(RECOVERY_STEP)

    assert recovery.process.wait(timeout=HANG_GUARD) == 0, recovery.text()
    assert lane_step.closed() and recovery.closed()
    evidence = assert_removed(host)
    assert evidence["signal"] == "SIGTERM"
    assert evidence["status"] == "failed"
    # The job ran and reports its own groups alone.
    assert set(evidence["selected_groups"]) == set(job["groups"].split())
    assert set(evidence["groups"]) == set(job["groups"].split())
    # The launcher reaped its CLIs and removed nothing once its checks had
    # started: the recovery step removed the stacks, no other CLI alive.
    calls = host.calls()
    launcher = calls[checks_started(calls)]["parent"]
    after = [
        call
        for call in calls[checks_started(calls) :]
        if call["verb"] == "down"
    ]
    assert any(call["removes"] for call in after)
    assert all(call["parent"] != launcher for call in after)
    assert all(call["others"] == 0 for call in after)
    # Each stopped group keeps its check log, and recovery added the
    # service log the launcher never captured.
    for call in calls:
        if call["verb"] == "run" and "pytest" in call["args"]:
            group = call["project"].removeprefix(f"{evidence['project']}-")
            assert (host.state / group / "tests.log").read_text()
            assert (host.state / group / "services.log").read_text()


@pytest.mark.parametrize("stopped_by", ["SIGINT", "a failed check"])
def test_a_run_finishes_its_own_teardown_whatever_signals_follow(
    host, stopped_by
):
    run = host.make("test-integration")
    host.wait_for(lambda: host.checks_running() == LIVE)
    hold = host.control / "hold-down"
    hold.touch()
    if stopped_by == "SIGINT":
        # Ctrl-C at a terminal reaches make and the launcher alike.
        os.killpg(run.process.pid, signal.SIGINT)
    else:
        (host.control / "fail-check").touch()
    held = host.wait_for(host.held)

    # Before the slow removal began, the evidence recorded why and it.
    evidence = host.evidence()
    assert evidence["status"] == "failed"
    assert evidence.get("signal", "a failed check") == stopped_by
    assert held.removeprefix(f"{evidence['project']}-") in evidence["progress"]
    # Signals now cannot cut the teardown short, nor can the death of make,
    # which the runner would kill alone.
    launcher = host.calls()[checks_started(host.calls())]["parent"]
    os.killpg(run.process.pid, signal.SIGINT)
    os.kill(launcher, signal.SIGTERM)
    run.process.kill()
    run.process.wait(timeout=HANG_GUARD)
    calls = len(host.calls())
    recovery = host.make(
        "integration-down", "--wait-for-lock", str(HANG_GUARD)
    )
    # Recovery announces its wait and does nothing while the lock is held.
    host.wait_for(recovery.text)
    assert recovery.process.poll() is None
    assert len(host.calls()) == calls
    hold.unlink()

    assert recovery.process.wait(timeout=HANG_GUARD) == 0, recovery.text()
    assert run.closed() and recovery.closed()
    evidence = assert_removed(host)
    assert evidence.get("signal", "a failed check") == stopped_by
    # The launcher removed its stacks itself, no other CLI alive, and left
    # recovery nothing to remove.
    downs = [call for call in host.calls() if call["verb"] == "down"]
    assert any(c["removes"] for c in downs if c["parent"] == launcher)
    assert not any(c["removes"] for c in downs if c["parent"] != launcher)
    assert all(call["others"] == 0 for call in downs)


def test_a_held_lock_refuses_a_run_at_once_and_ci_recovery_waits_for_it(host):
    host.state.mkdir()
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_LOCK, str(host.state / "lane.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline()
        # A run refuses at once rather than waiting for the holder.
        run = host.make("test-integration")
        assert run.process.wait(timeout=HANG_GUARD) != 0
        assert "already running" in run.text()
        # CI's recovery step waits, doing nothing, while the lock is held:
        # make echoes its command, then the launcher announces its wait.
        recovery = host.step(RECOVERY_STEP)
        host.wait_for(lambda: len(recovery.text().splitlines()) > 1)
        assert recovery.process.poll() is None
        assert host.calls() == []
    finally:
        holder.stdin.close()
        holder.wait(timeout=HANG_GUARD)

    assert recovery.process.wait(timeout=HANG_GUARD) == 0, recovery.text()
    assert recovery.closed()
    assert any(call["verb"] == "down" for call in host.calls())


def test_recovery_after_a_hard_kill_removes_every_stack(host):
    run = host.make("test-integration")
    host.wait_for(lambda: host.checks_running() == LIVE)

    # make and the launcher die at once; each CLI has a session of its own.
    os.killpg(run.process.pid, signal.SIGKILL)
    run.process.wait(timeout=HANG_GUARD)
    assert run.closed()
    assert host.checks_running() == LIVE
    recovery = host.make("integration-down")

    assert recovery.process.wait(timeout=HANG_GUARD) == 0, recovery.text()
    assert recovery.closed()
    # The orphaned check CLIs end once recovery removes their containers.
    host.survivors(wait=True)
    assert assert_removed(host)["status"] == "failed"


def test_a_lane_job_without_groups_is_refused_before_any_docker_call(host):
    values = {**matrix_values(waiting_job()), "matrix.groups": ""}

    step = host.step(LANE_STEP, values=values)

    assert step.process.wait(timeout=HANG_GUARD) != 0
    assert step.closed()
    assert host.calls() == []
    assert not host.state.exists()


@pytest.mark.parametrize(
    "result", ["success", "failure", "cancelled", "skipped"]
)
def test_the_aggregate_passes_only_when_every_lane_job_succeeded(host, result):
    output = host.root / "aggregate"
    jobs = output / "jobs"
    # Evidence `verify` accepts, whatever the lane jobs' result.
    lane_evidence(jobs)

    step = host.step(
        VERIFY_STEP,
        AGGREGATE_JOB,
        values={f"needs.{LANE_JOB}.result": result, "inputs.lane_stacks": ""},
        runner={"GITHUB_SHA": "fixture-revision"},
        AGGREGATE=str(output),
        LANE_EVIDENCE=str(jobs),
    )

    code = step.process.wait(timeout=HANG_GUARD)
    assert step.closed()
    evidence = output / "evidence.json"
    if result == "success":
        assert code == 0, step.text()
        assert json.loads(evidence.read_text())["status"] == "passed"
    else:
        assert code != 0
        assert not evidence.exists()


# A fake `gh` that prints the jobs file FAKE_JOBS names, or fails.
FAKE_GH = """\
import os
import sys

jobs = os.environ.get("FAKE_JOBS")
if not jobs:
    sys.exit(1)
with open(jobs) as stream:
    sys.stdout.write(stream.read())
"""


def job_record(name: str, attempt: int, start: str, end: str) -> dict:
    return {
        "name": name,
        "run_attempt": attempt,
        "conclusion": "success",
        "started_at": f"2026-01-01T10:{start}Z",
        "completed_at": f"2026-01-01T10:{end}Z",
    }


@pytest.mark.parametrize("readable", [True, False])
def test_the_job_times_report_never_changes_the_aggregates_verdict(
    host, readable
):
    fake = put(host.root, "gh-bin/gh", f"#!{sys.executable} -IS\n{FAKE_GH}")
    fake.chmod(0o755)
    # A lane job's name as the workflow gives it.
    values = matrix_values(PARTITION[0])
    lane_name = EXPRESSION.sub(
        lambda found: values[found.group(1)], ci_job(LANE_JOB)["name"]
    )
    records = {
        "jobs": [
            job_record("test", 1, "00:00", "03:00"),
            job_record(lane_name, 1, "03:05", "12:05"),
        ]
    }
    jobs = put(host.root, "jobs.json", json.dumps(records))
    summary = host.root / "summary.md"
    (host.root / "runner").mkdir()
    runner = {
        "PATH": f"{fake.parent}{os.pathsep}{host.env['PATH']}",
        "FAKE_JOBS": str(jobs) if readable else "",
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_REPOSITORY": "fictional/lane",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_TEMP": str(host.root / "runner"),
    }

    step = host.step(
        TIMES_STEP,
        AGGREGATE_JOB,
        values={f"needs.{LANE_JOB}.result": "success", "github.token": ""},
        runner=runner,
    )

    assert step.process.wait(timeout=HANG_GUARD) == 0, step.text()
    report = summary.read_text()
    assert report
    # The lane job's 540 s and the attempt's 725 s, when they could be read.
    shown = {seconds for seconds in ("540", "725") if seconds in report}
    assert shown == ({"540", "725"} if readable else set())
    # The step's log shows the same report.
    assert step.closed()
    assert report in step.text()
