"""A scratch run's preflight: what it checks before it writes anything or
dispatches any document, and its trivial model calls.

`Preflight` holds the checks: the model each role runs, the engine's
pacing settings, the anomaly thresholds, the engine's CLI and its login,
free disk space, the wiki a stage in range touches (a reachable stack, an
instance with no kept-state marker), the LLM cache's folder and the PDF
renderer. Each check returns the problems it finds, lines an operator can
act on, and none raises them; the trivial calls (call_problems) raise a
subscription limit (llm.UsageLimitReached) and the other engine pauses
their docstring names. The callers compose the checks, each in its
own way. The scratch driver (yizkr.pipeline.scratch, whose module
docstring gives the operator's account) refuses a run on the models, the
pacing, the thresholds, the engine, the disk and the wiki, listed
together, then on the PDF renderer and on the cache folder, and makes one
trivial call per distinct (model, effort) pair before any document is
dispatched; it asks again whether the instance is kept before each stage
that touches the wiki. The call estimate (yizkr.pipeline.estimate)
refuses on the models, the pacing and the thresholds, reports the
engine's and the disk's problems, refuses on the PDF renderer and the
cache folder, and makes no call. Both raise scratch.PreflightFailed with
the problems they refuse before anything is written; the driver refuses a
stage whose later kept-state check fails with scratch.ScratchRefused,
naming the stage.

The trivial calls go to the engine directly, through a client made as the
run's (llm.make_client), and never through the LLM cache, whose answer
would be no call.

The component takes no driver. It is built from the role settings, the
stage range, the engine name, the run directory, the LLM cache's folder,
the free-space floor, the env file, the kept-state callable and a log.
The role settings, the stage range, the cache folder and the run directory
are providers, asked at each check, since a driver rebuilds its role
settings from its options at each read and opens its run directory anew
for each invocation. Which roles the checks cover follows the kinds of the
documents `plan` was last given, and every kind before then.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from yizkr.pipeline.run_resources import BORROWED, MODEL_VARIABLE, RoleSettings
from yizkr.pipeline.rundir import ModelAliasRefused, RunDir
from yizkr.pipeline.stage_planning import (
    DOCUMENT_STAGES,
    MODEL_ROLES,
    stages_for,
)

if TYPE_CHECKING:
    from yizkr.pipeline.document_state import DocumentRun

# what the preflight asks each model the run's roles name: a call that
# reads no file and needs no thought, so that it costs next to nothing
PREFLIGHT_PROMPT = "Reply with the single word: ready"


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


# -- the host -----------------------------------------------------------------


def claude_logged_in() -> bool:
    """Whether the claude CLI has a login to run on, as far as can be told
    without running it: a subscription token in the environment
    (CLAUDE_CODE_OAUTH_TOKEN), the credentials file in the CLI's config
    directory, or an account in its global config. Nothing is read from
    them but whether they are there."""
    from yizkr.pipeline.llm import (
        claude_config_dir,
        claude_global_config_path,
        claude_projects_dir,
    )

    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return True
    config_dir = claude_config_dir()
    # the projects folder is in the config directory, ~/.claude by default
    home = claude_projects_dir(config_dir).parent
    if (home / ".credentials.json").is_file():
        return True
    try:
        config = json.loads(
            claude_global_config_path(config_dir).read_text(
                encoding="utf-8-sig"
            )
        )
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(config, dict) and bool(config.get("oauthAccount"))


def stack_unreachable(env_file: Path | None) -> str | None:
    """Why the wiki cannot be reached with the connection settings, or
    None when its API answers."""
    from yizkr.core.config import Config
    from yizkr.core.wiki import WikiClient

    try:
        client = WikiClient(Config.load(env_file, require_admin=False))
        client.api_get({"action": "query", "meta": "siteinfo"})
    except (Exception, SystemExit) as exc:
        return _why(exc)
    return None


def _free_bytes(path: Path) -> int:
    """Free space on the filesystem that holds `path`, or would."""
    probe = Path(os.path.abspath(path))
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


# -- the checks ---------------------------------------------------------------


@dataclass(eq=False, kw_only=True)
class Preflight:
    """The checks a scratch run makes before it writes anything.

    `role_settings` gives the model roles' settings; `within` says whether
    a stage is within the invocation's range (`--until`); `corpus_in_range`
    gives the corpus stages within it, in order, each with its `name`,
    `touches_wiki` and `calls_engine`; `cache_dir` gives the LLM cache's
    folder and `rundir` the run directory. Each is asked when a check
    needs it. `engine` names the engine the run makes its clients with:
    under BORROWED the run's engines are lent and it makes none, so no
    role is checked and no call made. `min_free` is the free space, in
    bytes, a run asks for. `env_file` holds the wiki's connection
    settings, and `kept_state` says whether the instance they name carries
    the kept-state marker; with none, nothing can tell. `log` takes each
    line the trivial calls log. `planned_kinds` are the document kinds the
    checks plan for (`plan`), None for every kind."""

    role_settings: Callable[[], RoleSettings]
    within: Callable[[str], bool]
    corpus_in_range: Callable[[], Sequence[Any]]
    engine: str
    cache_dir: Callable[[], Path | None]
    rundir: Callable[[], RunDir]
    min_free: int
    env_file: Path | None
    kept_state: Callable[[Path | None], bool] | None
    log: Callable[..., Any]
    planned_kinds: set[str] | None = field(default=None, init=False)

    def plan(self, docs: Iterable[DocumentRun]) -> None:
        """Plan the checks for the documents discovery found: the kinds of
        those that can be read."""
        self.planned_kinds = {
            doc.kind for doc in docs if doc.unreadable is None
        }

    def roles(self, past: bool = False) -> tuple[str, ...]:
        """Model roles in the declared document and corpus stages in range,
        in MODEL_ROLES order: the roles of the planned kinds' model-capable
        stages within the range, none for an invocation past the barrier
        only (`past`), and every role when a corpus stage within the range
        may call the engine. None at all when the engines are borrowed,
        since the run makes none."""
        if self.engine == BORROWED:
            return ()
        kinds = (
            DOCUMENT_STAGES
            if self.planned_kinds is None
            else self.planned_kinds
        )
        roles = {
            stage.role
            for kind in kinds
            for stage in stages_for(kind)
            if not past
            and stage.process != "deterministic"
            and self.within(stage.name)
        }
        if any(stage.calls_engine for stage in self.corpus_in_range()):
            roles.update(MODEL_ROLES)
        return tuple(role for role in MODEL_ROLES if role in roles)

    def pairs(self, past: bool) -> list[tuple[str, str | None]]:
        """(role, effort) for each distinct (model, effort) pair the roles
        of this invocation's range run, in MODEL_ROLES order, each the
        first role that runs it: the roles of the per-document stages
        within `--until`, none for an invocation past the barrier only,
        and every role when a corpus stage within the range may call the
        engine (CorpusStage.calls_engine), since none says which. It reads
        no run state: a stage whose view the invocation will reuse counts
        all the same."""
        roles = self.roles(past)
        settings = self.role_settings()
        pairs: dict[tuple[str | None, str | None], str] = {}
        for role in MODEL_ROLES:
            if role in roles:
                effort, _model = settings.engine_settings(role)
                model = settings.configured_model(role)[0]
                pairs.setdefault((model, effort), role)
        return [(role, effort) for (_m, effort), role in pairs.items()]

    def pacing(self) -> dict[str, float] | None:
        """The engine's pacing (docs/LLM_CACHE.md, Subscription limits):
        the share of each usage window left to development sessions and
        the longest a call waits for the subscription, for a claude-code
        run with a role to call. ValueError for a setting the engine would
        refuse."""
        if not self.roles() or self.engine != "claude-code":
            return None
        from yizkr.pipeline.llm import _max_wait_setting, _reserve_setting

        return {
            "reserve": _reserve_setting(None),
            "max_wait": _max_wait_setting(None),
        }

    def model_problems(self) -> list[str]:
        """What is wrong with the models the roles run: a model named by
        an alias, or a role that names none. The LLM cache's keys name
        each role's model, so every one must be a full model id."""
        roles = self.roles()
        settings = self.role_settings()
        problems = []
        try:
            settings.refuse_model_aliases(roles)
        except ModelAliasRefused as exc:
            problems.append(str(exc))
        unnamed = [
            role for role in roles if not settings.configured_model(role)[0]
        ]
        if unnamed:
            problems.append(
                f"no model is configured for {', '.join(unnamed)}: set "
                f"${MODEL_VARIABLE} to a full model id, such as "
                "claude-opus-5-5. The engine's own default is not keyed, so "
                "the LLM cache could not tell its answers from another "
                "model's"
            )
        return problems

    def pacing_problems(self) -> list[str]:
        """What is wrong with the engine's pacing settings: a value the
        engine would refuse as its client starts."""
        try:
            self.pacing()
        except ValueError as exc:
            return [str(exc)]
        return []

    def anomaly_problems(self) -> list[str]:
        """What is wrong with the anomaly thresholds the run's checks
        would load (anomalies.load_config: anomalies.yaml, with the file
        `$YIZKR_ANOMALIES` names over it): a file that cannot be read, a
        key the defaults do not have, or a value out of range."""
        from yizkr.pipeline import anomalies

        try:
            anomalies.load_config()
        except anomalies.AnomalyConfigError as exc:
            return [str(exc)]
        return []

    def engine_problems(self) -> list[str]:
        """What the engine lacks to run the roles: the claude CLI, or its
        login, or the anthropic engine's API key."""
        if not self.roles():
            return []
        if self.engine == "claude-code":
            from yizkr.pipeline.llm import ClaudeCodeClient

            if not ClaudeCodeClient.available():
                return [
                    "the claude CLI is not installed or not on PATH: install "
                    "it, and log in once"
                ]
            if not claude_logged_in():
                return [
                    "the claude CLI has no login: run `claude` once and log "
                    "in (a Claude Pro or Max subscription), or set "
                    "CLAUDE_CODE_OAUTH_TOKEN"
                ]
        elif self.engine == "anthropic" and not os.environ.get(
            "ANTHROPIC_API_KEY"
        ):
            return ["the anthropic engine needs ANTHROPIC_API_KEY set"]
        return []

    def disk_problems(self) -> list[str]:
        """The filesystems with less free space than `min_free`: the run
        directory's, and the LLM cache's when a role is to be called."""
        problems = []
        gib = 1024**3
        paths = [("the run directory", self.rundir().path)]
        if self.roles():
            paths.append(("the LLM cache", self.cache_dir()))
        for what, path in paths:
            free = _free_bytes(path)
            if free < self.min_free:
                problems.append(
                    f"{what} ({path}) has {free / gib:.1f} GiB free, less "
                    f"than the {self.min_free / gib:.1f} GiB a run asks for"
                )
        return problems

    def kept_problem(self) -> str | None:
        """Why no stage may touch the wiki, as far as the kept-state
        marker goes, or None: the instance carries it, whether it does
        cannot be told, or nothing is configured to tell."""
        if self.kept_state is None:
            return (
                "nothing can tell whether the instance carries the "
                "kept-state marker, so no stage may touch the wiki"
            )
        try:
            kept = self.kept_state(self.env_file)
        except Exception as exc:
            return (
                f"whether the instance carries the kept-state marker "
                f"cannot be told ({_why(exc)})"
            )
        if kept:
            return (
                "the instance carries the kept-state marker, and a scratch "
                "run never touches a kept instance"
            )
        return None

    def wiki_problems(self) -> list[str]:
        """Why the corpus stages in range that touch the wiki cannot run:
        a stack that cannot be reached, or the kept-state marker
        (kept_problem). None is asked for when no such stage is in
        range."""
        touching = [
            stage.name
            for stage in self.corpus_in_range()
            if stage.touches_wiki
        ]
        if not touching:
            return []
        problems = []
        unreachable = stack_unreachable(self.env_file)
        if unreachable is not None:
            problems.append(
                f"the stack cannot be reached ({unreachable}), and "
                f"{', '.join(touching)} touch the wiki"
            )
        kept = self.kept_problem()
        if kept is not None:
            problems.append(f"{kept} ({', '.join(touching)} would)")
        return problems

    def cache_problems(self, past: bool) -> list[str]:
        """Why the LLM cache's folder cannot hold the cache, as opening it
        would refuse it, found without making or changing anything
        (llm.read_cache, which refuses it as a pause, CacheRefused): for
        an invocation whose range calls the engine (pairs). One past the
        barrier only, whose corpus stages call no engine, never opens the
        cache, and nothing is refused for it."""
        from yizkr.pipeline import llm

        if not self.pairs(past):
            return []
        try:
            llm.read_cache(self.cache_dir())
        except llm.PassPaused as exc:
            return [str(exc)]
        return []

    def document_problems(self, docs: Iterable[DocumentRun]) -> list[str]:
        """The PDF renderer, when the corpus holds a PDF (the vision
        engine reads one through it, and the transcription check counts
        its pages with it). A document is a PDF by its content as well as
        its suffix, whatever its kind (`preflight_vision_transcription`),
        so a PDF saved under an image name needs the renderer too."""
        from yizkr.pipeline.transcribe import (
            MissingPrerequisite,
            preflight_vision_transcription,
        )

        try:
            preflight_vision_transcription(doc.source for doc in docs)
        except MissingPrerequisite as exc:
            return [str(exc)]
        return []

    def call_problems(self, past: bool) -> list[str]:
        """One trivial call (PREFLIGHT_PROMPT) per distinct (model, effort)
        pair the roles this invocation calls run (pairs), through a client
        the engine makes as the run's for the first role that runs the
        pair (its engine, model and effort), and never through the LLM
        cache, whose answer would be no call. When the claude CLI installed
        is not the one the run recorded, no pair is called and nothing
        found: the run's own client refuses the CLI as another setting
        when a stage starts the engine (rundir.record_engine), and a resume
        with nothing left for the engine goes on. So does a client that
        cannot start for a pause the process has latched (llm.PassPaused
        other than a subscription limit, such as a CLI updated while the
        driver waited): no pair is called, and the run's own client start
        meets the pause again within the invocation, which records it.
        The problems name each pair whose call fails with an error that is
        not a subscription limit or an overload, with the engine's reason,
        a model the CLI does not support (llm.ModelUnsupported) among them;
        the pause that refusal latches holds every later call of the
        process, so the pairs after it are named as not tried. The
        claude-code engine waits out a limit or an overload, or pauses the
        pass on it (UsageLimitReached, which is raised), as for any call;
        an API error with a limit's status (429, 529), which the anthropic
        engine raises once its own retries are spent, is a problem with a
        request to try again. Any other pause is raised, and stops the run
        as it would a document's call."""
        from yizkr.pipeline.llm import (
            LIMIT_STATUSES,
            ModelUnsupported,
            PassPaused,
            UsageLimitReached,
            make_client,
        )

        pinned = (self.rundir().manifest().get("engine") or {}).get(
            "cli_version"
        )
        problems: list[str] = []
        settings = self.role_settings()
        pairs = self.pairs(past)
        for index, (role, effort) in enumerate(pairs):
            model = settings.configured_model(role)[0]
            what = f"{model} ({role}, effort {effort or 'unset'})"
            try:
                try:
                    client = make_client(
                        self.engine,
                        effort=effort,
                        model=settings.engine_settings(role)[1],
                    )
                except PassPaused as exc:
                    if isinstance(exc, UsageLimitReached):
                        raise
                    # a pause the process has latched (another CLI since
                    # the driver began, a relative HOME, the CLI's own
                    # environment): the run's own client start meets it
                    # again, within the invocation, which records it
                    self.log(
                        "preflight: the engine's client cannot start "
                        f"({type(exc).__name__}), so no model is checked"
                    )
                    break
                try:
                    cli_version = getattr(client, "cli_version", None)
                    if pinned and cli_version and cli_version != pinned:
                        self.log(
                            f"preflight: the claude CLI is {cli_version}, "
                            f"not the run's {pinned}, so no model is "
                            "checked: a stage that starts the engine "
                            "refuses the CLI as another setting"
                        )
                        break
                    client.complete(PREFLIGHT_PROMPT)
                finally:
                    close = getattr(client, "close", None)
                    if callable(close):
                        close()
            except ModelUnsupported as exc:
                problems.append(
                    f"the engine cannot run {what}: {exc.reason or exc}"
                )
                untried = [
                    f"{settings.configured_model(later)[0]} ({later})"
                    for later, _effort in pairs[index + 1 :]
                ]
                if untried:
                    problems.append(
                        "not tried, since that pause holds every later "
                        f"call: {', '.join(untried)}"
                    )
                break
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if status in LIMIT_STATUSES:
                    problems.append(
                        f"the API is "
                        f"{'overloaded' if status == 529 else 'rate-limited'}"
                        f" for {what}: try again later"
                    )
                    continue
                problems.append(
                    f"a trivial call to {what} failed: {_why(exc)}"
                )
        return problems
